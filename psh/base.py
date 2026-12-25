"""会话基类：把"发一条命令、等结束标记、收输出"这件事固定下来。

子类只负责三件和后端有关的事：怎么启动、怎么写入、怎么读出来。结束标记、超时、
历史记录、状态查询都在这里统一处理，所以 local 和 ssh 两种后端对外行为一致。

一次 run() 的流程：

    清空缓冲 -> 写入「命令 + 结束标记」-> 在 Condition 上等标记出现 -> 切出输出

标记长这样：``__PSHEND_<8位token>_<退出码>``。token 每条命令都换，所以上一条命令
残留的标记不会被误认成这一条的。
"""

from __future__ import annotations

import os
import re
import shlex
import threading
import time
import uuid

from .records import CommandRecord, HistoryRing

# 结束标记，token 为 8 位十六进制，后面跟退出码、当前用户和当前目录：
#
#     __PSHEND_<token>_<退出码>_<用户>@<当前目录>__END__
#
# 把用户和目录塞进标记里，是为了不额外跑 whoami / pwd：提示符被清掉了
# （不然每行命令后面都会粘一段 shell 提示符），"我现在是谁、在哪"就只能靠这个带回来。
# 用 @ 分隔用户和目录，因为目录本身可能含空格和下划线，而用户名几乎不会含 @。
END_RE = re.compile(rb"__PSHEND_([0-9a-f]{8})_(-?\d+)_([^@]*)@(.*?)__END__")

# 终端颜色之类的转义序列，不剥掉的话报告和 JSON 里全是乱码
ANSI_RE = re.compile(
    rb"\x1b\[[0-9;?]*[ -/]*[@-~]"            # CSI 序列
    rb"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC 序列
    rb"|\x1b[()][A-Za-z0-9]"                # 字符集切换
    rb"|\x1b[@-Z\\-_]"                      # 其它两字节转义
)

# 缓冲上限：命令疯狂输出时不能让内存无界增长，超过就只留最近一段
MAX_BUFFER_BYTES = 8 * 1024 * 1024


class SessionError(RuntimeError):
    """会话相关错误的基类。"""


class SessionBusy(SessionError):
    """上一条命令还没结束。"""


class SessionDead(SessionError):
    """会话已经结束或底层连接断开。"""


def decode_output(raw: bytes) -> str:
    """把字节解成文本，**按行**解。

    顺序是先 UTF-8 严格解，不行再 GBK（中文 Windows 的常见情况），都不行才替换非法字节。
    顺序不能反：GBK 几乎能"成功"解出任何字节，放前面会把 UTF-8 解成乱码。

    为什么按行而不是整块：一块输出里完全可能混着 UTF-8 和 GBK（不同程序的输出拼在一起），
    甚至夹一个坏字节。整块解码是"全有或全无"——一个坏字节让 GBK 整块失败，整块退化成
    UTF-8+替换符，连本来能正常解的 GBK 行也一起烂掉。按行解，坏字节只影响它自己那一行。

    行内不会出现"多字节字符被切断"的问题：UTF-8 / GBK 的任何字节都不会是 0x0A。
    """
    return "\n".join(_decode_line(line) for line in raw.split(b"\n"))


def _decode_line(raw: bytes) -> str:
    for encoding in ("utf-8", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def strip_ansi(raw: bytes) -> bytes:
    return ANSI_RE.sub(b"", raw)


def clip_text(text: str, limit: int) -> tuple[str, bool]:
    """超过 limit 就保留开头和结尾，中间换成一行说明。"""
    if limit <= 0 or len(text) <= limit:
        return text, False
    head = limit // 2
    tail = limit - head
    notice = f"\n……[输出过长已截断，原始 {len(text)} 字符]……\n"
    return text[:head] + notice + text[-tail:], True


# 进交互式程序时，命令行里这些词只是"包装"，不是程序本身
_MODE_WRAPPERS = {"sudo", "doas", "env", "exec", "nohup", "command", "builtin",
                  "time", "nice", "ionice", "stdbuf", "timeout", "xargs"}

# 每个包装词各自有哪些"后面跟值"的选项。不能合成一张全局表：
# `sudo -n` 的 -n 是开关（不取值），`nice -n 5` 的 -n 才取值，混在一起必然误判。
_MODE_VALUE_FLAGS = {
    "sudo": {"-u", "--user", "-g", "--group", "-p", "--prompt", "-r", "--role",
             "-t", "--type", "-U", "--other-user", "-R", "--chroot", "-D", "--chdir",
             "-h", "--host", "-T", "--command-timeout"},
    "doas": {"-u", "-C"},
    "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid",
               "-u", "--uid"},
    "stdbuf": {"-i", "--input", "-o", "--output", "-e", "--error"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
}


def guess_mode(command: str) -> str:
    """从 ``start`` 的命令行猜当前进入的是哪个交互式程序。

    ``sudo -n mysql psh_test`` -> ``"mysql"``；``sudo -u testuser python3`` -> ``"python3"``；
    找不到就当还在 shell 里（比如 ``sudo -s``，那是另一个 shell，不是新程序）。

    只解析最后一段（``a && mysql``、``a; mysql`` 取 mysql）。按"当前包装词的选项表"
    跳过选项的值，另外跳过环境变量前缀（``FOO=1``）和裸数字（``timeout 5``）。
    """
    text = (command or "").strip()
    for sep in ("&&", "||", ";", "|"):
        text = text.rsplit(sep, 1)[-1]
    try:
        tokens = shlex.split(text)
    except ValueError:
        tokens = text.split()
    wrapper = None
    skip_next = False
    for tok in tokens:
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            if tok in _MODE_VALUE_FLAGS.get(wrapper, ()):
                skip_next = True     # 下一个 token 是它的值
            continue
        if "=" in tok:
            continue                 # FOO=bar
        if re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", tok):
            continue                 # timeout 5 里的 5
        name = os.path.basename(tok)
        if name in _MODE_WRAPPERS:
            wrapper = name
            continue
        return name
    return "shell"


class BaseSession:
    """一个保持状态的命令行会话。"""

    kind = "base"
    # 空命令时实际执行的占位命令，保证退出码是确定的 0
    noop_command = ":"
    # 中断信号的名字，只用于展示
    interrupt_signal_name = "Ctrl-C"

    def __init__(
        self,
        history_limit: int = 50,
        max_output_chars: int = 60000,
        strip_escape: bool = True,
    ):
        # 同一把锁既管状态迁移，也当 Condition 的底层锁：
        # 这样"检查空闲 -> 置为忙"是原子的，不会两条命令同时进同一个 shell
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)

        self._buf = bytearray()
        self._eof = False
        self._state = "new"          # new / idle / busy / dead
        self._reason = ""
        self._seq = 0
        self._pending: dict | None = None
        self._last_record: CommandRecord | None = None
        self._interrupted = False
        self._waiting = False          # 是不是有一条 run/finish 正在等结束标记
        self._cwd: str | None = None      # 从结束标记里带回来的当前目录
        self._tty_state: str | None = None  # 终端状态快照（stty -g 的输出），每条命令后还原
        self._mode: str = "shell"           # 当前处在哪个程序里（start 时猜，finish 后回 shell）
        self._mode_command: str | None = None
        self._mode_since: float | None = None
        self._user: str | None = None     # 从结束标记里带回来的有效用户

        self._max_output_chars = max_output_chars
        self._strip_escape = strip_escape
        self._payload_encoding = "utf-8"

        self.history = HistoryRing(history_limit)
        self.created_at = time.time()

    # ------------------------------------------------------------------ 生命周期

    def start(self) -> None:
        """启动后端进程或连接。重复调用是安全的。"""
        with self._lock:
            if self._state in ("idle", "busy"):
                return
            if self._state == "dead":
                raise SessionDead(f"会话已结束：{self._reason}")
            try:
                self._spawn()
            except Exception as exc:
                self._state = "dead"
                self._reason = f"启动失败：{exc}"
                raise SessionDead(self._reason) from exc
            reader = threading.Thread(
                target=self._reader_loop, name=f"{self.kind}-reader", daemon=True
            )
            reader.start()
            self._state = "idle"
            self._bootstrap()

    def _bootstrap(self) -> None:
        """等 shell 真正就绪：发一条不依赖退出码的标记，等到它出现为止。

        用固定 sleep 是不行的 —— shell 启动慢一点，启动提示符就会掉进下一条命令的
        缓冲里（cmd 尤其明显）。所以这里也走一次"发命令 + 等标记"，顺便把启动横幅、
        提示符这些杂物一起吃掉。
        """
        token = uuid.uuid4().hex[:8]
        lines = []
        command = self._bootstrap_command()
        if command:
            lines.append(command)
        lines.append(self._ready_line(token))
        lines.extend(self._trailer_lines())
        payload = ("\n".join(lines) + "\n").encode(self._payload_encoding, errors="replace")
        try:
            self._send_bytes(payload)
        except Exception:
            return
        text = self._await_marker(token, timeout=10.0)
        if text:
            self._absorb_bootstrap(text)
        with self._cond:
            self._buf.clear()

    def _await_marker(self, token: str, timeout: float = 5.0) -> str | None:
        """等到某个 token 的结束标记出现，返回标记之前的文本（超时返回 None）。"""
        deadline = time.time() + timeout
        with self._cond:
            while True:
                found = self._find_marker(token)
                if found is not None:
                    # 启动那条标记里也带着 shell 的初始目录，别浪费
                    self._cwd = found[3] or self._cwd
                    self._user = found[2] or self._user
                    return self._render(found[0])[0]
                if not self._alive():
                    return None
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                self._cond.wait(min(remaining, 0.2))

    def close(self, force: bool = False) -> None:
        with self._lock:
            if self._state == "dead":
                return
            self._state = "dead"
            self._reason = "会话已关闭"
            self._cond.notify_all()
        try:
            self._terminate(force)
        except Exception:
            pass

    def _fail(self, reason: str) -> None:
        with self._cond:
            self._state = "dead"
            if not self._reason:
                self._reason = reason
            self._pending = None
            self._cond.notify_all()

    def _ensure_ready(self) -> None:
        if self._state == "new":
            self.start()
        if self._state == "dead":
            raise SessionDead(f"会话不可用：{self._reason}")
        if self._state == "busy" and self._pending:
            raise SessionBusy(f"上一条命令还没结束：{self._pending['command']!r}")

    # ------------------------------------------------------------------ 执行命令

    def run(self, command: str, timeout: float = 30.0) -> CommandRecord:
        """在会话里执行一条命令，等到它结束或超时。

        超时不会杀掉命令，只把当时拿到的输出返回来，状态保持 ``busy``；
        命令之后自己跑完，标记出现时记录会被改写成真实结果（见 _settle_pending）。

        一条命令行不通的时候（mysql / vim / 密码提示这类交互式程序），用
        start() + send()/read() + finish() 那一套。
        """
        self._prepare(command)
        try:
            self._send_bytes(self._run_payload(command, self._pending["token"]))
        except Exception as exc:
            self._fail(f"发送命令失败：{exc}")
            raise SessionDead(self._reason) from exc
        return self._wait_tracked(timeout)

    def start_command(self, command: str) -> dict:
        """只发命令，**不发结束标记**，立刻返回。

        交互式程序专用：标记要是提前排进去了，会被那个程序当成输入吃掉
        （实测 `Read-Host` 就把整行标记当成了用户输入）。所以先只发命令，
        中间用 send()/read() 交互，结束时再 finish() 补发标记收尾。
        """
        info = self._begin(command)
        with self._lock:
            self._mode = guess_mode(command)
            self._mode_command = command.strip()
            self._mode_since = time.time()
        return {"seq": info["seq"], "command": info["command"], "state": "busy",
                "mode": self._mode}

    def finish(self, timeout: float = 30.0) -> CommandRecord:
        """补发结束标记并等结果，给 start() 开的那条命令收尾。

        调用前应确保那个交互式程序已经退出（比如 vim 里 :q!、mysql 里 exit），
        否则标记会被它吞掉，只能等到超时。
        """
        with self._lock:
            if self._state != "busy" or not self._pending:
                raise SessionBusy("当前没有正在等收尾的命令；先 start() 一条，再用 finish()")
        self._emit_sentinel()
        record = self._wait_tracked(timeout)
        if record.status == "ok":
            with self._lock:
                self._mode = "shell"
                self._mode_command = None
                self._mode_since = None
        return record

    def _begin(self, command: str) -> dict:
        """登记一条命令、把命令体发出去，但还不发结束标记（交互式用）。"""
        info = self._prepare(command)
        body = info["command"] if info["command"].strip() else self.noop_command
        try:
            self._send_bytes((body + "\n").encode(self._payload_encoding, errors="replace"))
        except Exception as exc:
            self._fail(f"发送命令失败：{exc}")
            raise SessionDead(self._reason) from exc
        return info

    def _prepare(self, command: str) -> dict:
        """校验、登记待处理命令、清缓冲；不发任何字节。"""
        command = (command or "").replace("\r\n", "\n").strip("\n")
        with self._lock:
            # 先收尾再检查就绪：上一条命令超时后可能自己跑完了，
            # 顺序反了的话这里会直接抛"忙"，会话明明已经好了却再也用不了。
            self._settle_pending()
            self._ensure_ready()
            if self._state == "busy" and self._pending:
                raise SessionBusy(f"上一条命令还没结束：{self._pending['command']!r}")

            token = uuid.uuid4().hex[:8]
            self._seq += 1
            self._pending = {
                "seq": self._seq,
                "token": token,
                "command": command,
                "started": time.time(),
                "record": None,
                # read() 取走的输出攒在这里，收尾时并回记录，
                # 否则交互式命令的 history 里 output 是空的（读一次就没一次）
                "read_log": [],
            }
            self._state = "busy"
            self._interrupted = False
            self._buf.clear()
            return {"seq": self._seq, "command": command, "token": token}

    # stty -g 的输出形如 4500:5:bf:8a3b:3:1c:7f:15:...
    _TTY_STATE_RE = re.compile(r"^[0-9a-fA-F]+(?::[0-9a-fA-F]+)+$")

    def _absorb_bootstrap(self, text: str) -> None:
        """从启动输出里捞出 stty -g 的快照。

        取最后一行能匹配上快照格式的：启动横幅（MOTD）排在前头，
        而 `stty -g` 是标记之前最后一条命令，所以倒着找命中率最高。
        """
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line and self._TTY_STATE_RE.match(line):
                self._tty_state = line
                return

    def _tty_restore_command(self) -> str:
        """一条命令结束后把终端状态还原成会话开始时的样子。

        为什么不只是 `stty -echo`：终端有几十个 termios 标志（ONLCR 影响换行、
        ISIG 影响 Ctrl-C、ICANON 影响行编辑、IXON 影响流控……），任何一条命令都可能
        把它们改掉，只补 ECHO 一个挡不住。有快照就整份还原，没有就退回关回显。
        """
        if self._tty_state:
            return f"stty {self._tty_state} 2>/dev/null"
        return "stty -echo 2>/dev/null"

    def _run_payload(self, command: str, token: str) -> bytes:
        """一次 run 要发的完整内容（命令 + 结束标记）。

        默认实现是"命令一行、标记一行"。POSIX 后端会覆盖成"写脚本 + 点源"，
        让标记和命令在同一行被 shell 一起解析（见 _posix_run_payload）。
        """
        body = command if command.strip() else self.noop_command
        lines = [body, self._sentinel_line(token)]
        lines.extend(self._trailer_lines())
        return ("\n".join(lines) + "\n").encode(self._payload_encoding, errors="replace")

    def _posix_run_payload(self, command: str, token: str) -> bytes:
        """POSIX 专用：命令写进临时脚本，再用「点源 + 标记」一行执行完。

        为什么不能把标记单独排一行：命令跑起来的时候那行还躺在 tty 输入队列里，
        `sudo` / `su` 启动时会 `tcflush` 把队列清掉（防止密码被 type-ahead 泄漏），
        标记就丢了。丢不丢取决于时序，所以"等 0.35 秒"那种补丁只对第一条命令生效，
        `cd /x && sudo ...`、多行命令里第二行的 sudo、`... | sudo tee` 全都漏。

        改成同一行的 `. script; printf ...` 之后，这一整行在 sudo 启动**之前**
        就已经被 shell 解析成命令列表了，队列里没有待读数据，flush 无从下手。
        多行命令先进脚本文件，所以块结构、heredoc 也都没问题；点源（`.`）在当前
        shell 里执行，`cd` / `export` 的效果照常保留。
        """
        body = command if command.strip() else ":"
        marker = f"PSH_EOF_{token}"
        path = f"/tmp/.psh_{token}.sh"
        tail = (
            f". {path}; __psh_rc=$?; rm -f {path}; "
            f"printf '__PSHEND_%s_%d_%s@%s__END__\\n' "
            f"'{token}' \"$__psh_rc\" \"$(id -un)\" \"$PWD\""
            # 收尾把终端状态整份还原（见 _tty_restore_command）
            f"; {self._tty_restore_command()}"
        )
        text = "\n".join(
            [f"cat > {path} << '{marker}'", body, marker, tail]
        ) + "\n"
        return text.encode(self._payload_encoding, errors="replace")

    def _emit_sentinel(self) -> None:
        """把结束标记那一行（以及收尾行）发下去。"""
        with self._lock:
            if not self._pending:
                raise SessionBusy("没有正在进行的命令")
            lines = [self._sentinel_line(self._pending["token"])]
            lines.extend(self._trailer_lines())
            payload = ("\n".join(lines) + "\n").encode(self._payload_encoding, errors="replace")
            try:
                self._send_bytes(payload)
            except Exception as exc:
                self._fail(f"发送结束标记失败：{exc}")
                raise SessionDead(self._reason) from exc

    def _wait_tracked(self, timeout: float) -> CommandRecord:
        """真正开始等结束标记时打个标记，读缓冲那边靠它区分"有人在等"和"只是留着没收尾"。"""
        with self._lock:
            self._waiting = True
        try:
            return self._wait(timeout)
        finally:
            with self._lock:
                self._waiting = False

    def _wait(self, timeout: float) -> CommandRecord:
        pending = self._pending
        token = pending["token"]
        seq = pending["seq"]
        command = pending["command"]
        started = pending["started"]
        # timeout 为 0 或负数表示不超时（apt 装包这种可能要跑几十分钟）
        deadline = started + timeout if timeout and timeout > 0 else float("inf")

        with self._cond:
            while True:
                found = self._find_marker(token)
                if found is not None:
                    raw, code, user, cwd = found
                    status = "interrupted" if self._interrupted else "ok"
                    # 之前超时过的话，记录已经进历史了；这里要就地改写，
                    # 否则 finish 一次就多出一条 seq 相同的重复记录。
                    existing = pending.get("record")
                    if existing is not None:
                        text, truncated = self._render(raw)
                        existing.output = text
                        existing.exit_code = code
                        existing.status = status
                        existing.duration = round(time.time() - existing.started_at, 3)
                        existing.truncated = truncated
                        existing.cwd = cwd if cwd is not None else self._cwd
                        existing.user = user if user is not None else self._user
                        if cwd is not None:
                            self._cwd = cwd
                        if user is not None:
                            self._user = user
                        record = existing
                        record.output = self._with_read_log(pending, record.output)
                        self._last_record = record
                    else:
                        record = self._finish(seq, command, started, raw, code, status, cwd, user)
                        record.output = self._with_read_log(pending, record.output)
                    self._pending = None
                    self._interrupted = False
                    self._state = "idle"
                    self._cond.notify_all()
                    return record

                if self._pending is None:
                    # 会话在等待期间被关掉了
                    if self._last_record is not None:
                        return self._last_record
                    raise SessionDead(f"会话已结束：{self._reason}")

                if not self._alive():
                    raw = bytes(self._buf)
                    self._buf.clear()
                    record = self._finish(seq, command, started, raw, None, "dead")
                    self._pending = None
                    self._state = "dead"
                    if not self._reason:
                        self._reason = "命令执行过程中会话结束"
                    self._cond.notify_all()
                    return record

                remaining = deadline - time.time()
                if remaining <= 0:
                    # 注意：这里不清空缓冲。命令还在跑，输出后面还会来，
                    # 等它跑完时 _settle_pending 要用这段缓冲拼出完整输出。
                    record = self._finish(seq, command, started, bytes(self._buf), None, "timeout")
                    pending["record"] = record
                    return record

                self._cond.wait(min(remaining, 0.2))

    def _settle_pending(self) -> bool:
        """超时之后，如果命令其实已经跑完，把记录补成真实结果并回到空闲。

        只在「run() 已经返回、记录已存在」时才动手：run() 还在等的时候
        记录是 None，这里就不该抢它的结束标记。
        """
        if self._state != "busy" or not self._pending:
            return False
        record = self._pending.get("record")
        if record is None:
            return False
        if not self._alive():
            self._fail("会话进程或连接已结束")
            return False

        with self._cond:
            found = self._find_marker(self._pending["token"])
            if found is None:
                return False
            raw, code, user, cwd = found
            text, truncated = self._render(raw)
            # 就地改写：history 里存的是同一个对象，改完查历史也是新的
            record.output = self._with_read_log(self._pending, text)
            record.exit_code = code
            record.cwd = cwd
            record.user = user
            self._cwd = cwd
            self._user = user
            record.status = "interrupted" if self._interrupted else "ok"
            record.duration = round(time.time() - record.started_at, 3)
            record.truncated = truncated
            self._pending = None
            self._interrupted = False
            self._state = "idle"
            self._last_record = record
            self._cond.notify_all()
            return True

    def interrupt(self, grace: float = 0.0) -> dict:
        """尽量让正在跑的命令停下来。

        不同后端能力不一样：pty 或 ssh 发 Ctrl-C 有效；Windows 的管道进程基本无效，
        这时如实返回 recovered=False，由调用方决定是否 close()。
        """
        with self._lock:
            if self._state != "busy" or not self._pending:
                return {"interrupted": False, "reason": "当前没有正在运行的命令"}
            command = self._pending["command"]
            try:
                sent = bool(self._signal_interrupt())
            except Exception as exc:
                return {"interrupted": False, "reason": f"发送中断信号失败：{exc}"}
            if not sent:
                # 信号没发出去，就别把这条命令标成"被中断"
                return {
                    "interrupted": False,
                    "command": command,
                    "reason": "该后端无法发送中断信号",
                }
            self._interrupted = True

        result = {
            "interrupted": True,
            "command": command,
            "signal": self.interrupt_signal_name,
        }

        # 发完信号先给一小段窗口等标记。POSIX 本地后端上 SIGINT 会同时打到 shell 自己
        # （非交互 bash 没有作业控制，sleep 和 bash 在同一个进程组），shell 会把"当前这一行"
        # 剩下的部分一起丢掉——而标记正好和命令在同一行（为了避开 tcflush）。
        # 结果就是：命令确实被杀了，但标记永远不来，会话一直忙。
        # 所以等不到就补发一次标记：这时 shell 已经回到提示符，补发的标记能正常执行。
        settle_until = time.time() + min(0.8, max(0.2, grace or 0.2))
        while time.time() < settle_until:
            self._settle_pending()
            if self._state != "busy":
                break
            time.sleep(0.05)
        if self._state == "busy":
            try:
                self._emit_sentinel()
            except SessionDead:
                raise
            except Exception:
                pass

        if grace > 0:
            # 轮询：命令被打断后结束标记会到达，_settle_pending 会把它收掉并把状态改回空闲。
            # 不轮询的话就只能干等到 grace 到期，白白多等好几秒。
            deadline = time.time() + grace
            while time.time() < deadline:
                self._settle_pending()
                if self._state != "busy":
                    break
                time.sleep(0.05)
            result["recovered"] = self._state == "idle"
            if not result["recovered"]:
                result["note"] = "命令仍在运行；可继续轮询 status，或用 close 强制结束会话"
        return result

    # ------------------------------------------------------------------ 交互式程序

    def send(self, text: str) -> dict:
        """把一行输入送进正在跑的命令，相当于"替你在键盘上敲一行"。

        专门给 mysql / vim / 密码提示这类交互式程序用的：它们不会结束，
        会把我们排在后面的结束标记当成自己的输入，所以 run() 那套等标记的办法在这里失效。
        这个接口不发标记、不登记新命令，只是往 stdin 写一行。

        注意它写进的是**当前正在跑的那个程序**，写错东西它就会照单全收。
        """
        with self._lock:
            if self._state != "busy":
                raise SessionBusy(
                    "当前没有正在跑的命令，没有可以输入的对象；要执行命令请用 run"
                )
            payload = (text + "\n").encode(self._payload_encoding, errors="replace")
            self._send_bytes(payload)
            return {"sent": text, "bytes": len(payload), "state": self._state}

    def read(self, wait: float = 0.0) -> dict:
        """把到目前为止收到的输出读走（只清缓冲，不动历史）。

        ``wait`` 秒之内没新数据也照样返回，不会一直卡着。
        """
        if wait > 0:
            deadline = time.time() + wait
            with self._cond:
                while time.time() < deadline:
                    self._cond.wait(max(0.01, deadline - time.time()))

        with self._lock:
            # 有条 run 正等着结束标记的话，不能把缓冲清掉——标记会被一起清走，那条 run 就永远收不了尾
            if self._waiting:
                raise SessionBusy("有一条 run/finish 正在等结果，这时不能读缓冲；等它超时或结束再来读")
            self._settle_pending()
            with self._cond:
                raw = bytes(self._buf)
                self._buf.clear()
            text, truncated = self._render(raw)
            if text and self._pending is not None:
                self._pending.setdefault("read_log", []).append(text)
            return {
                "text": text,
                "bytes": len(raw),
                "truncated": truncated,
                "state": self._state,
            }

    # ------------------------------------------------------------------ 文件传输

    def put(self, source: str, target: str) -> dict:
        """把本地文件送到会话所在的位置，不经过 shell。

        编辑远端文件的正确姿势是"传上去"，而不是"进编辑器敲"。走 shell 的话内容要过一遍
        引号、编码、行尾，二进制更是没戏；直接传字节就没这些事。
        """
        raise NotImplementedError(f"{self.kind} 后端不支持 put")

    def get(self, target: str, destination: str) -> dict:
        """把会话所在位置的文件取回本地，不经过 shell。"""
        raise NotImplementedError(f"{self.kind} 后端不支持 get")

    # ------------------------------------------------------------------ 查询

    def status(self) -> dict:
        """会话当前能不能用。

        ``alive``     底层进程/连接还在
        ``accepting`` 现在能不能接一条新命令（也就是没有命令正在跑）
        """
        self._settle_pending()
        # 有命令在跑、但底层进程/连接已经没了：立刻判死，别让 status 继续报 alive=True。
        # 断网的时候这个检查保证调用方拿到的是"死了"，而不是一个假的"还在忙"。
        if self._state == "busy" and not self._alive():
            self._fail("会话进程或连接已结束")
        with self._lock:
            state = self._state
            current = None
            busy_for = 0.0
            if state == "busy" and self._pending:
                busy_for = round(time.time() - self._pending["started"], 3)
                current = {
                    "seq": self._pending["seq"],
                    "command": self._pending["command"],
                    "running_seconds": busy_for,
                }
            return {
                "backend": self.kind,
                "target": self.describe(),
                "state": state,
                "alive": state != "dead",
                "accepting": state == "idle",
                "busy_seconds": busy_for,
                "current": current,
                "mode": self._mode,
                "mode_command": self._mode_command,
                "mode_seconds": (round(time.time() - self._mode_since, 3)
                                 if self._mode_since else 0.0),
                "cwd": self._cwd,
                "user": self._user,
                "commands_run": self._seq,
                "history_len": len(self.history),
                "buffered_bytes": len(self._buf),
                "reason": self._reason or None,
                "uptime": round(time.time() - self.created_at, 3),
            }

    def history_last(self, k: int = 1) -> list[CommandRecord]:
        with self._lock:
            return self.history.last(k)

    def history_since(self, seq: int) -> list[CommandRecord]:
        with self._lock:
            return self.history.since(seq)

    # ------------------------------------------------------------------ 内部工具

    def _feed(self, chunk: bytes) -> None:
        with self._cond:
            self._buf.extend(chunk)
            if len(self._buf) > MAX_BUFFER_BYTES:
                del self._buf[: len(self._buf) - MAX_BUFFER_BYTES // 2]
            self._cond.notify_all()

    def _feed_eof(self) -> None:
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def _find_marker(self, token: str) -> tuple[bytes, int, str | None, str | None] | None:
        """在缓冲里找当前 token 的结束标记；找到就把标记连同它前面的输出切走。

        返回（标记之前的原始输出, 退出码, 用户, 当前目录）。
        """
        data = bytes(self._buf)
        for match in END_RE.finditer(data):
            if match.group(1).decode("ascii") != token:
                continue
            raw = self._clean_output_bytes(data[: match.start()])
            code = int(match.group(2))
            user = decode_output(match.group(3)).strip() or None
            cwd = decode_output(match.group(4)).strip() or None
            del self._buf[: match.end()]
            return raw, code, user, cwd
        return None

    @staticmethod
    def _with_read_log(pending: dict, text: str) -> str:
        """把 read() 期间取走的输出并回记录，交互式命令的历史才完整。"""
        log = pending.get("read_log") or []
        if not log:
            return text
        parts = [*log]
        if text:
            parts.append(text)
        return "\n".join(parts)

    def _clean_output_bytes(self, raw: bytes) -> bytes:
        """拿到标记之前的原始字节后，后端可以在这里做最后清理。

        主要是给 cmd 用的：它会把提示符打进输出流里，必须切掉。
        """
        return raw

    def _finish(
        self,
        seq: int,
        command: str,
        started: float,
        raw: bytes,
        code: int | None,
        status: str,
        cwd: str | None = None,
        user: str | None = None,
    ) -> CommandRecord:
        text, truncated = self._render(raw)
        if cwd is not None:
            self._cwd = cwd
        if user is not None:
            self._user = user
        record = CommandRecord(
            seq=seq,
            command=command,
            output=text,
            exit_code=code,
            status=status,
            started_at=started,
            duration=round(time.time() - started, 3),
            truncated=truncated,
            cwd=cwd if cwd is not None else self._cwd,
            user=user if user is not None else self._user,
        )
        self.history.add(record)
        self._last_record = record
        return record

    def _render(self, raw: bytes) -> tuple[str, bool]:
        if self._strip_escape:
            raw = strip_ansi(raw)
        # 先成对换掉 CRLF；剩下的单字节 \r 在终端里的意思是"回到行首覆盖"，
        # 所以同一行只保留最后一段——apt 的进度条就是这样，不处理会粘成
        # "Reading package lists... 0%Reading package lists... 100%Reading package lists... Done"。
        text = decode_output(raw).replace("\r\n", "\n")
        text = "\n".join(part.rsplit("\r", 1)[-1] for part in text.split("\n"))
        text = text.strip("\n")
        return clip_text(text, self._max_output_chars)

    # ------------------------------------------------------------------ 后端实现

    def _spawn(self) -> None:
        raise NotImplementedError

    def _send_bytes(self, data: bytes) -> None:
        raise NotImplementedError

    def _reader_loop(self) -> None:
        raise NotImplementedError

    def _alive(self) -> bool:
        return not self._eof and self._state != "dead"

    def _terminate(self, force: bool = False) -> None:
        raise NotImplementedError

    def _signal_interrupt(self) -> bool:
        return False

    def _bootstrap_command(self) -> str | None:
        return None

    def _sentinel_line(self, token: str) -> str:
        raise NotImplementedError

    def _ready_line(self, token: str) -> str:
        """启动时确认 shell 能干活用的一行；退出码写死 0，免得依赖 shell 的变量。"""
        return self._sentinel_line(token)

    def _trailer_lines(self) -> list[str]:
        return []

    def describe(self) -> dict:
        return {}

    # 读线程的通用实现：不断读、喂给缓冲，直到 EOF
    def _pump(self, stream) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                self._feed(chunk)
        except (OSError, ValueError):
            pass
        finally:
            self._feed_eof()

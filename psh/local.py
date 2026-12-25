"""本机 shell 后端：一个常驻的 bash / PowerShell / cmd 进程，用管道或伪终端驱动。

为什么不能每条命令起一个 subprocess：那样 cd、export 都留不下来。这里只起一次，
之后所有命令都写进同一个进程的 stdin，状态自然就保住了。

"后端"和"方言"是两件事：后端说的是进程怎么驱动（管道 / 伪终端），方言说的是这个
shell 怎么说话（参数怎么写、结束标记怎么打、退出码从哪拿）。所以同一个 LocalSession
既能跑 PowerShell，也能跑 cmd 和 bash —— 只看可执行文件叫什么。

实测出来的差异（都不是查文档能查到的）：

* PowerShell 5.1 从管道读 stdin 用系统 ANSI 代码页（中文系统是 cp936），不认
  ``[Console]::InputEncoding``；但它的 stdout 重定向时是 UTF-8。发和收的编码不一致。
* PowerShell 的 ``$LASTEXITCODE`` 会留着上一条原生命令的旧值，必须配合 ``$?`` 判。
* cmd 会把提示符写进输出流，所以启动时把提示符改成固定串，收到输出后切掉。
* cmd 的 stdin 解码会吃掉所有非 ASCII 字节（一个字节换一个 U+FFFD），ASCII 正常。
* Windows 上 ``GenerateConsoleCtrlEvent`` 对 ``Start-Sleep`` 这类命令不起作用，
  所以中断只做尽力而为，真正停不下来时让调用方 close()。
"""

from __future__ import annotations

import locale
import os
import shutil
import signal
import subprocess

from .base import BaseSession

# cmd 的提示符改成这个固定串，方便从输出里切掉（$G 在 cmd 里就是 >）
PROMPT_PREFIX = "__PSH__"
CMD_PROMPT = PROMPT_PREFIX + ">"
CMD_PROMPT_LINE = b"\r\n" + CMD_PROMPT.encode("ascii")


def _console_input_encoding() -> str:
    """Windows 上原生程序读 stdin 用的编码，不是 UTF-8。"""
    if os.name != "nt":
        return "utf-8"
    try:
        import ctypes

        return f"cp{ctypes.windll.kernel32.GetACP()}"
    except Exception:
        return locale.getpreferredencoding(False)


def _find_powershell() -> str:
    for exe in ("pwsh", "powershell.exe", "powershell"):
        path = shutil.which(exe)
        if path:
            return path
    return "powershell.exe"


def detect_dialect(shell: str | None) -> str:
    """看可执行文件名字判断这是哪种 shell。认不出来就按平台猜。"""
    if not shell:
        return "powershell" if os.name == "nt" else "posix"

    name = os.path.basename(shell).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    if name in ("cmd", "command"):
        return "cmd"
    if name in ("powershell", "pwsh"):
        return "powershell"
    if name in ("bash", "sh", "zsh", "dash", "ksh", "fish"):
        return "posix"
    return "powershell" if os.name == "nt" else "posix"


# 控制台宿主不是"命令"，杀掉它等于把 shell 的控制台拆了。
# CREATE_NO_WINDOW 起的子进程会带一个隐藏的 conhost.exe，它的父进程恰好是那个 shell，
# 枚举子进程时会混进来，必须跳过。
_SKIP_PROCESS_NAMES = {"conhost.exe", "openconsole.exe"}


def _windows_child_processes(parent_pid: int) -> list[tuple[int, str]]:
    """列出某个 Windows 进程的直接子进程，返回（pid, 可执行文件名小写）。

    用 Toolhelp32 快照，一个系统调用把进程表拷出来，比 WMI 快得多，也不用装库。
    """
    import ctypes
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_char * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE

    snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return []

    try:
        entry = PROCESSENTRY32()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32)
        if not kernel32.Process32First(snapshot, ctypes.byref(entry)):
            return []
        children = []
        while True:
            if entry.th32ParentProcessID == parent_pid:
                name = entry.szExeFile.decode("mbcs", "replace").lower()
                children.append((int(entry.th32ProcessID), name))
            if not kernel32.Process32Next(snapshot, ctypes.byref(entry)):
                break
        return children
    finally:
        kernel32.CloseHandle(snapshot)


def _terminate_pid(pid: int) -> bool:
    """结束一个 Windows 进程，只申请 PROCESS_TERMINATE 权限。

    这里刻意不用 os.kill / taskkill：它们申请的是更大的权限（近似 PROCESS_ALL_ACCESS），
    在受限环境下会被拒绝访问。只申请"终止"这一项就够了。
    """
    import ctypes
    from ctypes import wintypes

    PROCESS_TERMINATE = 0x0001
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE

    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 1))
    finally:
        kernel32.CloseHandle(handle)


def _kill_tree(pid: int, depth: int = 0) -> bool:
    """先杀子进程再杀自己，避免 cmd /c xx.bat 这种套了一层的情况。

    跳过控制台宿主：杀掉它等于拆掉 shell 的控制台，shell 会跟着一起死。
    """
    killed = False
    if depth < 8:
        for child_pid, name in _windows_child_processes(pid):
            if name in _SKIP_PROCESS_NAMES:
                continue
            killed = _kill_tree(child_pid, depth + 1) or killed
    return _terminate_pid(pid) or killed


class LocalSession(BaseSession):
    kind = "local"

    def __init__(
        self,
        shell: str | None = None,
        use_pty: bool | None = None,
        cwd: str | None = None,
        env: dict | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.shell = shell
        self.cwd = cwd
        self.extra_env = env or {}
        self._is_windows = os.name == "nt"
        self._proc: subprocess.Popen | None = None
        self._master_fd: int | None = None

        self.dialect = detect_dialect(shell)

        if use_pty is None:
            use_pty = not self._is_windows     # Windows 没有 termios/pty
        self.use_pty = bool(use_pty) and not self._is_windows

        if self.dialect == "posix":
            self._payload_encoding = "utf-8"
            self.noop_command = ":"
            self.interrupt_signal_name = "SIGINT"
        else:
            self._payload_encoding = _console_input_encoding()
            # Windows 没有能收信号的控制台，实际做法是结束命令的子进程
            self.interrupt_signal_name = "kill-child"
            self.noop_command = "$null" if self.dialect == "powershell" else "ver >nul"

    # ------------------------------------------------------------------ 启动

    def _argv(self) -> list[str]:
        if self.dialect == "powershell":
            exe = self.shell or _find_powershell()
            # -Command - 表示"从 stdin 一行一行读命令执行"，正好是我们要的常驻入口
            return [exe, "-NoLogo", "-NoProfile", "-Command", "-"]
        if self.dialect == "cmd":
            exe = self.shell or os.environ.get("COMSPEC") or "cmd.exe"
            # /Q 关回显，/D 不跑 AutoRun 里的命令；不加 /K 也会一直从 stdin 读
            return [exe, "/Q", "/D"]
        exe = self.shell or "/bin/bash"
        # -s 表示从 stdin 读命令；不加 -i，避免 shell 打印提示符干扰输出
        return [exe, "--noprofile", "--norc", "-s"]

    def _spawn(self) -> None:
        env = dict(os.environ)
        env.update(self.extra_env)
        argv = self._argv()

        flags = 0
        if self._is_windows:
            # CREATE_NO_WINDOW：给子进程一个"没有窗口的控制台"。
            # 不加这两下会出问题：守护进程用 --detach 起来时自己没有控制台，
            # 这时再 spawn 一个控制台程序（powershell.exe / cmd.exe），
            # Windows 会自动给它开一个新的控制台窗口 —— 就是运行时会弹出来的那个黑框。
            flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW

        if self.use_pty:
            try:
                self._spawn_pty(argv, env)
                return
            except Exception:
                # 伪终端建不起来就退回管道，功能不受影响，只是有些程序按非终端处理
                self.use_pty = False

        self._proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=0,
            cwd=self.cwd,
            env=env,
            creationflags=flags,
            start_new_session=not self._is_windows,
        )

    def _spawn_pty(self, argv: list[str], env: dict) -> None:
        import fcntl
        import pty
        import termios

        master, slave = pty.openpty()

        def child_setup() -> None:
            # 自己开一个会话，并把 pty 设成控制终端：
            # 这样写 \x03 进主端才会变成 SIGINT 发给前台进程组
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)

        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                bufsize=0,
                cwd=self.cwd,
                env=env,
                preexec_fn=child_setup,
                close_fds=True,
            )
        finally:
            os.close(slave)
        self._master_fd = master

    def _bootstrap_command(self) -> str | None:
        if self.dialect == "cmd":
            # 把提示符固定下来，输出里就能按这个串把它切掉
            return f"prompt {PROMPT_PREFIX}$G"
        if self.dialect == "posix":
            # 关回显，顺手清掉一小时前的临时脚本，再拍一张终端状态快照
            return ("stty -echo 2>/dev/null; "
                    "find /tmp -maxdepth 1 -name '.psh_*.sh' -mmin +60 -delete 2>/dev/null; "
                    "stty -g 2>/dev/null")
        return None

    # ------------------------------------------------------------------ 读写

    def _send_bytes(self, data: bytes) -> None:
        if self._master_fd is not None:
            os.write(self._master_fd, data)
            return
        if self._proc is None or self._proc.stdin is None:
            raise RuntimeError("shell 进程不存在")
        self._proc.stdin.write(data)
        self._proc.stdin.flush()

    def _reader_loop(self) -> None:
        if self._master_fd is not None:
            try:
                while True:
                    try:
                        chunk = os.read(self._master_fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    self._feed(chunk)
            finally:
                self._feed_eof()
            return
        self._pump(self._proc.stdout)

    def _run_payload(self, command: str, token: str) -> bytes:
        if self.dialect == "posix":
            return self._posix_run_payload(command, token)
        return super()._run_payload(command, token)

    def _sentinel_line(self, token: str) -> str:
        if self.dialect == "powershell":
            # 先用 $? 记下"这条命令本身成不成功"，再看 $LASTEXITCODE。
            # 单看 $LASTEXITCODE 会拿到上一条原生命令的旧值（实测确认过）。
            # ${__c} 要带花括号，否则 PowerShell 会把后面的 _ 当成变量名的一部分。
            return (
                "$__ok=$?; $__c=$LASTEXITCODE; "
                "if($null -eq $__c){ if($__ok){$__c=0}else{$__c=1} }; "
                f'Write-Output ("__PSHEND_{token}_" + ${{__c}} + "_" + $env:USERNAME'
                ' + "@" + (Get-Location).Path + "__END__")'
            )
        if self.dialect == "cmd":
            # cmd 逐行解析，这一行的 %ERRORLEVEL% 在上一行执行完之后才展开，所以是对的
            return f"echo __PSHEND_{token}_%ERRORLEVEL%_%USERNAME%@%CD%__END__"
        # 用 id -un 而不是 $USER：sudo -s 之后 $USER 可能还是旧值，id -un 读的是真实 euid
        return (
            f"printf '__PSHEND_%s_%d_%s@%s__END__\\n' '{token}' $? \"$(id -un)\" \"$PWD\""
        )

    def _ready_line(self, token: str) -> str:
        # 启动时手边没有"上一条命令的退出码"，所以退出码直接写 0
        if self.dialect == "powershell":
            return (
                f'Write-Output ("__PSHEND_{token}_0_" + $env:USERNAME'
                ' + "@" + (Get-Location).Path + "__END__")'
            )
        if self.dialect == "cmd":
            return f"echo __PSHEND_{token}_0_%USERNAME%@%CD%__END__"
        return (
            f"printf '__PSHEND_%s_%d_%s@%s__END__\\n' '{token}' 0 \"$(id -un)\" \"$PWD\""
        )

    def _trailer_lines(self) -> list[str]:
        if self.dialect == "powershell":
            # 清掉退出码，避免下一条命令拿到旧值
            return ["$global:LASTEXITCODE=$null"]
        if self.dialect == "posix":
            # 收尾整份还原终端状态
            return [self._tty_restore_command()]
        return []

    def _clean_output_bytes(self, raw: bytes) -> bytes:
        if self.dialect != "cmd":
            return raw
        # cmd 每读一行之前都会先打一次提示符，而我们清空缓冲和它写提示符是并发的，
        # 所以提示符可能落在这次输出的开头；命令结束那一次则贴着结束标记，落在末尾。
        # 两种情况都切掉。cmd 是先打提示符再读命令，所以它只会出现在首尾。
        prompt = CMD_PROMPT.encode("ascii")
        newline = b"\r\n"
        changed = True
        while changed:
            changed = False
            for prefix in (newline + prompt, prompt):
                if raw.startswith(prefix):
                    raw = raw[len(prefix):]
                    changed = True
                    break
            for suffix in (newline + prompt, prompt):
                if raw.endswith(suffix):
                    raw = raw[: -len(suffix)]
                    changed = True
                    break
        return raw

    # ------------------------------------------------------------------ 状态与收尾

    def _alive(self) -> bool:
        if self._proc is None or self._proc.poll() is not None:
            return False
        return not self._eof

    def _signal_interrupt(self) -> bool:
        if self._master_fd is not None:
            # 有真正的伪终端，写 \x03 会由终端驱动转成 SIGINT
            os.write(self._master_fd, b"\x03")
            return True
        if self._is_windows:
            # Windows 的子进程是用管道驱动的，没有控制台，控制台事件送不进去：
            # GenerateConsoleCtrlEvent(CTRL_BREAK) 会返回成功但什么也不做，
            # 往 stdin 写 \x03 只会变成命令的一部分。所以换一条路 ——
            # 直接把 shell 当前正在跑的子进程结束掉，shell 自己会回到提示符。
            return self._kill_windows_children()
        if self._proc is None:
            return False
        # 用的是自己新开的会话，所以发这一组信号不会打到自己
        os.killpg(os.getpgid(self._proc.pid), signal.SIGINT)
        return True

    def _kill_windows_children(self) -> bool:
        """结束 shell 正在跑的子进程，相当于"中断这条命令"。

        只动子进程，不动 shell 本身，所以会话还能继续用。
        PowerShell 的 cmdlet（比如 Start-Sleep）是进程内执行的，没有子进程可杀，
        这种情况会返回 False，如实告诉调用方中断不了。
        """
        if self._proc is None:
            return False
        try:
            children = _windows_child_processes(self._proc.pid)
        except Exception:
            children = []
        # conhost 不是命令，杀了会把 shell 的控制台带走
        targets = [pid for pid, name in children if name not in _SKIP_PROCESS_NAMES]
        if not targets:
            return False
        return any(_kill_tree(pid) for pid in targets)

    def _terminate(self, force: bool = False) -> None:
        if self._master_fd is not None:
            try:
                os.close(self._master_fd)
            except OSError:
                pass
            self._master_fd = None
        if self._proc is None or self._proc.poll() is not None:
            return

        try:
            if self._is_windows:
                # 连同子进程一起收。只 TerminateProcess 掉 shell 的话，
                # 正在跑的命令（比如 ping）会变成孤儿一直跑下去，谁也管不到它。
                _kill_tree(self._proc.pid)
            elif force:
                self._proc.kill()
            else:
                os.killpg(os.getpgid(self._proc.pid), signal.SIGTERM)
        except Exception:
            pass

        # 兜底：确认 shell 自己确实没了，别只杀了子进程
        try:
            self._proc.wait(timeout=2)
        except Exception:
            try:
                self._proc.kill()
                self._proc.wait(timeout=2)
            except Exception:
                pass

    # ------------------------------------------------------------------ 文件传输

    def put(self, source: str, target: str) -> dict:
        """本机后端上"远端"就是本机，直接复制。"""
        shutil.copyfile(source, target)
        return {"source": source, "target": target, "bytes": os.path.getsize(target)}

    def get(self, target: str, destination: str) -> dict:
        shutil.copyfile(target, destination)
        return {"target": target, "destination": destination, "bytes": os.path.getsize(destination)}

    def describe(self) -> dict:
        return {
            "platform": "windows" if self._is_windows else "posix",
            "dialect": self.dialect,
            "shell": self._argv()[0],
            "pid": self._proc.pid if self._proc else None,
            "pty": self._master_fd is not None,
            "encoding": self._payload_encoding,
        }

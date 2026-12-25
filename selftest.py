"""边界与异常用例自测：跑一遍输出一张能直接贴进报告的表格。

用法：

    python selftest.py                      # 本机 local 后端，进程内测试
    python selftest.py --out 测试结果.md     # 同时把表格写成 Markdown
    python selftest.py --only 超时           # 只跑名字里含"超时"的用例

只依赖标准库。判断全部用 ASCII 比较，不受控制台编码影响。
"""

from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from psh.base import SessionBusy, SessionDead
from psh.client import DaemonClient
from psh.daemon import SessionServer
from psh.local import LocalSession, _windows_child_processes

WIN = os.name == "nt"


def cmd(win_command: str, posix_command: str) -> str:
    """按平台挑命令。"""
    return win_command if WIN else posix_command


CASES: list[dict] = []
CASES_CMD: list[dict] = []


def _register(bucket: list) -> callable:
    def decorator(name: str, action: str, expect: str):
        def register(func):
            bucket.append({"name": name, "action": action, "expect": expect, "func": func})
            return func

        return register

    return decorator


case = _register(CASES)
case_cmd = _register(CASES_CMD)


# ---------------------------------------------------------------------- 正常用例

@case("基础输出与退出码", "Write-Output hello / echo hello", "输出 hello，退出码 0")
def case_basic(ctx):
    record = ctx["session"].run(cmd("Write-Output hello", "echo hello"))
    return (
        record.output == "hello" and record.exit_code == 0,
        f"输出 {record.output!r}，退出码 {record.exit_code}",
    )


@case("状态保持：工作目录", "先切换目录，再在另一条命令里读当前目录", "读到切换后的目录")
def case_cwd(ctx):
    session = ctx["session"]
    if WIN:
        session.run("Set-Location $env:TEMP")
        expected = os.environ.get("TEMP", "")
        record = session.run("(Get-Location).Path")
    else:
        session.run("cd /tmp")
        expected = "/tmp"
        record = session.run("pwd")
    actual = record.output.strip().rstrip("\\/").lower()
    want = expected.strip().rstrip("\\/").lower()
    return actual.endswith(want), f"读到 {record.output!r}，期望结尾 {expected!r}"


@case("记录带回当前目录", "切换目录后，看记录的 cwd 和 status 的 cwd", "不用跑 pwd，记录的 cwd 就是切换后的目录")
def case_cwd_in_record(ctx):
    session = ctx["session"]
    if WIN:
        session.run("Set-Location $env:TEMP")
        expected = os.environ.get("TEMP", "")
    else:
        session.run("cd /tmp")
        expected = "/tmp"
    record = session.run(cmd("Write-Output .", "echo ."))
    cwd = record.cwd or ""
    reported = session.status()["cwd"] or ""
    ok = (
        cwd.rstrip("\\/").lower() == expected.rstrip("\\/").lower()
        and reported.rstrip("\\/").lower() == expected.rstrip("\\/").lower()
    )
    return ok, f"记录 cwd={cwd!r}，status cwd={reported!r}"


@case("记录带回当前用户", "看记录的 user 和系统里的用户名是否一致", "user 就是执行命令的用户，不用跑 whoami")
def case_user_in_record(ctx):
    session = ctx["session"]
    record = session.run(cmd("Write-Output .", "echo ."))
    expected = getpass.getuser()
    got = record.user or ""
    reported = session.status()["user"] or ""
    same = got.lower() == expected.lower() if WIN else got == expected
    reported_same = reported.lower() == expected.lower() if WIN else reported == expected
    ok = bool(got) and bool(reported) and same and reported_same
    return ok, f"记录 user={got!r}，status user={reported!r}，期望 {expected!r}"


@case("状态保持：环境变量", "先设变量，再在另一条命令里读出来", "读到 abc")
def case_env(ctx):
    session = ctx["session"]
    if WIN:
        session.run('$env:PSH_SELFTEST="abc"')
        record = session.run("Write-Output $env:PSH_SELFTEST")
    else:
        session.run("export PSH_SELFTEST=abc")
        record = session.run("echo $PSH_SELFTEST")
    return record.output == "abc", f"读到 {record.output!r}"


@case("空输入", "run('')", "不报错，退出码 0，输出为空")
def case_empty(ctx):
    record = ctx["session"].run("")
    return (
        record.exit_code == 0 and record.output == "",
        f"退出码 {record.exit_code}，输出 {record.output!r}",
    )


@case("输出结尾没有换行", 'Write-Host -NoNewline "abc" / printf abc', "输出正好是 abc，不多空格不多换行")
def case_no_newline(ctx):
    record = ctx["session"].run(cmd('Write-Host -NoNewline "abc"', "printf abc"))
    return record.output == "abc", f"输出 {record.output!r}"


@case("非零退出码", "cmd /c exit 3 / false", "退出码 3（POSIX 为 1）")
def case_exit_code(ctx):
    expected = 3 if WIN else 1
    record = ctx["session"].run(cmd("cmd /c exit 3", "false"))
    return record.exit_code == expected, f"退出码 {record.exit_code}，期望 {expected}"


@case("命令不存在", "no_such_command_xyz_123", "退出码非 0，并且确实收到了报错文本")
def case_missing_command(ctx):
    record = ctx["session"].run("no_such_command_xyz_123")
    # 不绑死报错文案：不同语言版本的 shell 说法不一样（"not recognized" /
    # "不是内部或外部命令" / "无法将...项识别为 cmdlet"），换了就挂。
    # 真正要验证的是两件事：退出码非 0，且报错文本被我们收上来了。
    captured = bool(record.output.strip())
    ok = record.exit_code not in (0, None) and captured
    return (
        ok,
        f"退出码 {record.exit_code}，输出 {len(record.output)} 字符，开头 {record.output[:60]!r}",
    )


@case("中文输入输出", 'Write-Output "中文测试 ok"', "输出与输入完全一致")
def case_cjk(ctx):
    expected = "中文测试 ok"
    record = ctx["session"].run(cmd(f'Write-Output "{expected}"', f"echo {expected}"))
    return record.output == expected, f"输出 {record.output!r}，与输入一致={record.output == expected}"


# ---------------------------------------------------------------------- 异常用例

@case("命令超时", "Start-Sleep 3，timeout=0.4", "返回 timeout、退出码为空、会话进入忙碌")
def case_timeout(ctx):
    session = ctx["session"]
    record = session.run(cmd("Start-Sleep 3", "sleep 3"), timeout=0.4)
    status = session.status()
    ok = record.status == "timeout" and record.exit_code is None and not status["accepting"]
    return ok, f"status={record.status}，退出码={record.exit_code}，会话={status['state']}"


@case("超时后自愈", "等上面那条命令自己跑完，再看状态和历史", "会话回到空闲，那条记录被改写成 ok")
def case_timeout_recover(ctx):
    session = ctx["session"]
    deadline = time.time() + 15
    while time.time() < deadline:
        if session.status()["accepting"]:
            break
        time.sleep(0.1)
    record = session.history_last(1)[0]
    status = session.status()
    ok = status["accepting"] and record.status == "ok" and record.exit_code == 0
    return ok, f"会话={status['state']}，记录={record.status}，退出码={record.exit_code}"


@case("忙时拒绝新命令", "一条命令还在跑时再发一条", "抛出 SessionBusy，不会插队执行")
def case_busy(ctx):
    session = ctx["session"]
    outcome: dict = {}

    def worker():
        try:
            outcome["record"] = session.run(cmd("Start-Sleep 2", "sleep 2"), timeout=15)
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    time.sleep(0.4)
    try:
        session.run(cmd("Write-Output x", "echo x"), timeout=2)
        result = (False, "第二条命令没有被拒绝")
    except SessionBusy as exc:
        result = (True, f"抛出 SessionBusy：{exc}")
    thread.join(timeout=20)
    return result


@case("超长输出截断", "输出两万行", "truncated=True，记录里保留首尾")
def case_truncate(ctx):
    record = ctx["session"].run(cmd("1..20000 | ForEach-Object { $_ }", "seq 1 20000"), timeout=60)
    return (
        record.truncated,
        f"truncated={record.truncated}，保留 {len(record.output)} 字符",
    )


# ---------------------------------------------------------------------- 历史查询

@case("取最近 k 条", "连跑 3 条后 history_last(3)", "正好 3 条，序号递增，内容是最近那几条")
def case_history(ctx):
    session = ctx["session"]
    for index in range(3):
        session.run(cmd(f"Write-Output h{index}", f"echo h{index}"))
    records = session.history_last(3)
    seqs = [record.seq for record in records]
    ok = len(records) == 3 and seqs == sorted(seqs) and records[-1].output == "h2"
    return ok, f"条数={len(records)}，序号={seqs}，最后输出={records[-1].output!r}"


@case("增量拉取", "history_since(倒数第三条的序号)", "只返回序号更大的记录，且按序排列")
def case_history_since(ctx):
    session = ctx["session"]
    base = session.history_last(1)[0].seq - 2
    records = session.history_since(base)
    seqs = [record.seq for record in records]
    # 只该拿到序号大于 base 的那两条，且按顺序
    expected = [base + 1, base + 2]
    ok = seqs == expected
    return ok, f"since={base}，返回序号={seqs}，期望 {expected}"


# ---------------------------------------------------------------------- 会话与守护进程

@case(
    "中断外部命令",
    'ping -n 8（timeout=0.4，然后 interrupt）',
    "interrupt 后很快回到空闲，那条记录标成 interrupted",
)
def case_interrupt(ctx):
    session = ctx["session"]
    record = session.run(cmd("ping -n 8 127.0.0.1 | Out-Null", "sleep 8"), timeout=0.4)
    if record.status != "timeout":
        return False, f"没进入超时状态，实际 {record.status}"

    started = time.time()
    result = session.interrupt(grace=5)
    elapsed = time.time() - started
    status = session.status()
    latest = session.history_last(1)[0]
    ok = (
        result.get("recovered") is True
        and status["accepting"]
        and latest.status == "interrupted"
        and elapsed < 3
    )
    return ok, (f"recovered={result.get('recovered')}，耗时 {elapsed:.2f}s，"
                f"会话={status['state']}，记录={latest.status}")


@case(
    "交互式命令",
    "start 一条会等输入的命令，send 一行进去，finish 收尾",
    "输出里出现送进去的值，记录 status=ok",
)
def case_interactive(ctx):
    session = ctx["session"]
    command = cmd(
        '$x = Read-Host; Write-Output ("got " + $x)',
        'read -r x; echo "got $x"',
    )
    session.start_command(command)
    time.sleep(0.4)
    session.send("Alice")
    record = session.finish(timeout=10)
    text = record.output.replace("\r", "")
    ok = record.status == "ok" and "got Alice" in text
    return ok, f"status={record.status}，输出={record.output[:80]!r}"


@case("传文件", "写个本地文件 put 过去，再读回来", "内容一致，引号和 $ 不被 shell 动")
def case_put(ctx):
    session = ctx["session"]
    source = os.path.join(tempfile.gettempdir(), "psh_put_src.txt")
    with open(source, "w", encoding="utf-8") as handle:
        handle.write("upload-ok 'quote' $dollar\n")
    target = os.path.join(tempfile.gettempdir(), "psh_put_dst.txt")
    result = session.put(source, target)
    try:
        record = session.run(cmd(f'Get-Content "{target}"', f'cat "{target}"'))
        text = record.output
        ok = "upload-ok" in text and "'quote'" in text and "$dollar" in text
        return ok, f"传了 {result['bytes']} 字节，读回 {text!r}"
    finally:
        for path in (source, target):
            try:
                os.remove(path)
            except OSError:
                pass


@case("会话结束后拒绝执行", "新会话里执行 exit，再发一条命令", "状态变 dead，再执行抛 SessionDead")
def case_dead(ctx):
    session = LocalSession()
    session.start()
    try:
        session.run("exit")
        status = session.status()
        try:
            session.run(cmd("Write-Output x", "echo x"), timeout=5)
            rejected = False
        except SessionDead:
            rejected = True
        ok = status["state"] == "dead" and not status["alive"] and rejected
        return ok, f"state={status['state']}，alive={status['alive']}，再执行被拒={rejected}"
    finally:
        session.close()


@case("守护进程层", "起一个本地服务，用客户端 ping/run/history", "三步都成功，状态跨连接保持")
def case_daemon(ctx):
    session = LocalSession()
    session.start()
    server = SessionServer(("127.0.0.1", 0), session)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = DaemonClient(port=server.server_address[1])
    steps = []
    try:
        steps.append(client.call("ping").get("pong") is True)
        client.run(cmd("Set-Location $env:TEMP", "cd /tmp"))
        record = client.run(cmd("(Get-Location).Path", "pwd"))
        steps.append(record["exit_code"] == 0)
        steps.append(client.history(2)["count"] == 2)
    finally:
        try:
            client.close()
        except Exception:
            pass
        try:
            server.shutdown()
        except Exception:
            pass
        server.server_close()
    return all(steps), f"ping/run/history 各步={steps}"


# ---------------------------------------------------------------------- 混合编码

@case("混合编码按行解码", "同一块输出里混着 UTF-8 中文、GBK 中文和一个坏字节",
      "每行独立解码：UTF-8 和 GBK 都正确，坏字节只影响自己那行")
def case_decode_mixed(ctx):
    from psh.base import decode_output

    raw = "A 中文\n".encode("utf-8") + b"\xd6\xd0\xce\xc4\n" + b"caf\xe9"
    lines = decode_output(raw).split("\n")
    want = ["A 中文", "中文", "caf\ufffd"]
    return (
        lines == want,
        f"解出 {lines!r}，期望 {want!r}",
    )


# ---------------------------------------------------------------------- 模式推断

@case("模式推断（纯函数）", "给一组命令行，看 guess_mode 认出的程序名",
      "包装词/选项/选项值/环境变量前缀都能跳过，只留下真正的程序")
def case_guess_mode(ctx):
    from psh.base import guess_mode

    table = [
        ("sudo -n mysql psh_test", "mysql"),
        ("sudo -u testuser python3", "python3"),
        ("sudo -n -u testuser python3", "python3"),
        ("env FOO=1 python3", "python3"),
        ("timeout 5 python3", "python3"),
        ("nice -n 5 python3", "python3"),
        ("cd /x && node", "node"),
        ("python3 -i", "python3"),
        ("sudo -s", "shell"),
    ]
    bad = [(c, guess_mode(c), want) for c, want in table if guess_mode(c) != want]
    if bad:
        return False, "；".join(f"{c!r} -> {got!r}（期望 {want!r}）" for c, got, want in bad)
    return True, f"{len(table)} 组命令行全部推断正确"


# ---------------------------------------------------------------------- cmd 方言

@case_cmd("cmd 基本输出", "echo hello", "输出 hello，退出码 0")
def cmd_basic(ctx):
    record = ctx["session"].run("echo hello")
    return record.output == "hello" and record.exit_code == 0, f"输出 {record.output!r}，退出码 {record.exit_code}"


@case_cmd("cmd 提示符不混进输出", "echo A（cmd 每行都会打提示符）", "输出正好是 A，不含提示符 __PSH__")
def cmd_prompt(ctx):
    record = ctx["session"].run("echo A")
    clean = "__PSH__" not in record.output and record.output == "A"
    return clean, f"输出 {record.output!r}，含提示符={'__PSH__' in record.output}"


@case_cmd("cmd 状态保持：目录", "cd C:\\Windows 后，另一条命令里 cd", "读到 C:\\Windows")
def cmd_cwd(ctx):
    session = ctx["session"]
    session.run(r"cd C:\Windows")
    record = session.run("cd")
    return (
        record.output.strip().lower().endswith(r"c:\windows"),
        f"读到 {record.output!r}",
    )


@case_cmd("cmd 状态保持：环境变量", "set DEMO=kept 后读 %DEMO%", "读到 kept")
def cmd_env(ctx):
    session = ctx["session"]
    session.run("set DEMO=kept")
    record = session.run("echo %DEMO%")
    return record.output == "kept", f"读到 {record.output!r}"


@case_cmd("cmd 退出码", "cmd /c exit 3", "退出码 3")
def cmd_exit_code(ctx):
    record = ctx["session"].run("cmd /c exit 3")
    return record.exit_code == 3, f"退出码 {record.exit_code}"


@case_cmd("cmd 未知命令", "no_such_command_xyz", "退出码 9009，并且确实收到了报错文本")
def cmd_missing(ctx):
    record = ctx["session"].run("no_such_command_xyz")
    # 同样不绑死英文文案；9009 本身就是 cmd 的"命令不存在"
    captured = bool(record.output.strip())
    ok = record.exit_code == 9009 and captured
    return (
        ok,
        f"退出码 {record.exit_code}，输出 {len(record.output)} 字符，开头 {record.output[:60]!r}",
    )


@case_cmd("cmd 多行输出", "dir C:\\Windows\\System32\\drivers\\etc", "多行输出干净，没有提示符残留")
def cmd_multiline(ctx):
    record = ctx["session"].run(r"dir C:\Windows\System32\drivers\etc")
    lines = [line for line in record.output.splitlines() if line.strip()]
    ok = len(lines) >= 5 and "__PSH__" not in record.output
    return ok, f"{len(lines)} 行有效内容，含提示符={'__PSH__' in record.output}"


@case_cmd("关闭不留孤儿进程", "跑一条长命令后 close", "shell 和它的子进程都消失")
def cmd_close_tree(ctx):
    """close 只杀 shell 的话，正在跑的 ping 会变孤儿一直跑 —— 这个用例专门盯它。"""
    session = LocalSession(shell="cmd.exe")
    session.start()
    shell_pid = session._proc.pid
    try:
        session.run("ping -n 30 127.0.0.1 >nul", timeout=0.4)
        time.sleep(0.3)
        children = [pid for pid, _name in _windows_child_processes(shell_pid)]
    finally:
        session.close()

    time.sleep(1.0)
    watched = children + [shell_pid]
    alive = [pid for pid in watched if _pid_exists(pid)]
    return (
        not alive,
        f"关闭前子进程={children}，shell={shell_pid}；关闭后仍存活={alive}",
    )


def _pid_exists(pid: int) -> bool:
    """tasklist 查一下这个 pid 还在不在（找不到时输出为空）。"""
    proc = subprocess.run(
        ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
        capture_output=True,
        text=True,
        errors="replace",
    )
    return str(pid) in proc.stdout


@case_cmd("cmd 会话结束", "执行 exit", "状态变 dead，再执行被拒绝")
def cmd_dead(ctx):
    session = ctx["session"]
    session.run("exit")
    status = session.status()
    try:
        session.run("echo x", timeout=5)
        rejected = False
    except SessionDead:
        rejected = True
    return status["state"] == "dead" and rejected, f"state={status['state']}，再执行被拒={rejected}"


# ---------------------------------------------------------------------- 输出

def render_table(rows: list[dict]) -> str:
    def cell(text: str) -> str:
        text = str(text).replace("|", "\\|").replace("\n", " ")
        return text if len(text) <= 100 else text[:97] + "..."

    lines = [
        "| 用例 | 输入 / 操作 | 预期 | 实际 | 结果 |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        mark = "通过" if row["ok"] else "**未通过**"
        lines.append(
            f"| {cell(row['name'])} | {cell(row['action'])} | {cell(row['expect'])} "
            f"| {cell(row['actual'])} | {mark} |"
        )
    return "\n".join(lines)


def run_suite(cases: list[dict], factory, title: str) -> list[dict]:
    """用一个新的会话跑一整套用例。"""
    session = factory()
    ctx = {"session": session}
    rows: list[dict] = []
    print(f"\n===== {title}（{session.describe().get('shell')} / "
          f"{session.describe().get('dialect')}）=====")
    try:
        session.start()
        for item in cases:
            begin = time.time()
            try:
                ok, actual = item["func"](ctx)
            except Exception as exc:  # noqa: BLE001
                ok, actual = False, f"用例自己抛异常：{type(exc).__name__}: {exc}"
            rows.append(
                {
                    "name": item["name"],
                    "action": item["action"],
                    "expect": item["expect"],
                    "actual": actual,
                    "ok": ok,
                    "elapsed": round(time.time() - begin, 2),
                }
            )
            print(f"[{'PASS' if ok else 'FAIL'}] {item['name']}  ({rows[-1]['elapsed']}s)  {actual}")
    finally:
        session.close()
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="psh 边界与异常用例自测")
    parser.add_argument("--out", default=None, help="把结果写成 Markdown 文件")
    parser.add_argument("--only", default=None, help="只跑名字里含该子串的用例")
    parser.add_argument("--no-cmd", action="store_true", help="跳过 cmd 方言那一组")
    args = parser.parse_args()

    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    # 输出流的错误处理与 cli 保持一致
    try:
        from psh.cli import configure_output
        configure_output()
    except Exception:
        pass

    def pick(cases):
        if not args.only:
            return cases
        return [item for item in cases if args.only in item["name"]]

    started = time.time()
    suites = [
        (
            "主用例（本机默认 shell）",
            pick(CASES),
            lambda: LocalSession(history_limit=200),
        )
    ]
    if WIN and not args.no_cmd:
        suites.append(
            (
                "cmd 方言",
                pick(CASES_CMD),
                lambda: LocalSession(shell="cmd.exe", history_limit=50),
            )
        )

    sections = []
    for title, cases, factory in suites:
        if not cases:
            continue
        sections.append((title, run_suite(cases, factory, title)))

    all_rows = [row for _, rows in sections for row in rows]
    passed = sum(1 for row in all_rows if row["ok"])
    total = len(all_rows)

    for title, rows in sections:
        print(f"\n### {title}\n")
        print(render_table(rows))
    print()
    print(f"共 {total} 项，通过 {passed} 项，失败 {total - passed} 项，"
          f"耗时 {time.time() - started:.1f}s")

    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("# psh 边界与异常用例测试结果\n\n")
            handle.write(f"- 平台：{'Windows' if WIN else 'POSIX'}，Python {sys.version.split()[0]}\n")
            handle.write(f"- 合计：{total} 项，通过 {passed} 项\n")
            for title, rows in sections:
                handle.write(f"\n## {title}\n\n")
                handle.write(render_table(rows) + "\n")
        print(f"已写入 {args.out}")

    return 1 if passed != total else 0


if __name__ == "__main__":
    raise SystemExit(main())

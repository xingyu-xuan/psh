"""命令行入口：serve / run / status / history / interrupt / close / repl。

两种用法：

    # 先起守护进程（保持状态的会话在它里面）
    python -m psh serve --backend local

    # 再在别的终端里发命令，状态是连续的
    python -m psh run "cd C:\\Windows"
    python -m psh run "(Get-Location).Path"
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time

from .client import DaemonClient, DaemonError
from .daemon import SessionServer

DEFAULT_PORT = 8765


# ---------------------------------------------------------------------- 端口记忆

def _state_dir() -> str:
    """放小状态文件的地方（最近一次启动的端口就记在这里）。"""
    path = os.path.join(tempfile.gettempdir(), "psh")
    os.makedirs(path, exist_ok=True)
    return path


def _last_port_file() -> str:
    return os.path.join(_state_dir(), "last-port")


def _remember_port(port: int) -> None:
    """serve 起成功之后记一下，客户端不带 --port 时就用它。"""
    try:
        with open(_last_port_file(), "w", encoding="utf-8") as handle:
            handle.write(str(port))
    except OSError:
        pass


def _resolve_port(args) -> int:
    """优先级：命令行显式指定 > 最近一次启动的端口 > 默认 8765。

    这条是为了治"忘了加 --port"——客户端会去连 8765，然后报一个
    "连不上守护进程"，看着像服务挂了，其实是找错门了。
    """
    if args.port:
        return args.port
    try:
        with open(_last_port_file(), encoding="utf-8") as handle:
            remembered = int(handle.read().strip())
        print(f"[psh] 没指定 --port，用最近一次启动的端口 {remembered}", file=sys.stderr)
        return remembered
    except (OSError, ValueError):
        return DEFAULT_PORT


# ---------------------------------------------------------------------- 配置文件

REMOTE_CONFIG_NAME = "psh.remote.json"


def _apply_remote_config(args) -> None:
    """从配置文件补齐 ssh 参数，省得每次 `serve` 都敲一长串。

    查找顺序：``--config`` 指定的路径 → 当前目录的 ``psh.remote.json`` →
    用户目录的 ``~/.psh/remote.json``。第二项方便在项目里临时用，第三项适合放
    "本机才有"的真实连接信息（不进版本库）。

    规则是"命令行优先"：参数上已经给了的值不会被文件覆盖。

    文件长这样（``key`` 是私钥路径，``port`` 是守护进程监听端口）::

        {
          "backend": "ssh",
          "host": "192.0.2.10",
          "user": "ubuntu",
          "key": "C:\\\\keys\\\\vm_key.pem",
          "port": 9060
        }
    """
    explicit = getattr(args, "config", None)
    if explicit:
        candidates = [explicit]
    else:
        candidates = [
            os.path.join(os.getcwd(), REMOTE_CONFIG_NAME),
            os.path.join(os.path.expanduser("~"), ".psh", "remote.json"),
        ]
    path = next((item for item in candidates if os.path.exists(item)), None)
    if path is None:
        if explicit:
            raise SystemExit(f"配置文件不存在：{explicit}")
        return
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise SystemExit(f"读不了配置文件 {path}：{exc}")
    if not isinstance(data, dict):
        raise SystemExit(f"配置文件应该是一个 JSON 对象：{path}")

    if args.backend is None:
        args.backend = data.get("backend") or ("ssh" if data.get("host") else "local")
    if args.backend == "ssh":
        args.ssh_host = args.ssh_host or data.get("host")
        args.ssh_user = args.ssh_user or data.get("user")
        args.ssh_key = args.ssh_key or data.get("key")
        if data.get("ssh_port") and args.ssh_port == 22:
            args.ssh_port = int(data["ssh_port"])
    if data.get("port") and args.port == DEFAULT_PORT:
        args.port = int(data["port"])


# ---------------------------------------------------------------------- 后台启动

def _detach_flags() -> int:
    """让子进程脱离当前终端：父进程退出、窗口关掉，它都还在。"""
    if os.name != "nt":
        return 0
    DETACHED_PROCESS = 0x00000008          # 不继承控制台
    CREATE_NEW_PROCESS_GROUP = 0x00000200  # 有自己的进程组，别跟着 Ctrl-C 一起走
    return DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP


def _serve_argv(args) -> list[str]:
    """把当前参数原样重组成一条 serve 命令，交给子进程去跑。"""
    argv = [
        "serve",
        "--backend", args.backend,
        "--bind", args.bind,
        "--port", str(args.port),
        "--history-limit", str(args.history_limit),
    ]
    if args.token:
        argv += ["--token", args.token]
    if args.shell:
        argv += ["--shell", args.shell]
    if args.cwd:
        argv += ["--cwd", args.cwd]
    if args.pty is True:
        argv.append("--pty")
    elif args.pty is False:
        argv.append("--no-pty")
    if args.ssh_host:
        argv += ["--ssh-host", args.ssh_host]
    if args.ssh_user:
        argv += ["--ssh-user", args.ssh_user]
    if args.ssh_port:
        argv += ["--ssh-port", str(args.ssh_port)]
    if args.ssh_key:
        argv += ["--ssh-key", args.ssh_key]
    if args.ssh_password_env:
        argv += ["--ssh-password-env", args.ssh_password_env]
    return argv


def _start_detached(args) -> int:
    """在后台起一个守护进程，本窗口立刻回到提示符。"""
    # 端口上已经有人在应答就不用再起一个
    try:
        DaemonClient(port=args.port, token=args.token, connect_timeout=0.5).call("ping")
        print(f"[psh] 端口 {args.port} 上已经有一个会话在跑，不用重复启动", file=sys.stderr)
        return 1
    except DaemonError:
        pass

    state_dir = os.path.join(tempfile.gettempdir(), "psh")
    os.makedirs(state_dir, exist_ok=True)
    log_path = os.path.join(state_dir, f"serve-{args.port}.log")

    argv = [sys.executable, "-m", "psh"] + _serve_argv(args)
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(
            argv,
            cwd=os.getcwd(),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=_detach_flags(),
            start_new_session=(os.name != "nt"),
            close_fds=True,
        )

    # 等它真的能应答再返回，否则"启动了"是句空话
    deadline = time.time() + 25
    while time.time() < deadline:
        try:
            DaemonClient(port=args.port, token=args.token, connect_timeout=0.5).call("ping")
            _remember_port(args.port)
            print(f"[psh] 已在后台启动  pid={proc.pid}  端口={args.port}")
            print(f"[psh] 日志：{log_path}")
            # Windows 上 `python` 可能只是应用商店的占位符，`py` 才是可靠的启动器
            launcher = "py" if os.name == "nt" else "python"
            print(f"[psh] 用完记得关：{launcher} -m psh close --port {args.port}")
            return 0
        except DaemonError:
            if proc.poll() is not None:
                break
            time.sleep(0.2)

    print(f"[psh] 后台启动失败（子进程退出码 {proc.poll()}），日志：{log_path}", file=sys.stderr)
    try:
        with open(log_path, encoding="utf-8", errors="replace") as handle:
            print(handle.read()[-800:], file=sys.stderr)
    except OSError:
        pass
    return 1


# ---------------------------------------------------------------------- 构造会话

def build_session(args) -> object:
    if args.backend == "local":
        from .local import LocalSession

        return LocalSession(
            shell=args.shell,
            use_pty=args.pty,
            cwd=args.cwd,
            history_limit=args.history_limit,
        )

    if args.backend == "ssh":
        from .ssh import SSHSession

        if not args.ssh_host:
            raise SystemExit("--backend ssh 需要同时给出 --ssh-host")
        password = None
        if args.ssh_password_env:
            password = os.environ.get(args.ssh_password_env)
            if password is None:
                raise SystemExit(f"环境变量 {args.ssh_password_env} 里没有密码")
        return SSHSession(
            host=args.ssh_host,
            username=args.ssh_user,
            port=args.ssh_port,
            password=password,
            key_filename=args.ssh_key,
            history_limit=args.history_limit,
        )

    raise SystemExit(f"未知后端：{args.backend}")


def make_client(args) -> DaemonClient:
    return DaemonClient(host=args.host, port=_resolve_port(args), token=args.token)


# ---------------------------------------------------------------------- 子命令

def cmd_serve(args) -> int:
    _apply_remote_config(args)
    if args.backend is None:
        args.backend = "local"
    if args.detach:
        return _start_detached(args)

    session = build_session(args)
    try:
        session.start()
    except Exception as exc:
        print(f"[psh] 会话启动失败：{exc}", file=sys.stderr)
        return 1

    server = SessionServer((args.bind, args.port), session, token=args.token)
    host, port = server.server_address[:2]
    _remember_port(port)
    print(f"[psh] {session.kind} 会话已就绪，监听 {host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[psh] 收到 Ctrl-C，正在关闭会话", flush=True)
    finally:
        session.close()
        server.server_close()
    return 0


def cmd_run(args) -> int:
    # 命令写成 "-" 表示从标准输入读。
    # 这么做得有原因：Windows PowerShell 把参数传给原生程序时会把参数里成对的双引号吃掉，
    # 于是 run '$env:A="x"' 到 Python 这边已经变成 $env:A=x 了。走 stdin 可以完全绕开引号问题。
    if args.command == ["-"]:
        command = sys.stdin.read()
    else:
        command = " ".join(args.command)

    client = DaemonClient(
        host=args.host, port=_resolve_port(args), token=args.token,
        timeout=(args.timeout + 30) if args.timeout and args.timeout > 0 else 86400,
    )
    try:
        record = client.run(command, timeout=args.timeout)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(record, ensure_ascii=False, indent=2))
    elif record["output"]:
        print(record["output"])

    if not args.quiet:
        code = "-" if record["exit_code"] is None else record["exit_code"]
        flag = "（输出已截断）" if record["truncated"] else ""
        where = ""
        if record.get("user"):
            where += f"  user={record['user']}"
        if record.get("cwd"):
            where += f"  cwd={record['cwd']}"
        print(
            f"[psh] {record['status']} exit={code} {record['duration']}s{where}{flag}",
            file=sys.stderr,
        )
        if record["status"] == "timeout":
            print(
                "[psh] 提示：如果这条命令是在等输入（mysql / vim / 密码提示），"
                '用 send "..." 送一行进去，再用 read 看回显',
                file=sys.stderr,
            )

    if record["status"] == "timeout":
        return 124
    if record["exit_code"] is None:
        return 1
    return record["exit_code"]


def cmd_status(args) -> int:
    client = make_client(args)
    try:
        info = client.status()
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    state = info["state"]
    flag = {
        "idle": "空闲，可以接新命令",
        "busy": "正忙，有命令还在跑",
        "dead": "已结束",
        "new": "未启动",
    }.get(state, state)
    target = info.get("target") or {}
    if isinstance(target, dict) and info["backend"] == "ssh":
        target_text = (
            f"{target.get('username')}@{target.get('host')}:{target.get('port')}"
            f"  connected={target.get('connected')}"
        )
    elif isinstance(target, dict):
        target_text = (
            f"{target.get('shell')}  pid={target.get('pid')}"
            f"  pty={target.get('pty')}  encoding={target.get('encoding')}"
        )
    else:
        target_text = str(target)
    print(f"会话   {info['backend']}  {target_text}")
    print(f"状态   {state}（{flag}）")
    print(f"可用   alive={info['alive']}  accepting={info['accepting']}")
    if info.get("user"):
        print(f"用户   {info['user']}")
    if info.get("cwd"):
        print(f"目录   {info['cwd']}")
    mode = info.get("mode") or "shell"
    if mode != "shell":
        print(f"模式   {mode}（在 {info.get('mode_command')!r} 里）已经待了 {info.get('mode_seconds')}s")
    if info["current"]:
        current = info["current"]
        print(f"在跑   #{current['seq']} {current['command']!r} 已 {current['running_seconds']}s")
    print(f"统计   已执行 {info['commands_run']} 条，历史保留 {info['history_len']} 条，"
          f"运行 {info['uptime']}s")
    if info["reason"]:
        print(f"原因   {info['reason']}")
    return 0


def cmd_doctor(args) -> int:
    """三段自检：守护进程能不能连、会话状态对不对、标记能不能往返。

    第三段是重点。我们踩过的故障里，最坑的一种是"命令明明跑了、输出也回来了，
    但结束标记没回来"，会话就一直忙。光看 status 看不出来，必须真的跑一条命令。
    """
    client = make_client(args)

    print("[1/3] 守护进程")
    started = time.time()
    try:
        info = client.call("ping")
    except DaemonError as exc:
        print(f"      失败：{exc}")
        return 2
    print(f"      OK  后端={info.get('backend')}  {(time.time() - started) * 1000:.0f}ms")

    print("[2/3] 会话状态")
    status = client.status()
    print(f"      state={status['state']}  alive={status['alive']}  accepting={status['accepting']}")
    print(f"      user={status.get('user')}  cwd={status.get('cwd')}  uptime={status['uptime']}s")
    if not status["alive"]:
        print("      会话已经死了，只能重开（close 之后重新 serve）")
        return 1

    print("[3/3] 标记往返（真的跑一条命令）")
    if not status["accepting"]:
        print("      会话正忙，跳过往返测试。先用 status 轮询，或 interrupt / close")
        return 1

    began = time.time()
    try:
        record = client.run("echo __psh_doctor__", timeout=5)
    except DaemonError as exc:
        print(f"      失败：{exc}")
        return 1
    cost = (time.time() - began) * 1000

    if record["status"] == "ok" and "__psh_doctor__" in record["output"]:
        print(f"      OK  {cost:.0f}ms  exit={record['exit_code']}")
        print("\n结论：健康")
        return 0

    print(f"      异常：status={record['status']}  输出={record['output']!r}")
    print("      这是「命令跑了但标记没回来」的故障形态：")
    print("      可以用 finish 补发标记收尾，或者 close 之后重开一个新会话")
    return 1


def cmd_history(args) -> int:
    client = make_client(args)
    try:
        if args.since is not None:
            payload = client.history_since(args.since)
        else:
            payload = client.history(args.k)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    records = payload["records"]
    if not records:
        print("（历史里还没有记录）")
        return 0
    for record in records:
        print(record["summary"] if "summary" in record else _summary(record))
        if record["output"]:
            for line in record["output"].splitlines():
                print(f"    {line}")
        print()
    return 0


def _summary(record: dict) -> str:
    code = "-" if record["exit_code"] is None else record["exit_code"]
    where = f"  user={record['user']}" if record.get("user") else ""
    if record.get("cwd"):
        where += f"  cwd={record['cwd']}"
    return (
        f"[{record['seq']}] ({record['status']}, exit={code}, {record['duration']}s) "
        f"{record['command']}{where}"
    )


def cmd_start(args) -> int:
    """只发命令、不发标记 —— 给交互式程序用。"""
    command = sys.stdin.read().rstrip("\n") if args.command == ["-"] else " ".join(args.command)
    client = make_client(args)
    try:
        result = client.start(command)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[psh] 已开始 #{result['seq']}：{result['command']}")
        print("[psh] 结束标记还没发；用 send / read 交互，最后用 finish 收尾")
    return 0


def cmd_finish(args) -> int:
    client = make_client(args)
    try:
        record = client.finish(timeout=args.timeout)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(record, ensure_ascii=False, indent=2))
    elif record["output"]:
        print(record["output"])

    code = "-" if record["exit_code"] is None else record["exit_code"]
    where = ""
    if record.get("user"):
        where += f"  user={record['user']}"
    if record.get("cwd"):
        where += f"  cwd={record['cwd']}"
    print(f"[psh] {record['status']} exit={code} {record['duration']}s{where}", file=sys.stderr)
    return 0 if record["status"] == "ok" else 124


def cmd_put(args) -> int:
    client = make_client(args)
    try:
        result = client.put(args.source, args.target)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(f"[psh] 已上传 {result['bytes']} 字节：{result['source']} -> {result['target']}")
    return 0


def cmd_get(args) -> int:
    client = make_client(args)
    try:
        result = client.get(args.target, args.destination)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(f"[psh] 已下载 {result['bytes']} 字节：{result['target']} -> {result['destination']}")
    return 0


def cmd_send(args) -> int:
    # 和 run 一样支持从标准输入读，避免引号被 shell 吃掉
    text = sys.stdin.read().rstrip("\n") if args.text == ["-"] else " ".join(args.text)
    client = make_client(args)
    try:
        result = client.send(text)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"[psh] 已送入 {result['bytes']} 字节")
    return 0


def cmd_read(args) -> int:
    client = make_client(args)
    try:
        payload = client.read(wait=args.wait)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif payload["text"]:
        print(payload["text"])
    return 0


def cmd_interrupt(args) -> int:
    client = make_client(args)
    try:
        result = client.interrupt(grace=args.grace)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("interrupted") else 1


def cmd_close(args) -> int:
    client = make_client(args)
    try:
        client.close(force=args.force)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    print("[psh] 会话已关闭")
    return 0


def cmd_repl(args) -> int:
    client = make_client(args)
    print("[psh] 交互模式：直接输入 shell 命令，输入 exit 退出（退出的是这个客户端，不是会话）")
    while True:
        try:
            line = input("psh> ")
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if line.strip() in ("exit", "quit"):
            break
        if not line.strip():
            continue
        try:
            record = client.run(line, timeout=args.timeout)
        except DaemonError as exc:
            print(f"错误：{exc}", file=sys.stderr)
            continue
        if record["output"]:
            print(record["output"])
        code = "-" if record["exit_code"] is None else record["exit_code"]
        print(f"[psh] {record['status']} exit={code} {record['duration']}s", file=sys.stderr)
    return 0


# ---------------------------------------------------------------------- 参数解析

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m psh",
        description="保持终端状态的命令行会话：先 serve 起会话，再在别的终端里 run/status/history。",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    serve = subparsers.add_parser("serve", help="启动守护进程并保持一个会话")
    serve.add_argument("--backend", choices=["local", "ssh"], default=None,
                        help="local（本机 shell）或 ssh（远端）；不写就看配置文件")
    serve.add_argument(
        "--detach", action="store_true",
        help="在后台启动，本窗口立刻返回（不然这个窗口就得一直挂着监听）",
    )
    serve.add_argument("--bind", default="127.0.0.1", help="监听地址，默认只监听本机")
    serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    serve.add_argument("--token", default=None, help="可选的访问口令，客户端要带同样的值")
    serve.add_argument("--history-limit", type=int, default=50, help="历史保留多少条")
    serve.add_argument(
        "--shell", default=None,
        help="指定 shell 解释器（按可执行文件名认方言：powershell / pwsh、cmd、bash / sh / zsh）",
    )
    serve.add_argument("--cwd", default=None, help="会话初始工作目录")
    serve.add_argument(
        "--pty", action=argparse.BooleanOptionalAction, default=None,
        help="是否使用伪终端（仅 POSIX 有效，默认自动）",
    )
    serve.add_argument(
        "--config", default=None,
        help=f"从 JSON 配置文件读连接参数，默认读当前目录的 {REMOTE_CONFIG_NAME}",
    )
    serve.add_argument("--ssh-host", default=None)
    serve.add_argument("--ssh-user", default=None)
    serve.add_argument("--ssh-port", type=int, default=22)
    serve.add_argument("--ssh-key", default=None, help="私钥文件路径")
    serve.add_argument(
        "--ssh-password-env", default=None,
        help="从哪个环境变量读密码（别把密码写在命令行里）",
    )
    serve.set_defaults(func=cmd_serve)

    def add_client_args(parser, json_default=False):
        parser.add_argument("--host", default="127.0.0.1")
        parser.add_argument(
            "--port", type=int, default=None,
            help="会话端口；不写就用最近一次 serve 的端口，再没有才是 8765",
        )
        parser.add_argument("--token", default=None)
        parser.add_argument("--json", action="store_true", default=json_default,
                            help="输出 JSON，方便程序调用")

    run = subparsers.add_parser("run", help="在会话里执行一条命令")
    run.add_argument(
        "command", nargs="+",
        help="要执行的命令，含空格时建议加引号；写成 - 表示从标准输入读命令",
    )
    run.add_argument(
        "--timeout", type=float, default=30.0,
        help="等多久算超时；0 表示不超时（apt 装包这类长任务用）",
    )
    run.add_argument("--quiet", action="store_true", help="不要打印状态那一行")
    add_client_args(run)
    run.set_defaults(func=cmd_run)

    status = subparsers.add_parser("status", help="查询会话是否可用")
    add_client_args(status)
    status.set_defaults(func=cmd_status)

    doctor = subparsers.add_parser(
        "doctor", help="自检：连通性 + 会话状态 + 标记往返（诊断“卡住”用）"
    )
    add_client_args(doctor)
    doctor.set_defaults(func=cmd_doctor)

    history = subparsers.add_parser("history", help="查看最近 k 条命令的输入和输出")
    history.add_argument("-k", type=int, default=1, help="取最近多少条，默认 1")
    history.add_argument("--since", type=int, default=None, help="只要序号大于它的记录")
    add_client_args(history)
    history.set_defaults(func=cmd_history)

    interrupt = subparsers.add_parser("interrupt", help="试图中断正在跑的命令")
    interrupt.add_argument("--grace", type=float, default=2.0, help="等它停下来的秒数")
    add_client_args(interrupt)
    interrupt.set_defaults(func=cmd_interrupt)

    start = subparsers.add_parser(
        "start", help="只发命令、不发结束标记（交互式程序专用，配合 send/read/finish）"
    )
    start.add_argument("command", nargs="+", help="要启动的命令；写 - 表示从标准输入读")
    add_client_args(start)
    start.set_defaults(func=cmd_start)

    finish = subparsers.add_parser("finish", help="给 start 起的命令补发结束标记并等结果")
    finish.add_argument("--timeout", type=float, default=30.0)
    add_client_args(finish)
    finish.set_defaults(func=cmd_finish)

    put = subparsers.add_parser(
        "put", help="把本地文件传到会话所在的位置（不经过 shell，字节原样）"
    )
    put.add_argument("source", help="本地文件路径")
    put.add_argument("target", help="会话那边的路径（SSH 后端就是远端路径）")
    add_client_args(put)
    put.set_defaults(func=cmd_put)

    get = subparsers.add_parser("get", help="把会话那边的文件取回本地（不经过 shell）")
    get.add_argument("target", help="会话那边的文件路径")
    get.add_argument("destination", help="保存到本地的路径")
    add_client_args(get)
    get.set_defaults(func=cmd_get)

    send = subparsers.add_parser(
        "send", help="给正在跑的命令送一行输入（mysql / vim / 密码提示）"
    )
    send.add_argument(
        "text", nargs="*",
        help="要输入的内容；不写就是送一个空行（相当于按回车）；写成 - 从标准输入读",
    )
    add_client_args(send)
    send.set_defaults(func=cmd_send)

    read = subparsers.add_parser("read", help="把当前输出读走，不等命令结束")
    read.add_argument("--wait", type=float, default=0.0, help="最多等多少秒")
    add_client_args(read)
    read.set_defaults(func=cmd_read)

    close = subparsers.add_parser("close", help="关闭会话（守护进程随之退出）")
    close.add_argument("--force", action="store_true")
    add_client_args(close)
    close.set_defaults(func=cmd_close)

    repl = subparsers.add_parser("repl", help="连着会话直接敲命令")
    repl.add_argument("--timeout", type=float, default=30.0)
    add_client_args(repl)
    repl.set_defaults(func=cmd_repl)

    return parser


def configure_output() -> None:
    """配好输出流：编码可能表示不了某些字符，宁可替换掉也不要抛 UnicodeEncodeError。

    **不强制改编码**，跟随 Python 的默认（Windows 上重定向时是系统 ANSI 代码页 cp936）。
    这是故意的：PowerShell 解码原生程序输出用的也是这套编码，`| Select-String`、
    `ConvertFrom-Json` 才能直接读。强行改成 UTF-8 反而会把中文变成 `涓枃娴嬭瘯`。

    需要 UTF-8 的场合（比如把输出写进文件再交给期望 UTF-8 的工具），用 Python 的标准开关：
    ``$env:PYTHONIOENCODING='utf-8'``。
    """
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    configure_output()

    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except DaemonError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130

"""把会话放进一个独立进程，用本地 TCP + 一行 JSON 提供调用。

为什么要独立进程：命令行的状态（当前目录、环境变量、ssh 登录）活在进程内存里。
如果每次调用都新起一个进程，状态就没了 —— 这也正是本机工具调用的现状。
客户端进程可以随便退出，会话还在守护进程里。

协议很简单，一行请求一行响应：

    -> {"op": "run", "command": "cd /tmp", "timeout": 30}
    <- {"ok": true, "id": null, "result": {"seq": 1, "output": "", "exit_code": 0, ...}}
"""

from __future__ import annotations

import json
import socketserver
import threading


class SessionServer(socketserver.ThreadingTCPServer):
    """一个守护进程只管一个会话，所以不需要会话表。"""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, session, token: str | None = None):
        self.session = session
        self.token = token
        self.shutdown_requested = threading.Event()
        super().__init__(address, _RequestHandler)

    # -------------------------------------------------------------- 请求分发

    def dispatch(self, request: dict) -> dict:
        if self.token and request.get("token") != self.token:
            raise PermissionError("token 不正确")

        op = request.get("op")
        session = self.session

        if op == "ping":
            return {"pong": True, "backend": session.kind}

        if op == "run":
            command = request.get("command", "")
            timeout = request.get("timeout")
            timeout = 30.0 if timeout is None else float(timeout)
            return session.run(command, timeout=timeout).to_dict()

        if op == "status":
            return session.status()

        if op == "interrupt":
            return session.interrupt(grace=float(request.get("grace") or 0.0))

        if op == "start":
            return session.start_command(str(request.get("command", "")))

        if op == "finish":
            timeout = request.get("timeout")
            timeout = 30.0 if timeout is None else float(timeout)
            return session.finish(timeout=timeout).to_dict()

        if op == "put":
            return session.put(str(request.get("source", "")), str(request.get("target", "")))

        if op == "get":
            return session.get(str(request.get("target", "")), str(request.get("destination", "")))

        if op == "send":
            return session.send(str(request.get("text", "")))

        if op == "read":
            return session.read(wait=float(request.get("wait") or 0.0))

        if op == "history":
            if request.get("since") is not None:
                records = session.history_since(int(request["since"]))
            else:
                # k 传 0 要真的返回空，不能用 `or 1` 把 0 吃掉（负数才是"没传"）
                k = request.get("k")
                k = 1 if k is None else int(k)
                records = session.history_last(k)
            return {"count": len(records), "records": [r.to_dict() for r in records]}

        if op == "close":
            session.close(force=bool(request.get("force")))
            self.shutdown_requested.set()
            return {"closed": True}

        raise ValueError(f"未知操作：{op!r}")


class _RequestHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        for line in self.rfile:
            line = line.strip()
            if not line:
                continue
            request: dict = {}
            try:
                request = json.loads(line.decode("utf-8"))
                if not isinstance(request, dict):
                    raise ValueError("请求必须是一个 JSON 对象")
                result = self.server.dispatch(request)
                response = {"ok": True, "id": request.get("id"), "result": result}
            except Exception as exc:
                response = {
                    "ok": False,
                    "id": request.get("id") if isinstance(request, dict) else None,
                    "error": {"type": type(exc).__name__, "message": str(exc)},
                }
            self.wfile.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
            self.wfile.flush()

        if self.server.shutdown_requested.is_set():
            # 不能在处理线程里直接 shutdown（它会等 serve_forever 退出）
            threading.Thread(target=self.server.shutdown, daemon=True).start()


def serve_forever(session, host: str, port: int, token: str | None = None) -> SessionServer:
    server = SessionServer((host, port), session, token=token)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return server

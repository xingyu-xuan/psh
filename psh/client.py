"""守护进程的客户端：一次调用开一个连接，发一行 JSON、读一行 JSON。

客户端进程本身不保存任何状态，所以可以随便起随便退；
真正的命令行状态在守护进程那边。
"""

from __future__ import annotations

import json
import socket


class DaemonError(RuntimeError):
    """守护进程返回的错误，或连接层面的错误。"""

    def __init__(self, type_name: str, message: str):
        super().__init__(f"{type_name}: {message}")
        self.type_name = type_name
        self.message = message


class DaemonClient:
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 8765,
        token: str | None = None,
        timeout: float = 120.0,
        connect_timeout: float = 5.0,
    ):
        self.host = host
        self.port = port
        self.token = token
        self.timeout = timeout
        self.connect_timeout = connect_timeout

    def call(self, op: str, socket_timeout: float | None = None, **payload) -> dict:
        request = {"op": op, "token": self.token, **payload}
        data = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")

        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout)
        except OSError as exc:
            raise DaemonError(
                "ConnectionError",
                f"连不上 127.0.0.1:{self.port} 上的守护进程，需要先运行 psh serve（{exc}）",
            ) from exc

        with sock:
            sock.settimeout(socket_timeout or self.timeout)
            sock.sendall(data)
            buffer = b""
            while b"\n" not in buffer:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout as exc:
                    raise DaemonError("Timeout", "等待守护进程响应超时") from exc
                if not chunk:
                    raise DaemonError("ConnectionError", "守护进程提前关闭了连接")
                buffer += chunk

        response = json.loads(buffer.split(b"\n", 1)[0].decode("utf-8"))
        if not response.get("ok"):
            error = response.get("error") or {}
            raise DaemonError(error.get("type", "Error"), error.get("message", ""))
        return response["result"]

    # 常用操作的便捷封装
    def run(self, command: str, timeout: float = 30.0) -> dict:
        wait = (timeout + 30) if timeout and timeout > 0 else 86400
        return self.call("run", socket_timeout=wait, command=command, timeout=timeout)

    def status(self) -> dict:
        return self.call("status")

    def history(self, k: int = 1) -> dict:
        return self.call("history", k=k)

    def history_since(self, since: int) -> dict:
        return self.call("history", since=since)

    def interrupt(self, grace: float = 0.0) -> dict:
        return self.call("interrupt", socket_timeout=grace + 30, grace=grace)

    def start(self, command: str) -> dict:
        return self.call("start", command=command)

    def finish(self, timeout: float = 30.0) -> dict:
        wait = (timeout + 30) if timeout and timeout > 0 else 86400
        return self.call("finish", socket_timeout=wait, timeout=timeout)

    def put(self, source: str, target: str) -> dict:
        return self.call("put", source=source, target=target)

    def get(self, target: str, destination: str) -> dict:
        return self.call("get", target=target, destination=destination)

    def send(self, text: str) -> dict:
        return self.call("send", text=text)

    def read(self, wait: float = 0.0) -> dict:
        return self.call("read", socket_timeout=wait + 30, wait=wait)

    def close(self, force: bool = False) -> dict:
        return self.call("close", force=force)

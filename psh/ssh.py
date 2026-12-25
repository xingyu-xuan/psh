"""SSH 后端：在远端开一个交互式 shell，命令发进去、状态留在远端。

要点：paramiko 的 ``exec_command`` 每条命令都是一个新的 shell，cd/export 留不下来；
要保持状态必须用 ``invoke_shell()`` 拿一个持久的交互式通道，再靠结束标记切分输出。
远端 shell 会回显输入、会打提示符，所以启动时先 stty -echo 并把 PS1 清空。
"""

from __future__ import annotations

import socket
import time

from .base import BaseSession


class SSHSession(BaseSession):
    kind = "ssh"

    def __init__(
        self,
        host: str,
        username: str | None = None,
        port: int = 22,
        password: str | None = None,
        key_filename: str | None = None,
        connect_timeout: float = 15.0,
        look_for_keys: bool = True,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self.host = host
        self.username = username
        self.port = port
        self.password = password
        self.key_filename = key_filename
        self.connect_timeout = connect_timeout
        self.look_for_keys = look_for_keys
        self._client = None
        self._chan = None
        self._payload_encoding = "utf-8"
        self.noop_command = ":"
        self.interrupt_signal_name = "Ctrl-C"

    # ------------------------------------------------------------------ 连接

    def _spawn(self) -> None:
        try:
            import paramiko
        except ImportError as exc:  # pragma: no cover - 取决于环境
            raise RuntimeError(
                "SSH 后端需要 paramiko，先执行：pip install paramiko"
            ) from exc

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        options = {
            "hostname": self.host,
            "port": self.port,
            "username": self.username,
            "timeout": self.connect_timeout,
            "banner_timeout": self.connect_timeout,
            "auth_timeout": self.connect_timeout,
            "allow_agent": True,
            "look_for_keys": self.look_for_keys,
        }
        if self.password:
            options["password"] = self.password
        if self.key_filename:
            options["key_filename"] = self.key_filename

        client.connect(**options)

        # 心跳：网络静默断掉时（休眠、注销、拔网线）TCP 连接可能"半开"——
        # 本地看起来还连着，其实早就不通了。开 keepalive 后 paramiko 会定期探活，
        # 探不通就关掉 transport，于是 is_active() 变 False，status 才能说实话。
        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(30)

        channel = client.invoke_shell(term="xterm", width=200, height=60)
        channel.settimeout(0.2)
        self._client = client
        self._chan = channel

    def _bootstrap_command(self) -> str | None:
        # 关回显、清提示符，否则每条命令的输出前后都会夹着杂物；
        # 顺手清掉一小时前的临时脚本（shell 死在命令中途时会漏下一个，见常见问题 7.15）；
        # 最后用 stty -g 拍一张终端状态快照，后面每条命令结束都靠它整份还原
        return ("stty -echo 2>/dev/null; export PS1=; export PS2=; unset PROMPT_COMMAND; "
                "find /tmp -maxdepth 1 -name '.psh_*.sh' -mmin +60 -delete 2>/dev/null; "
                "stty -g 2>/dev/null")

    # ------------------------------------------------------------------ 读写

    def _send_bytes(self, data: bytes) -> None:
        if self._chan is None:
            raise RuntimeError("SSH 通道不存在")
        self._chan.sendall(data)

    def _reader_loop(self) -> None:
        while True:
            if self._chan is None:
                break
            try:
                chunk = self._chan.recv(4096)
            except socket.timeout:
                continue
            except Exception:
                break
            if not chunk:
                break
            self._feed(chunk)
        self._feed_eof()

    def _run_payload(self, command: str, token: str) -> bytes:
        return self._posix_run_payload(command, token)

    def _trailer_lines(self) -> list[str]:
        # 收尾整份还原终端状态
        return [self._tty_restore_command()]

    def _sentinel_line(self, token: str) -> str:
        # 用 id -un 而不是 $USER：sudo -s 之后 $USER 可能还是登录时的旧值
        return f"printf '__PSHEND_%s_%d_%s@%s__END__\\n' '{token}' $? \"$(id -un)\" \"$PWD\""

    # ------------------------------------------------------------------ 状态与收尾

    def _alive(self) -> bool:
        if self._chan is None or self._chan.closed:
            return False
        transport = self._chan.get_transport()
        return bool(transport and transport.is_active())

    def _signal_interrupt(self) -> bool:
        if self._chan is None:
            return False
        # 交互式通道上的 \x03 由远端终端驱动转成 SIGINT，效果和人在终端按 Ctrl-C 一样
        self._chan.sendall(b"\x03")
        return True

    def _terminate(self, force: bool = False) -> None:
        for closer in (self._chan, self._client):
            try:
                if closer is not None:
                    closer.close()
            except Exception:
                pass
        self._chan = None
        self._client = None

    # ------------------------------------------------------------------ 文件传输

    def put(self, source: str, target: str) -> dict:
        """通过 SFTP 上传，字节原样过去，不经过 shell。"""
        if self._client is None:
            raise RuntimeError("SSH 连接不存在")
        sftp = self._client.open_sftp()
        try:
            sftp.put(source, target)
            size = sftp.stat(target).st_size
        finally:
            sftp.close()
        return {"source": source, "target": target, "bytes": int(size)}

    def get(self, target: str, destination: str) -> dict:
        """通过 SFTP 下载。"""
        if self._client is None:
            raise RuntimeError("SSH 连接不存在")
        sftp = self._client.open_sftp()
        try:
            size = sftp.stat(target).st_size
            sftp.get(target, destination)
        finally:
            sftp.close()
        return {"target": target, "destination": destination, "bytes": int(size)}

    def describe(self) -> dict:
        transport = self._chan.get_transport() if self._chan else None
        return {
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "connected": bool(transport and transport.is_active()),
        }

    # 连接花了多长时间，报告里用得上
    def connect_and_report(self) -> dict:
        started = time.time()
        self.start()
        return {"connected": True, "elapsed": round(time.time() - started, 3)}

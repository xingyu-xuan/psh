"""psh —— 保持终端状态的命令行会话守护进程。

对外主要三件事：

* ``run(command)``   在**保持状态**的会话里执行命令，返回输出和退出码
* ``status()``      报告会话还能不能用（活着 / 空闲 / 正忙）
* ``history_last(k)`` 取最近 k 条命令的输入与输出

状态（当前目录、环境变量、ssh 登录）活在会话对象里，客户端进程退出不影响它。
"""

from .base import BaseSession, SessionBusy, SessionDead, SessionError
from .records import CommandRecord, HistoryRing

__all__ = [
    "BaseSession",
    "CommandRecord",
    "HistoryRing",
    "SessionBusy",
    "SessionDead",
    "SessionError",
]

__version__ = "0.1.0"

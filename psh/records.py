"""命令记录与历史环形缓冲。"""

from __future__ import annotations

import time
from collections import deque
from dataclasses import asdict, dataclass


@dataclass
class CommandRecord:
    """一条命令的完整记录。

    保存的全部是"事后能核对"的东西：输入了什么、输出了什么、退出码多少、
    花了多久、最后是正常结束还是超时/被中断/连接断了。
    """

    seq: int                      # 会话内自增序号，从 1 开始
    command: str                  # 用户输入的命令
    output: str                   # 合并后的标准输出 + 标准错误
    exit_code: int | None         # 拿不到退出码时（超时、断线）为 None
    status: str                   # ok / timeout / interrupted / dead
    started_at: float             # time.time() 起点
    duration: float = 0.0         # 秒
    truncated: bool = False       # 输出是否因过长被截断
    cwd: str | None = None        # 命令执行完之后所在目录（顺带从结束标记里带回来的）
    user: str | None = None       # 命令执行完之后的有效用户（sudo -s 之后会变）

    def to_dict(self) -> dict:
        data = asdict(self)
        data["started_at_text"] = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(self.started_at)
        )
        return data

    def summary(self) -> str:
        code = "-" if self.exit_code is None else str(self.exit_code)
        return f"[{self.seq}] ({self.status}, exit={code}, {self.duration:.2f}s) {self.command}"


class HistoryRing:
    """只保留最近 N 条记录的环形缓冲。

    用 ``deque(maxlen=...)`` 是为了让内存占用有上界：会话可以一直开着，
    历史却不会无限增长。
    """

    def __init__(self, limit: int = 50):
        self.limit = max(1, limit)
        self._items: deque[CommandRecord] = deque(maxlen=self.limit)

    def add(self, record: CommandRecord) -> None:
        self._items.append(record)

    def last(self, k: int = 1) -> list[CommandRecord]:
        """最近 k 条，按时间顺序（最后一条在末尾）。"""
        if k <= 0:
            return []
        return list(self._items)[-k:]

    def since(self, seq: int) -> list[CommandRecord]:
        """序号大于 seq 的记录，用于增量拉取。"""
        return [record for record in self._items if record.seq > seq]

    def get(self, seq: int) -> CommandRecord | None:
        for record in self._items:
            if record.seq == seq:
                return record
        return None

    def __len__(self) -> int:
        return len(self._items)

"""让异步测试等待指定的告警事件，保留原始日志以供断言。"""

import asyncio
import logging


class WarningEvent(logging.Filter):
    def __init__(self, message: str) -> None:
        super().__init__()
        self.message = message
        self.received = asyncio.Event()

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.WARNING and record.getMessage() == self.message:
            self.received.set()
        return True

"""提供有界双向测试连接并检测并发写入。"""

import asyncio
import json

from app.stdio.protocol import RequestId


def request_line(uid: RequestId, method: str = "wait", **params: object) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "id": uid, "method": method, "params": params}) + "\n").encode()


def cancel_line(uid: object) -> bytes:
    return (json.dumps({"jsonrpc": "2.0", "method": "request.cancel", "params": {"id": uid}}) + "\n").encode()


class Duplex:
    def __init__(self) -> None:
        self.input = asyncio.Queue[bytes](maxsize=32)
        self.output = asyncio.Queue[bytes](maxsize=32)
        self.writing = False
        self.waiting = asyncio.Event()

    async def read_line(self) -> bytes:
        if self.input.empty():
            self.waiting.set()
        return await self.input.get()

    async def write_line(self, payload: bytes) -> None:
        assert not self.writing
        self.writing = True
        try:
            await asyncio.sleep(0)
            await self.output.put(payload)
        finally:
            self.writing = False

    async def receive(self) -> dict[str, object]:
        return json.loads(await self.output.get())

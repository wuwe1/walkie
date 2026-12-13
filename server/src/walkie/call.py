"""一通电话跨越断线重连。

两层生命周期分开：Connection 是一条 WebSocket 加上它的 pipeline，断了就扔；Call 是"在通话中"这件事，
Connection 断了它还在，等宽限期（grace_s）。宽限期内新的 Connection 接上来，就是同一通电话，agent 那边
什么也收不到；过了宽限期才算挂断。手机上点了挂断（页面会先说一声）就不等。
"""

import asyncio
import time
from collections.abc import Callable
from typing import Protocol

from loguru import logger


class Connection(Protocol):
    async def speak(self, sentences: list[str]) -> None: ...

    async def close(self) -> None: ...


class Call:
    def __init__(self, conn: Connection, *, grace_s: float, on_end: Callable[[], None]):
        self.conn: Connection | None = conn
        self.muted = False  # 手机上按了静音：那边不再发声音过来
        self._grace_s = grace_s
        self._on_end = on_end
        self._ended = False
        self._lost_at = 0.0
        self._grace: asyncio.Task | None = None
        self._held: list[str] = []  # 断着的时候 agent 要说的话，接回来再念

    @property
    def reconnecting(self) -> bool:
        return self.conn is None and not self._ended

    async def attach(self, conn: Connection) -> None:
        """新的 Connection 接上这通电话：重连，或者顶掉一条还没发现已经死了的旧连接（比如手机刷新了页面）。"""
        old, self.conn = self.conn, conn
        if old is not None:
            logger.info("新连接顶掉了旧连接，还是同一通电话")
            await old.close()
        else:
            self._grace.cancel()
            self._grace = None
            logger.info(f"重连上了，断了 {time.monotonic() - self._lost_at:.1f}s，还是同一通电话")
        if self._held:
            held, self._held = self._held, []
            await conn.speak(held)

    def detach(self, conn: Connection) -> None:
        """Connection 断了。不是当前这条（已经被顶掉了）就不管。"""
        if conn is not self.conn or self._ended:
            return
        self.conn = None
        if self._grace_s <= 0:
            self.end()
            return
        self._lost_at = time.monotonic()
        self._grace = asyncio.create_task(self._expire())
        logger.info(f"断线了，等 {self._grace_s:g}s 重连")

    async def _expire(self) -> None:
        await asyncio.sleep(self._grace_s)
        self._grace = None
        logger.info(f"{self._grace_s:g}s 没重连上，算挂断")
        self.end()

    def end(self) -> None:
        """挂断：手机上点了挂断，或者宽限期过了。只结束一次。"""
        if self._ended:
            return
        self._ended = True
        if self._grace is not None:
            self._grace.cancel()
            self._grace = None
        self.conn = None
        self._held.clear()
        self._on_end()

    async def say(self, sentences: list[str]) -> bool:
        """念给手机那边听；正断着就先攒着，接回来再念。返回是不是攒着了。"""
        if self.conn is None:
            self._held.extend(sentences)
            return True
        await self.conn.speak(sentences)
        return False

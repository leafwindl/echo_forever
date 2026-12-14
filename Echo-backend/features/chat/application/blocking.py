from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

T = TypeVar("T")

BlockingRunner = Callable[[Callable[[], T]], Awaitable[T]]


async def run_in_thread(func: Callable[[], T]) -> T:
    """把同步仓储调用交给线程执行，避免阻塞事件循环。"""
    return await asyncio.to_thread(func)

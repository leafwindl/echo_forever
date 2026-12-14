from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any


class ThreadPoolBlockingRunner:
    """聊天队列专用线程池：把同步仓储与回收调用移出事件循环并限制并发上限。"""

    def __init__(self, *, max_workers: int, thread_name_prefix: str = "echo-chat-blocking"):
        self.max_workers = max(1, max_workers)
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_workers,
            thread_name_prefix=thread_name_prefix,
        )

    async def __call__(self, func: Callable[[], Any]) -> Any:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, func)

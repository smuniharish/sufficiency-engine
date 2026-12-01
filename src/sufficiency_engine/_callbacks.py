"""Safely invoke application-owned synchronous or asynchronous callbacks."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from .exceptions import CallbackError

_SYNC_LIMIT = 32
_sync_slots = threading.BoundedSemaphore(_SYNC_LIMIT)
_sync_executor = ThreadPoolExecutor(
    max_workers=_SYNC_LIMIT, thread_name_prefix="sufficiency-callback"
)


def is_async_callback(callback: Callable[..., object]) -> bool:
    """Identify callbacks that do not start a worker thread."""
    return inspect.iscoroutinefunction(callback) or inspect.iscoroutinefunction(
        type(callback).__call__
    )


async def invoke(callback: Callable[..., object], argument: object, timeout: float) -> object:
    """Run synchronous callbacks with bounded outstanding worker operations."""
    async with asyncio.timeout(timeout):
        if is_async_callback(callback):
            result = callback(argument)
        else:
            slots = _sync_slots
            if not slots.acquire(blocking=False):
                raise CallbackError("synchronous callback capacity is exhausted")
            try:
                context = contextvars.copy_context()
                future = _sync_executor.submit(context.run, callback, argument)
            except BaseException:
                slots.release()
                raise
            future.add_done_callback(lambda _future: slots.release())
            result = await asyncio.wrap_future(future)
        if inspect.isawaitable(result):
            return await result
        return result

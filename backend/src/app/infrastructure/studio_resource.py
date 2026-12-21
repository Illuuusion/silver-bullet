"""Private cross-process resource lock; never holds a database connection."""

import asyncio
import fcntl
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from functools import wraps

from app.config import get_settings

_held: ContextVar[bool] = ContextVar("studio_resource_held", default=False)


@asynccontextmanager
async def studio_resource() -> AsyncGenerator[None]:
    if _held.get():
        yield
        return
    settings = get_settings()
    directory = settings.creator_studio_resource_dir
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid():
        raise ValueError("Unsafe Studio resource directory")
    os.chmod(directory, 0o700)
    descriptor = os.open(directory / "resource.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        async with asyncio.timeout(600):
            while True:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.25)
        token = _held.set(True)
        try:
            yield
        finally:
            _held.reset(token)
    finally:
        os.close(descriptor)


def local_media_resource[**P, T](function: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
    @wraps(function)
    async def bounded(*args: P.args, **kwargs: P.kwargs) -> T:
        if get_settings().creator_processing_enabled or get_settings().creator_studio_enabled:
            async with studio_resource():
                return await function(*args, **kwargs)
        return await function(*args, **kwargs)

    return bounded

"""Serialization for device commands."""

import asyncio
import functools
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Concatenate


class CommandLock:  # pylint: disable=too-few-public-methods
    """Reentrant command lock shared by the device facade and its slot methods."""

    def __init__(self) -> None:
        self._command_lock = asyncio.Lock()
        self._lock_owner: asyncio.Task[object] | None = None

    @asynccontextmanager
    async def _transaction(self) -> AsyncIterator[None]:
        """Hold the command lock for the duration of a command round-trip.

        Reentrant per task: if the current task already owns the lock (e.g. a
        re-authentication triggered from within an upload), the nested call runs
        without re-acquiring instead of deadlocking.
        """
        current = asyncio.current_task()
        if self._lock_owner is current:
            yield
            return
        async with self._command_lock:
            self._lock_owner = current
            try:
                yield
            finally:
                self._lock_owner = None


def serialized[DeviceT: CommandLock, T, **P](
    func: Callable[Concatenate[DeviceT, P], Awaitable[T]],
) -> Callable[Concatenate[DeviceT, P], Awaitable[T]]:
    """Serialize a device command against all other commands on the same device.

    Holds the per-device command lock across the whole call so that no two
    command round-trips interleave — this prevents AES-CCM nonce reuse and
    notification-queue response mixups under concurrency. The lock is reentrant
    within a single task, so a command that internally triggers another
    ``@_serialized`` call (e.g. an upload re-authenticating mid-stream) does not
    deadlock.
    """

    @functools.wraps(func)
    async def wrapper(self: DeviceT, /, *args: P.args, **kwargs: P.kwargs) -> T:
        async with self._transaction():  # pylint: disable=protected-access
            return await func(self, *args, **kwargs)

    return wrapper

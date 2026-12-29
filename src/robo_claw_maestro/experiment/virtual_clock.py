"""Run asyncio code on a virtual clock (Phase C emulation).

The emulated fleet has no real I/O: every wait is a timer (``asyncio.sleep``, timeouts).
:func:`run_virtual` runs a coroutine on an event loop whose ``time()`` is virtual and
whose selector, instead of blocking, advances the virtual time to the next timer. A
mission that takes minutes of robot time therefore runs in milliseconds, with the same
ordering of events as in real time.

``call_soon_threadsafe`` still works (the selector is polled without blocking); a real
blocking wait without timers is reported as a deadlock instead of hanging.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

T = TypeVar("T")

EPOCH = datetime(2026, 1, 1, tzinfo=UTC)


class VirtualClock:
    def __init__(self, start: float = 0.0, epoch: datetime = EPOCH) -> None:
        self.now = float(start)
        self.epoch = epoch

    def time(self) -> float:
        return self.now

    def wall(self) -> datetime:
        return self.epoch + timedelta(seconds=self.now)


class VirtualTimeDeadlock(RuntimeError):
    """Nothing is scheduled and nothing is ready: the program would block forever."""


class _VirtualSelector:
    def __init__(self, inner: Any, clock: VirtualClock) -> None:
        self._inner = inner
        self._clock = clock

    def select(self, timeout: float | None = None):
        events = self._inner.select(0)
        if events:
            return events
        if timeout is None:
            raise VirtualTimeDeadlock("no timer is scheduled and no callback is ready")
        if timeout > 0:
            self._clock.now += timeout
        return events

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def run_virtual(
    main: Callable[[VirtualClock], Awaitable[T]], *, clock: VirtualClock | None = None
) -> T:
    """Run ``main(clock)`` to completion on a fresh virtual-time event loop."""
    clock = clock or VirtualClock()
    loop = asyncio.SelectorEventLoop()
    loop.time = clock.time  # type: ignore[method-assign]
    loop._selector = _VirtualSelector(loop._selector, clock)  # type: ignore[attr-defined]
    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(main(clock))
    finally:
        try:
            pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        finally:
            asyncio.set_event_loop(None)
            loop.close()

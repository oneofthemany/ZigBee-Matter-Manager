"""
Runtime fixes for bugs in the pinned zigpy that upstream has fixed but not
yet released. Each fix checks the installed source and only applies while the
bug is still there, so an upgrade that carries the fix switches it off.

RequestLimiter over-release (zigpy 1.1.1): on every rejoin zigpy's handle_join
calls cancel_waiting(), which fails the device's queued requests. If such a
request's task is also cancelled before it wakes, _acquire gives back a slot it
never took, and a later release trips `assert _active_requests_by_tier > 0`
(seen on the kitchen bulbs, 2026-12-09). zigpy dev adds
`fut.exception() is None` to that check; _acquire below is the dev version.
"""

from __future__ import annotations

import asyncio
import heapq
import inspect
import logging

logger = logging.getLogger(__name__)

_FIX_MARKER = "fut.exception() is None"
# The parts of 1.1.1's _acquire the replacement relies on.
_EXPECTED = ("_active_requests_by_tier", "_waiters", "_wake_waiters", "_comparison_counter")


async def _acquire(self, priority: int = 0) -> bool:
    """zigpy dev's RequestLimiter._acquire."""
    effective_tier = self._get_effective_priority_tier(priority)

    highest_waiter_priority = (
        -self._waiters[0][0] if self._waiters else -float("inf")
    )

    if not self.locked(priority) and priority > highest_waiter_priority:
        self._active_requests_by_tier[effective_tier] += 1
        return True

    self._comparison_counter += 1
    fut = asyncio.get_running_loop().create_future()
    waiter_obj = (-priority, self._comparison_counter, fut)
    heapq.heappush(self._waiters, waiter_obj)

    try:
        try:
            await fut
            return True
        finally:
            if waiter_obj in self._waiters:
                self._waiters.remove(waiter_obj)
                heapq.heapify(self._waiters)
    except asyncio.CancelledError:
        # Only undo the bookkeeping if the slot was actually granted; a future
        # failed by cancel_waiting never took one.
        if fut.done() and not fut.cancelled() and fut.exception() is None:
            self._active_requests_by_tier[effective_tier] -= 1

        raise
    finally:
        self._wake_waiters()


def limiter_needs_fix(limiter_cls) -> bool:
    """True while the installed _acquire is the unfixed one this patch replaces."""
    try:
        src = inspect.getsource(limiter_cls._acquire)
    except (OSError, TypeError, AttributeError):
        return False
    return _FIX_MARKER not in src and all(name in src for name in _EXPECTED)


def patch_request_limiter(limiter_cls=None) -> bool:
    """Apply the fix to RequestLimiter if it needs it; returns whether it did."""
    if limiter_cls is None:
        try:
            from zigpy.datastructures import RequestLimiter as limiter_cls
        except ImportError:
            return False
    if not limiter_needs_fix(limiter_cls):
        return False
    limiter_cls._acquire = _acquire
    logger.info(
        "zigpy fix applied: RequestLimiter no longer over-releases when a device "
        "rejoins with requests queued (upstream fix not yet released)"
    )
    return True


def apply() -> None:
    """Apply every fix that the installed zigpy still needs."""
    try:
        patch_request_limiter()
    except Exception as e:  # a fix must never stop the stack starting
        logger.warning(f"zigpy RequestLimiter fix not applied: {e}")

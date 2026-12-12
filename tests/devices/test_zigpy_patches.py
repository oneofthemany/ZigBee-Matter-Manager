"""
modules/zigpy_patches.py: zigpy 1.1.1's RequestLimiter gives back a slot it
never took when a device rejoins with a request queued and that request is then
cancelled; the next real release asserts. The fix applies only while needed.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging

from harness import Checker

from modules import zigpy_patches


async def _rejoin_with_queued_request(limiter_cls, delivery_error):
    """One request holds the only slot, one waits; the device rejoins
    (cancel_waiting) and the waiting task is cancelled before it wakes."""
    lim = limiter_cls(max_concurrency=1, capacities={0: 1.0})
    holding, release = asyncio.Event(), asyncio.Event()

    async def holder():
        async with lim(0):
            holding.set()
            await release.wait()

    async def queued():
        async with lim(0):
            pass

    h = asyncio.create_task(holder())
    await holding.wait()
    q = asyncio.create_task(queued())
    await asyncio.sleep(0)
    waiting = lim.waiting_requests

    lim.cancel_waiting(delivery_error("Device has re-joined the network"))
    q.cancel()
    await asyncio.gather(q, return_exceptions=True)
    active_after_rejoin = lim.active_requests

    release.set()
    (holder_result,) = await asyncio.gather(h, return_exceptions=True)
    return waiting, active_after_rejoin, holder_result, lim.active_requests


class _Fixed:
    async def _acquire(self, priority=0):
        fut = None
        if fut.done() and not fut.cancelled() and fut.exception() is None:
            self._active_requests_by_tier[0] -= 1


class _Unknown:
    async def _acquire(self, priority=0):
        return True


class _Records(logging.Handler):
    def __init__(self):
        super().__init__()
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _no_op_cases(c: Checker) -> None:
    c.section("the fix stays off where it isn't needed")
    before = _Fixed._acquire
    c.check("a limiter that already has the upstream fix is left alone",
            zigpy_patches.patch_request_limiter(_Fixed) is False and _Fixed._acquire is before)
    before = _Unknown._acquire
    c.check("an _acquire it doesn't recognise is left alone",
            zigpy_patches.patch_request_limiter(_Unknown) is False and _Unknown._acquire is before)


def run() -> Checker:
    c = Checker("zigpy_patches")
    _no_op_cases(c)

    c.section("against zigpy itself")
    try:
        from zigpy.datastructures import RequestLimiter
        from zigpy.exceptions import DeliveryError
    except ImportError:
        print("    skipped (zigpy not installed)")
        return c

    original = RequestLimiter._acquire
    needed = zigpy_patches.limiter_needs_fix(RequestLimiter)
    print(f"    zigpy {importlib.metadata.version('zigpy')}: fix needed = {needed}")
    try:
        if needed:
            waiting, active, holder, final = asyncio.run(
                _rejoin_with_queued_request(RequestLimiter, DeliveryError))
            c.check("unfixed: the request was queued behind the one holding the slot", waiting == 1, waiting)
            c.check("unfixed: the rejoin gives back a slot it never took (0 active while one runs)",
                    active == 0, active)
            c.check("unfixed: the next real release asserts, as on the kitchen bulb",
                    isinstance(holder, AssertionError), holder)

        log = _Records()
        zigpy_patches.logger.addHandler(log)
        zigpy_patches.logger.setLevel(logging.INFO)
        try:
            zigpy_patches.apply()
            zigpy_patches.apply()
        finally:
            zigpy_patches.logger.removeHandler(log)
        infos = [r for r in log.records if r.levelno == logging.INFO]
        c.check("applied when needed, with one INFO line even when called twice",
                len(infos) == (1 if needed else 0), [r.getMessage() for r in log.records])
        c.check("once applied it no longer counts as needed",
                zigpy_patches.limiter_needs_fix(RequestLimiter) is False)

        waiting, active, holder, final = asyncio.run(
            _rejoin_with_queued_request(RequestLimiter, DeliveryError))
        c.check("fixed: the slot still held is still counted after the rejoin", active == 1, active)
        c.check("fixed: the holder releases cleanly", holder is None, holder)
        c.check("fixed: the limiter ends empty", final == 0, final)
    finally:
        RequestLimiter._acquire = original
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

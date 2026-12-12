"""
aiohomekit's first import is slow (5.7 s on the hub): the controller does it in
a worker thread so the event loop keeps running (form f-eedbf4eb).
"""

from __future__ import annotations

import asyncio
import importlib.abc
import importlib.machinery
import sys
import tempfile
import time
from pathlib import Path

from harness import Checker

from modules import homekit_controller as H

SLOW = "zmm_fake_slow_module"
MISSING = "zmm_no_such_module_f_eedbf4eb"
SLOW_SEC = 0.5


class _SlowLoader(importlib.abc.Loader):
    def create_module(self, spec):
        return None

    def exec_module(self, module):
        time.sleep(SLOW_SEC)  # stands in for aiohomekit's generated tables
        module.LOADED = True


class _SlowFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == SLOW:
            return importlib.machinery.ModuleSpec(name, _SlowLoader())
        return None


async def _ticks_while(coro) -> int:
    ticks = 0
    done = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(0.02)
            ticks += 1

    t = asyncio.create_task(ticker())
    try:
        await coro
    finally:
        done.set()
        await t
    return ticks


def run() -> Checker:
    c = Checker("homekit_import_off_loop")

    c.section("a slow import runs off the loop thread")
    finder = _SlowFinder()
    sys.meta_path.insert(0, finder)
    try:
        sys.modules.pop(SLOW, None)
        ticks = asyncio.run(_ticks_while(H._import_off_loop(SLOW)))
        c.check("the module is imported", getattr(sys.modules.get(SLOW), "LOADED", False))
        # On the loop thread the ticker could not run at all during the 0.5 s.
        c.check("the loop kept ticking during the import", ticks >= 10, ticks)
        ticks = asyncio.run(_ticks_while(H._import_off_loop(SLOW)))
        c.check("an already-imported module is not imported again", ticks <= 2, ticks)
    finally:
        sys.meta_path.remove(finder)
        sys.modules.pop(SLOW, None)

    c.section("a missing library still reads as not installed")
    try:
        asyncio.run(H._import_off_loop(MISSING))
        raised = None
    except ImportError as e:
        raised = e
    c.check("ImportError comes back from the worker thread", isinstance(raised, ImportError), raised)

    saved = H.OFF_LOOP_IMPORTS
    H.OFF_LOOP_IMPORTS = (MISSING,)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            ctl = H.HomeKitController({"enabled": True}, pairings_file=str(Path(tmp) / "hk.json"))
            try:
                asyncio.run(ctl._ensure_started())
                err = None
            except Exception as e:  # noqa: BLE001
                err = e
        c.check("_ensure_started raises HomeKitError", isinstance(err, H.HomeKitError), repr(err))
        c.check("saying the library isn't installed", "not installed" in str(err), str(err))
    finally:
        H.OFF_LOOP_IMPORTS = saved

    c.check("the controller imports aiohomekit off the loop",
            "aiohomekit" in H.OFF_LOOP_IMPORTS and "aiohomekit.zeroconf" in H.OFF_LOOP_IMPORTS,
            H.OFF_LOOP_IMPORTS)
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

"""
manager/uds.py: every manager httpx client shares one TLS context, and the
dashboard keeps a single /status poll loop that pauses in a hidden tab.
"""

from __future__ import annotations

import asyncio
import importlib
import os
import re
import ssl

from harness import REPO, Checker, FakeRuntime, container


def run() -> Checker:
    c = Checker("uds")
    import manager.uds as uds
    uds = importlib.reload(uds)

    c.section("one context, however many transports")
    calls = []
    real = ssl.create_default_context
    ssl.create_default_context = lambda *a, **k: calls.append(1) or real(*a, **k)
    try:
        ts = [uds.uds_transport("/nonexistent.sock") for _ in range(5)]
        ctxs = {id(t._pool._ssl_context) for t in ts}
        c.check("five transports build the CA context once", len(calls) == 1, len(calls))
        c.check("all five carry the same SSLContext", len(ctxs) == 1, ctxs)
        c.check("a later ssl_context() call hands out that same context",
                ts[0]._pool._ssl_context is uds.ssl_context())

        rt = FakeRuntime()
        os.environ["ZMM_CONTAINER_SOCK"] = rt.sock
        import manager.containers as containers
        containers = importlib.reload(containers)
        rt.containers = [container("zigbee-matter-manager", "b1")]
        before = len(calls)
        for _ in range(3):
            rows = asyncio.run(containers.list_containers())
        c.check("list_containers still talks to the runtime",
                rows.get("available") and any(r.get("name") == "zigbee-matter-manager"
                                               for r in rows["containers"]), rows)
        c.check("repeated runtime calls build no new context", len(calls) == before, len(calls) - before)
        rt.close()
    finally:
        ssl.create_default_context = real

    c.section("dashboard polling")
    html = (REPO / "manager" / "dashboard.html").read_text(encoding="utf-8")
    c.check("refresh is put on a timer in one place only",
            len(re.findall(r"setTimeout\(refresh", html)) == 1)
    c.check("that place clears the previous timer and skips a hidden tab",
            re.search(r"function schedule\(ms\)\{clearTimeout\(refTimer\);refTimer=document\.hidden\?null:setTimeout\(refresh,ms\);\}", html) is not None)
    c.check("showing the tab again refreshes",
            "addEventListener('visibilitychange'" in html)
    return c


if __name__ == "__main__":
    import sys
    sys.exit(1 if run().failures else 0)

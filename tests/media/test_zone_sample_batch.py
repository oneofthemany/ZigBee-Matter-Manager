"""
Lag rows are buffered and written every SAMPLE_FLUSH_S, and at session stop,
keeping the time they were taken (open-zone.md §A.1).
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from datetime import datetime

from harness import Checker, REPO  # noqa: F401  (REPO sets sys.path)

from modules.media import cast_sync
from modules.media.cast_sync import OpenZone


class _DB:
    def __init__(self):
        self.writes = []

    def write_samples(self, group, rows):
        self.writes.append((group, list(rows)))


def _zone(tmp: str) -> OpenZone:
    return OpenZone(None, {
        "trims_file": f"{tmp}/t.json", "model_trims_file": f"{tmp}/mt.json",
        "groups_file": f"{tmp}/g.json", "model_file": f"{tmp}/m.json",
    })


def run() -> Checker:
    c = Checker("zone_sample_batch")
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(_batching(c, tmp))
    return c


async def _batching(c: Checker, tmp: str) -> None:
    c.section("rows are written in batches, each keeping its own time")
    db, saved = _DB(), cast_sync._sdb
    cast_sync._sdb = db
    try:
        z = _zone(tmp)
        z._active_group = "lounge"
        z._sample_flushed = time.monotonic()
        before = datetime.now()
        await z._record_samples([{"session_id": "s", "player_id": "a",
                                  "kind": "poll"}])
        await z._record_samples([{"session_id": "s", "player_id": "b",
                                  "kind": "poll"}])
        c.check("nothing written inside the flush interval", db.writes == [],
                db.writes)
        z._sample_flushed -= cast_sync.SAMPLE_FLUSH_S
        await z._record_samples([{"session_id": "s", "player_id": "c",
                                  "kind": "poll"}])
        c.check("one write once the interval passes", len(db.writes) == 1,
                db.writes)
        group, rows = db.writes[0]
        c.check("to the session's group, all three rows",
                group == "lounge" and [r["player_id"] for r in rows]
                == ["a", "b", "c"], db.writes[0])
        c.check("each stamped when it was recorded",
                all(isinstance(r.get("ts"), datetime) and r["ts"] >= before
                    for r in rows), rows)
        c.check("the buffer is empty after", z._sample_buf == {})

        await z._record_samples([{"session_id": "s", "player_id": "d",
                                  "kind": "trim"}])
        await z._stop_session_locked()
        c.check("stopping the session writes what is left",
                len(db.writes) == 2 and db.writes[1][1][0]["player_id"] == "d",
                db.writes)
    finally:
        cast_sync._sdb = saved

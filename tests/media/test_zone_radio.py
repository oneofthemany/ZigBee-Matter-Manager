"""
Tidal radio on a zone: it starts, and its queue is topped up while it plays.

Real MediaService.play_tidal, MediaController, ZonePlayerProvider and OpenZone
queue; stubbed are Tidal's answers and the speakers.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from harness import Checker, REPO  # noqa: F401  (REPO sets sys.path)

from modules.media.cast_sync import OpenZone
from modules.media.controller import MediaController
from modules.media.models import MediaItem
from modules.media.players.zone import ZonePlayerProvider
from modules.media.service import MediaService
from test_zone_now_playing import _PerTrack

PID = "zone:g1"


def _track(n: int) -> MediaItem:
    return MediaItem(url="", title=f"Track {n}", artist="A", artwork_url="", media_type="tidal",
                     source_id=str(n), duration_ms=180000)


class _Rig:
    def __init__(self, seed: int = 5):
        z = self.zone = OpenZone(None, {})
        z._groups = {"g1": {"name": "Kitchen", "members": []}}
        z._write_json = lambda *a, **k: None
        z._last = {}
        z._source = SimpleNamespace(item_position_s=lambda: 1.0, kind="media")
        self.asked = []
        self.ctl = MediaController()
        self.speaker = _PerTrack()
        self.ctl.add_player_provider(ZonePlayerProvider(z, self.start))
        self.ctl.add_player_provider(self.speaker)
        self.next = 100

        async def similar(source_id, owner=""):
            self.asked.append(source_id)
            self.next += 3
            # The first is already in the queue.
            return [_track(1)] + [_track(n) for n in range(self.next - 3, self.next)]
        self.ctl.register_extender(similar)

        async def items(kind, tidal_id, mode="play", username=""):
            return [_track(n) for n in range(1, seed + 1)]

        async def collection(*a):
            return None
        self.service = SimpleNamespace(controller=self.ctl, tidal_items=items, tidal_collection=collection,
                                       zone_id=MediaService.zone_id)

    async def start(self, gid, media=None, duration_s=None, use_saved=False):
        z = self.zone
        z.running, z._active_group, z._session_media = True, gid, dict(media)
        z._streams = {"s": SimpleNamespace(player_id="cast:a", connected=True, parked_since=None)}
        z._queue, z._queue_pos = [dict(r) for r in media["items"]], int(media.get("start_index") or 0)
        return {"success": True}

    def halt(self):
        z = self.zone
        z._remember_last()
        z.running, z._active_group, z._session_media, z._streams = False, "", None, {}
        z._queue, z._queue_pos = [], 0

    async def play(self, pid=PID, mode="radio"):
        return await MediaService.play_tidal(self.service, pid, "track", "1", mode)

    async def poll(self, at=None):
        if at is not None:
            self.zone._queue_pos = at
        await self.ctl.refresh()
        await self.ctl.tick()

    @property
    def engine(self):
        return [r["source_id"] for r in self.zone._queue]

    @property
    def page(self):
        q = self.ctl._queue.get(PID)
        return [qi.item.source_id for qi in q.items]


async def _plays(c: Checker) -> None:
    c.section("radio on a zone starts and keeps going")
    r = _Rig()
    got = await r.play()
    c.check("it starts, with no error", got == {"success": True, "count": 5, "radio": True}, got)
    c.check("on the radio's tracks", r.engine == ["1", "2", "3", "4", "5"], r.engine)
    await r.poll(0)
    c.check("with four left nothing is asked for", r.asked == [] and len(r.engine) == 5, r.asked)
    await r.poll(1)
    c.check("with three left new ones are added, none twice", r.engine == ["1", "2", "3", "4", "5", "100", "101", "102"], r.engine)
    c.check("like the one playing", r.asked == ["2"], r.asked)
    c.check("the page shows the same queue", r.page == r.engine, r.page)
    c.check("what is playing stays", r.zone.now_playing()["source_id"] == "2")
    for at in (4, 7, 10):
        await r.poll(at)
    c.check("and again and again", len(r.engine) == 17 and r.page == r.engine, r.engine)

    c.section("stopping and starting again")
    await r.poll(9)
    snap = r.zone.session_snapshot()["media"]
    c.check("a restart resumes on an added track", snap["items"][snap["start_index"]]["source_id"] == r.engine[9] and len(snap["items"]) == 17, snap["start_index"])
    was = r.engine
    r.halt()
    await r.ctl.control(PID, "resume")
    c.check("so does a pause", r.engine == was and r.zone.now_playing()["source_id"] == was[9])
    await r.poll(15)
    c.check("and it is still topped up", len(r.engine) == 20 and r.page == r.engine, len(r.engine))
    saved = r.ctl._queue.snapshot()
    fresh = _Rig()
    fresh.next = 500
    fresh.ctl.restore_sessions({"queues": saved})
    await fresh.start("g1", r.zone.session_snapshot()["media"])
    await fresh.poll(18)
    c.check("after ZMM restarts too", len(fresh.engine) > 20 and fresh.page == fresh.engine, len(fresh.engine))


async def _refuses(c: Checker) -> None:
    c.section("nothing is added where it doesn't belong")
    r = _Rig()
    await r.play()
    r.halt()
    await r.poll()
    c.check("a stopped zone", r.asked == [] and len(r.page) == 5)
    await r.start("g1", {"items": [{"source_id": s} for s in ("7", "8")]})
    await r.poll(0)
    c.check("a zone playing something else", r.asked == [] and r.engine == ["7", "8"] and len(r.page) == 5, r.engine)
    await r.start("g1", {"items": [{"source_id": s} for s in ("9", "3", "8", "6", "0")]})
    await r.poll(1)
    c.check("even when both hold the track being played", r.engine == ["9", "3", "8", "6", "0"] and len(r.page) == 5, (r.engine, r.page))
    for _ in range(3):
        await r.poll(1)
    c.check("and Tidal isn't asked over and over", len(r.asked) == 1, r.asked)
    await r.play()
    await r.poll(1)
    c.check("until radio is started again", len(r.engine) == 8 and r.page == r.engine, r.engine)
    got = await r.zone.extend_queue("g2", [{"source_id": "x"}], r.engine)
    c.check("another zone", not got["success"] and len(r.engine) == 8, got)


async def _others(c: Checker) -> None:
    c.section("the rest is as it was")
    r = _Rig()
    await r.play(mode="play")
    await r.poll(4)
    c.check("an album on a zone ends where it ends", r.asked == [] and len(r.engine) == 5)
    r = _Rig(seed=3)
    await r.play("cast:one")
    await r.poll()
    q = r.ctl._queue.get("cast:one")
    c.check("radio on one speaker is topped up", len(q.items) == 6 and r.asked == ["1"], len(q.items))
    c.check("and played track by track", [i.source_id for i in r.speaker.loads] == ["1"], r.speaker.loads)


def run() -> Checker:
    c = Checker("zone_radio")
    for part in (_plays, _refuses, _others):
        asyncio.run(part(c))
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

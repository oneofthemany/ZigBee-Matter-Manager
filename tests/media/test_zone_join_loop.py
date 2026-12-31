"""
OpenZone: one speaker, or a stalled source, must not loop the whole zone
through re-aligns (open-zone.md §7.1, §7.3, §A.2).

The real ladder (`_escalate_shortfall`, `_end_probe`, `_request_realign`), the
target bound and the decoder loop are exercised; `_realign_group` is replaced by
a recorder, since what is asserted is whether the zone is re-aligned at all.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from types import SimpleNamespace

from harness import Checker, REPO  # noqa: F401  (REPO sets sys.path)

from modules.media import cast_sync, sync_source as _src
from modules.media.cast_sync import OpenZone, _Stream, RATE


class _Line:
    """Delay line with the real geometry: the head ``delay_s`` past the play
    point, ``capacity_s`` resident behind it."""

    closed_form = False

    def __init__(self, z: OpenZone, delay_s: float = 4.0,
                 capacity_s: float = 20.0, behind_s: float = 0.0):
        self.z, self.delay_s, self.capacity_s = z, delay_s, capacity_s
        self.behind_s = behind_s       # >0: the head has fallen behind real time

    def latest_sample(self) -> int:
        play_now = (time.monotonic() - self.z._epoch) * RATE
        return int(play_now + (self.delay_s - self.behind_s) * RATE)

    def earliest_sample(self) -> int:
        return self.latest_sample() - int(self.capacity_s * RATE)


def _zone(tmp: str, **line) -> OpenZone:
    z = OpenZone(None, {
        "trims_file": f"{tmp}/trims.json",
        "model_trims_file": f"{tmp}/model_trims.json",
        "groups_file": f"{tmp}/groups.json",
        "model_file": f"{tmp}/model.json",
    })
    z.running = True
    z._epoch = time.monotonic() - 100.0
    z._source = _Line(z, **line)
    z._ring_capacity_s = z._source.capacity_s
    z.realigns = []

    async def realign(reason):
        z.realigns.append(reason)
    z._realign_group = realign
    return z


def _stream(z: OpenZone, sid: str, latency_s: float = 0.5,
            heard: bool = True) -> _Stream:
    st = _Stream(sid, f"cast:{sid}", sid)
    st.pos = 0.0
    st.connected = True
    st.latency_s = latency_s
    st.heard_since_load = heard
    z._streams[sid] = st
    return st


async def _settle():
    await asyncio.sleep(0)      # let a scheduled re-align task run


def run() -> Checker:
    c = Checker("zone_join_loop")
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(_never_played_is_parked(c, tmp))
        asyncio.run(_never_fetched_is_parked(c, tmp))
        asyncio.run(_played_device_still_realigns(c, tmp))
        asyncio.run(_starving_source_blames_nobody(c, tmp))
        asyncio.run(_slow_joiner_gets_one_realign(c, tmp))
        asyncio.run(_realign_cap(c, tmp))
        _target_cap_seats_the_fastest(c, tmp)
        _over_cap_readings_do_not_set_target(c, tmp)
    asyncio.run(_decoder_watchdog(c))
    return c


async def _never_played_is_parked(c: Checker, tmp: str) -> None:
    c.section("a device that never played since its LOAD is parked, zone untouched")
    z = _zone(tmp)
    other = _stream(z, "kitchen")
    wiim = _stream(z, "wiim", heard=False)
    wiim.reloads_since_align = cast_sync.STREAM_RELOADS_BEFORE_REALIGN
    began = time.monotonic()
    z._escalate_shortfall(wiim, "wiim has reported no playable position for 30s")
    await _settle()
    c.check("no zone re-align", z.realigns == [], z.realigns)
    c.check("the silent device is parked", wiim.parked_since is not None)
    c.check("the others are left playing", other.parked_since is None)
    wait = wiim.park_probe_at - began
    c.check(f"first retry backs off ({wait:.0f}s)",
            wait >= 2 * cast_sync.STREAM_PARK_RETRY_S - 1, wait)
    wiim.parked_since = None
    wiim.reloads_since_align = cast_sync.STREAM_RELOADS_BEFORE_REALIGN
    began = time.monotonic()
    z._escalate_shortfall(wiim, "again")
    wait2 = wiim.park_probe_at - began
    c.check(f"the back-off doubles ({wait2:.0f}s)", wait2 >= 2 * wait - 1, wait2)
    for _ in range(10):
        wiim.parked_since = None
        wiim.reloads_since_align = cast_sync.STREAM_RELOADS_BEFORE_REALIGN
        z._escalate_shortfall(wiim, "again")
    c.check("and is capped",
            wiim.park_probe_at - time.monotonic()
            <= cast_sync.STREAM_NOPLAY_RETRY_MAX_S + 1)


async def _never_fetched_is_parked(c: Checker, tmp: str) -> None:
    c.section("a device that refuses the session's first LOAD is retried, not lost")
    z = _zone(tmp)
    loads, holder = [], {}

    class _Provider:
        async def _get_cast(self, _uuid):
            return SimpleNamespace(cast_info=SimpleNamespace(host="127.0.0.1"))

        def device_key(self, _pid):
            return "192.0.2.1"

    def refuse(_cast, url):
        loads.append(url)
        raise RuntimeError("media did not start (state=IDLE)")

    async def resolve(host):
        return holder.get(host)
    z.cast = _Provider()
    z._play_stream = refuse
    z.set_input_resolver(resolve)
    other = _stream(z, "kitchen")
    wiim = _stream(z, "wiim", heard=False)
    wiim.pos, wiim.connected = None, False       # never fetched: never seated
    began = time.monotonic()
    await z._launch_stream(wiim.player_id, wiim.sid, gate="input")
    await _settle()
    c.check("both attempts were made", len(loads) == 2, loads)
    c.check("the device is parked for a retry", wiim.parked_since is not None)
    c.check("and not as something in use", wiim.yield_kind == "")
    c.check("the first retry backs off",
            wiim.park_probe_at - began >= 2 * cast_sync.STREAM_PARK_RETRY_S - 1)
    c.check("no zone re-align", z.realigns == [], z.realigns)
    c.check("the others are left playing", other.parked_since is None)

    holder["192.0.2.1"] = "HDMI-ARC"             # by the retry it is on the TV
    await z._rejoin_stream(wiim)
    c.check("the retry reads its input and does not LOAD over it",
            len(loads) == 2, loads)
    c.check("it then reports what holds it",
            wiim.yield_reason == "HDMI-ARC", wiim.yield_reason)

    holder.clear()
    late = _stream(z, "late", heard=False)
    late.pos = None                              # fetching, not yet seated
    await z._launch_stream(late.player_id, late.sid, gate="input")
    c.check("one that is fetching the stream is left to the pre-roll",
            late.parked_since is None)


async def _played_device_still_realigns(c: Checker, tmp: str) -> None:
    c.section("a device that plays but cannot be reached still re-aligns the zone")
    z = _zone(tmp)
    st = _stream(z, "elena")
    st.reloads_since_align = cast_sync.STREAM_RELOADS_BEFORE_REALIGN
    z._escalate_shortfall(st, "elena +5000 ms out")
    await _settle()
    c.check("one re-align", len(z.realigns) == 1, z.realigns)
    c.check("not parked", st.parked_since is None)


async def _starving_source_blames_nobody(c: Checker, tmp: str) -> None:
    c.section("a source behind the play point: no speaker is reloaded or re-aligned")
    z = _zone(tmp, behind_s=30.0)
    c.check("source reads as starving", z._source_starving())
    st = _stream(z, "kitchen")
    st.reloads_since_align = cast_sync.STREAM_RELOADS_BEFORE_REALIGN
    z._escalate_shortfall(st, "kitchen has reported no playable position")
    st.reloads_since_align = 0
    reloads = st.reloads
    z._escalate_shortfall(st, "kitchen +30000 ms out")
    await _settle()
    c.check("no re-align", z.realigns == [], z.realigns)
    c.check("no reload", st.reloads == reloads and st.last_reload is None)
    c.check("not parked", st.parked_since is None)
    z._source.behind_s = 0.0
    c.check("healthy source is not starving", not z._source_starving())


async def _slow_joiner_gets_one_realign(c: Checker, tmp: str) -> None:
    c.section("a device that cannot be seated: one re-align around it, then parked")
    z = _zone(tmp)
    z._target_lag = 8.34
    z._seat_fits = lambda st, precomp: False
    st = _stream(z, "wiim", latency_s=0.0)
    z._last_realign = time.monotonic()       # the interval must not hold it off
    st.probing = True
    z._end_probe(st, 0.9)
    await _settle()
    c.check("the zone re-aligns around it", len(z.realigns) == 1, z.realigns)
    c.check("not parked yet", st.parked_since is None)
    c.check("probe released", st.probing is False)
    st.probing = True
    z._end_probe(st, 0.9)
    await _settle()
    c.check("no second re-align", len(z.realigns) == 1, z.realigns)
    c.check("parked instead", st.parked_since is not None)

    async def on_main(_call):
        return object()           # the cast provider resolves it: it is back
    z._on_main = on_main
    z.cast = type("C", (), {"_get_cast": lambda self, _u: None})()

    async def reload(s, rejoin=False):
        pass
    z._reload_stream = reload
    await z._rejoin_stream(st)
    c.check("a new return earns a new re-align", st.join_realigned is False)


async def _realign_cap(c: Checker, tmp: str) -> None:
    c.section("re-aligns that never settle are capped; the trigger is parked")
    z = _zone(tmp)
    st = _stream(z, "elena")
    now = time.monotonic()
    z._realign_log = [now - 30 * (i + 1)
                      for i in range(cast_sync.STREAM_REALIGN_CAP_N)]
    st.reloads_since_align = cast_sync.STREAM_RELOADS_BEFORE_REALIGN
    z._escalate_shortfall(st, "elena out")
    await _settle()
    c.check("no further re-align", z.realigns == [], z.realigns)
    c.check("the trigger is parked", st.parked_since is not None)

    z2 = _zone(tmp)
    st2 = _stream(z2, "elena")
    z2._realign_log = [now - cast_sync.STREAM_REALIGN_CAP_WINDOW_S - 60] * 5
    st2.reloads_since_align = cast_sync.STREAM_RELOADS_BEFORE_REALIGN
    z2._escalate_shortfall(st2, "elena out")
    await _settle()
    c.check("re-aligns outside the window do not count",
            len(z2.realigns) == 1, z2.realigns)
    c.check("and it is logged", len(z2._realign_log) == 1, z2._realign_log)


def _target_cap_seats_the_fastest(c: Checker, tmp: str) -> None:
    c.section("the target cap is one the fastest device can actually be seated on")
    z = _zone(tmp)
    fast = _stream(z, "display", latency_s=0.5)
    _stream(z, "kitchen", latency_s=7.9)
    cap = z._target_lag_cap()
    c.check(f"cap below the ring's span ({cap:.2f}s)",
            cap < z._ring_capacity_s - z._source.delay_s + 0.5 + 1e-9, cap)
    z._target_lag = cap
    precomp = z._precomp_for_target(fast.latency_s)
    c.check("the fastest device seats at the cap",
            z._seat_fits(fast, precomp), precomp)
    z._target_lag = cap + 2.0
    precomp = z._precomp_for_target(fast.latency_s)
    c.check("and not two seconds past it", not z._seat_fits(fast, precomp))


def _over_cap_readings_do_not_set_target(c: Checker, tmp: str) -> None:
    c.section("a lag the delay line cannot hold never sets the target")
    z = _zone(tmp)
    for sid, lat in (("a", 0.5), ("b", 7.9)):
        _stream(z, sid, latency_s=lat)
    t = z._bounded_target({"a": 7.9, "b": 41.7})
    c.check(f"over-cap reading left out ({t})",
            t is not None and abs(t - (7.9 + cast_sync.STREAM_LAG_MARGIN_S)) < 1e-9, t)
    c.check("all over the cap: no target",
            z._bounded_target({"a": 34.0, "b": 41.7}) is None)


async def _decoder_watchdog(c: Checker) -> None:
    c.section("a decoder that goes silent without exiting is restarted")

    class _Silent:
        rc = None

        async def read(self):
            await asyncio.Event().wait()

        def kill_nowait(self):
            pass

        async def close(self):
            pass

    src = _src.MediaSource("http://example.invalid/stream",
                           epoch=time.monotonic(), delay_s=2.0)
    src._running = True

    async def spawn(url, ahead_s):
        return _Silent()
    src._spawn = spawn
    old = _src.DECODE_STALL_S
    _src.DECODE_STALL_S = 0.3
    try:
        began = time.monotonic()
        await asyncio.wait_for(src._decode_once(), timeout=5.0)
        took = time.monotonic() - began
        c.check(f"the decode pass ends ({took:.2f}s)", took < 2.0, took)
        c.check("counted as a stall", src._stalls == 1, src._stalls)
    except asyncio.TimeoutError:
        c.check("the decode pass ends", False, "hung")
    finally:
        _src.DECODE_STALL_S = old

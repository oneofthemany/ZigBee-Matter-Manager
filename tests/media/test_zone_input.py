"""
OpenZone: a LinkPlay member's input is polled while the zone plays
(open-zone.md §7.1).

Cast may go on reporting PLAYING from a WiiM that has switched to HDMI-ARC, so
the box itself is read every few seconds: two foreign readings in a row step it
aside; one glitched reply does not. The mode a box reports *while the zone is
audibly playing on it* is learned as Cast's own — never an input, which beside
a PLAYING status means the status is stale. The real `_sweep_inputs`,
`_check_input`, policy and `LinkPlayDirectory` are exercised against a stubbed
httpapi.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

from harness import Checker, REPO  # noqa: F401  (REPO sets sys.path)

from modules.media import cast_sync, linkplay
from modules.media.linkplay import LinkPlayDirectory
from test_zone_yield import _fake_cast, _stream, _loads
from test_zone_lock import _zone, HOST


def _directory(tmp: str, modes: dict) -> LinkPlayDirectory:
    d = LinkPlayDirectory(state_file=f"{tmp}/linkplay.json")
    d._devices[HOST] = {"ip": HOST, "name": "WiiM Ultra"}

    async def get(ip, command, timeout):
        m = modes.get("mode")
        return None if m is None else {"mode": str(m), "status": modes.get("status", "")}
    d._get_json = get
    return d


def _wire(z, d) -> None:
    z.set_input_resolver(d.owner_for_host)
    z.set_input_reader(d.read_host, d.learn_cast_mode)


def _playing(st) -> None:
    st.state = "PLAYING"
    st.last_lag_at = time.monotonic()


async def _poll(z, st) -> None:
    st.input_check_at = 0.0
    z._sweep_inputs()
    await asyncio.sleep(0.02)


def _dir_learning(c: Checker, tmp: str) -> None:
    c.section("directory: Cast's own mode is learned, an input never is")

    async def go():
        modes = {"mode": 2}
        d = _directory(tmp, modes)
        r = await d.read(HOST)
        c.check("DLNA reads as foreign before learning",
                r["owner"] == "DLNA" and not r["input"], r)
        c.check("learning it is accepted", d.learn_cast_mode(HOST, 2))
        c.check("…and it then reads as free",
                (await d.read(HOST))["owner"] is None)
        c.check("an input is refused", not d.learn_cast_mode(HOST, 49))
        c.check("…as is a multiroom follower", not d.learn_cast_mode(HOST, 99))
        d2 = _directory(tmp, modes)
        c.check("the learned mode survives a restart", d2.cast_mode(HOST) == 2)
        json.dump({"cast_modes": {HOST: 49}}, open(f"{tmp}/linkplay.json", "w"))
        d3 = _directory(tmp, modes)
        c.check("a saved input is never loaded as Cast's",
                d3.cast_mode(HOST) is None)
        modes["mode"] = None
        r = await d.read(HOST)
        c.check("no reply answers from memory, marked stale",
                r["stale"] and r["mode"] == 2, r)
    asyncio.run(go())


def _switch(c: Checker, tmp: str) -> None:
    c.section("a switch to HDMI-ARC is caught while Cast still says PLAYING")

    async def go():
        z = _zone(tmp, _fake_cast())
        loaded = _loads(z)
        modes = {"mode": 10}
        _wire(z, _directory(tmp, modes))
        st = _stream(z)
        _playing(st)
        await _poll(z, st)
        c.check("on the network input nothing happens",
                st.parked_since is None and st.input_mode == 10)
        c.check("status carries the reading",
                z.status()["devices"][0]["input"] == {"mode": 10, "owner": ""})
        modes["mode"] = 49
        _playing(st)
        await _poll(z, st)
        c.check("one reading is not enough", st.parked_since is None
                and st.input_strikes == 1)
        _playing(st)
        await _poll(z, st)
        c.check("the second steps it aside",
                st.yield_kind == "input" and st.yield_reason == "HDMI-ARC")
        c.check("no LOAD was issued", loaded == [])
        c.check("an input seen beside a live PLAYING is not learned",
                z._input_learner.__self__.cast_mode(HOST) is None)
    asyncio.run(go())


def _glitch(c: Checker, tmp: str) -> None:
    c.section("one glitched reading does not drop a speaker")

    async def go():
        z = _zone(tmp, _fake_cast())
        modes = {"mode": 49}
        _wire(z, _directory(tmp, modes))
        st = _stream(z)
        _playing(st)
        await _poll(z, st)
        modes["mode"] = 10
        await _poll(z, st)
        modes["mode"] = 49
        await _poll(z, st)
        c.check("the strike count resets on a network reading",
                st.parked_since is None and st.input_strikes == 1)
    asyncio.run(go())


def _learn(c: Checker, tmp: str) -> None:
    c.section("the mode Cast plays in is learned from a live zone")

    async def go():
        z = _zone(tmp, _fake_cast())
        modes = {"mode": 2}                    # suppose Cast reads as DLNA
        d = _directory(tmp, modes)
        _wire(z, d)
        st = _stream(z)
        for _ in range(3):
            _playing(st)
            await _poll(z, st)
        c.check("a zone audibly playing is not yielded over its own mode",
                st.parked_since is None, st.yield_reason)
        c.check("the mode is learned", d.cast_mode(HOST) == 2)
        c.check("the reading is shown as free", st.input_owner == "")
    asyncio.run(go())


def _stale(c: Checker, tmp: str) -> None:
    c.section("a stale Cast status teaches nothing")

    async def go():
        z = _zone(tmp, _fake_cast())
        modes = {"mode": 1}                    # AirPlay took it
        d = _directory(tmp, modes)
        _wire(z, d)
        st = _stream(z)
        st.state = "PLAYING"
        st.last_lag_at = time.monotonic() - 60  # no lag read for a minute
        await _poll(z, st)
        await _poll(z, st)
        c.check("it yields to AirPlay", st.yield_reason == "AirPlay")
        c.check("and AirPlay is not learned as Cast", d.cast_mode(HOST) is None)
    asyncio.run(go())


def _policies(c: Checker, tmp: str) -> None:
    c.section("the poll obeys the speaker's policy")

    async def go():
        z = _zone(tmp, _fake_cast())
        modes = {"mode": 49}
        _wire(z, _directory(tmp, modes))
        st = _stream(z)
        await z.set_policy("cast:a", mode="reclaim")
        for _ in range(3):
            await _poll(z, st)
        c.check("reclaim: never stepped aside", st.parked_since is None)
        await z.set_policy("cast:a", mode="sticky")
        for _ in range(2):
            await _poll(z, st)
        lock = z.policy("cast:a")["lock"]
        c.check("sticky: the switch becomes a lock",
                bool(lock) and lock["reason"] == "HDMI-ARC"
                and st.yield_kind == "lock", lock)
    asyncio.run(go())


def _claim(c: Checker, tmp: str) -> None:
    c.section("reclaim puts the box itself back on the network input")

    async def go():
        z = _zone(tmp, _fake_cast())
        loaded = _loads(z)
        modes = {"mode": 49}
        d = _directory(tmp, modes)
        sent = []

        async def send(ip, command, timeout=0):
            sent.append(command)
            modes["mode"] = 10
            return True
        d._send = send
        _wire(z, d)
        z.set_input_claimer(d.claim_host)
        st = _stream(z)

        for _ in range(3):
            await _poll(z, st)
        c.check("auto: a box on HDMI-ARC is never switched", sent == [], sent)

        await z.set_policy("cast:a", mode="reclaim")
        st.parked_since, st.yield_kind = None, ""
        modes["mode"] = 49
        for _ in range(2):
            await _poll(z, st)
        await asyncio.sleep(0.05)
        c.check("a box that left for HDMI-ARC mid-session is told to switch",
                sent == ["setPlayerCmd:switchmode:wifi"], sent)
        c.check("and is re-LOADed into the zone", len(loaded) == 1, len(loaded))
        c.check("without a strike against it — it was taken, not failing",
                st.reloads_since_align == 0, st.reloads_since_align)

        modes["mode"] = 49
        for _ in range(2):
            await _poll(z, st)
        await asyncio.sleep(0.05)
        c.check("a box that flips straight back is not re-LOADed in a loop",
                len(loaded) == 1, len(loaded))

        del sent[:]
        modes["mode"] = 10
        await z._claim_input("cast:a")
        c.check("a box already on the network is sent nothing", sent == [], sent)
        modes["mode"] = None
        d._last_mode[HOST] = (time.monotonic(), 49)
        await z._claim_input("cast:a")
        c.check("nor is one that did not answer, on a remembered reading",
                sent == [], sent)
    asyncio.run(go())


def _idle_reading(c: Checker, tmp: str) -> None:
    c.section("directory: HDMI-ARC is idle only after two unbroken silent minutes")

    async def go():
        modes = {"mode": 49, "status": "stop"}
        d = _directory(tmp, modes)
        clock = [1000.0]
        real, linkplay.time = linkplay.time, SimpleNamespace(monotonic=lambda: clock[0])

        async def after(seconds, **now) -> bool:
            """Idle at the end of ``seconds`` more, read every ten."""
            modes.update(now)
            for _ in range(int(seconds / 10)):
                clock[0] += 10
                await d.read(HOST)
            return await d.input_idle(HOST)
        try:
            c.check("not at first sight", not await d.input_idle(HOST))
            c.check("nor after 110 s", not await after(110))
            c.check("after two minutes it is", await after(20))
            c.check("the reading still names the input",
                    (await d.read(HOST))["owner"] == "HDMI-ARC")
            c.check("TV sound ends it at once", not await after(10, status="play"))
            c.check("and the two minutes start again",
                    not await after(110, status="stop") and await after(20))
            for status in ("pause", "load", ""):
                c.check(f"status {status!r} is not idle",
                        not await after(300, status=status))
            c.check("another input is never idle",
                    not await after(300, mode=43, status="stop"))
            await after(300, mode=49)
            modes["mode"] = None
            clock[0] += 10
            c.check("a box that does not answer is not idle",
                    not await d.input_idle(HOST))
            modes["mode"] = 49
            clock[0] += linkplay.IDLE_GAP_S + 1
            c.check("unseen time does not count as silence",
                    not await d.input_idle(HOST))
        finally:
            linkplay.time = real
    asyncio.run(go())


def _idle_taken(c: Checker, tmp: str) -> None:
    c.section("a WiiM left on HDMI-ARC joins once the TV is idle")

    async def go():
        z = _zone(tmp, _fake_cast(app_id=None, player_state="IDLE"))
        loaded = _loads(z)
        modes = {"mode": 49, "status": "play"}
        d = _directory(tmp, modes)
        order = []

        async def send(ip, command, timeout=0):
            order.append(command)
            modes["mode"] = 10
            return True
        d._send = send
        _wire(z, d)
        z.set_input_claimer(d.claim_host)
        z.set_input_idle(d.input_idle)
        st = _stream(z)

        def silent(seconds):
            modes.update(mode=49, status="stop")
            now = time.monotonic()
            d._idle[HOST] = (now - seconds, now)

        await z._launch_stream("cast:a", "a", gate="input")
        c.check("TV playing at zone start: left alone",
                loaded == [] and order == [] and st.yield_reason == "HDMI-ARC")
        for _ in range(3):
            await z._rejoin_stream(st)
        c.check("and while the zone plays", loaded == [] and order == [])
        silent(60)
        await z._rejoin_stream(st)
        c.check("a minute's silence is not enough", loaded == [] and order == [])
        silent(linkplay.IDLE_AFTER_S + 1)
        await z._rejoin_stream(st)
        c.check("two minutes: switched to the network input",
                order == ["setPlayerCmd:switchmode:wifi"], order)
        c.check("and playing the zone, with no further wait",
                len(loaded) == 1 and st.parked_since is None, loaded)

        modes.update(mode=49, status="play")
        for _ in range(2):
            _playing(st)
            await _poll(z, st)
        c.check("the TV coming back takes it, and the zone steps aside",
                st.yield_reason == "HDMI-ARC" and len(loaded) == 1)

        st.parked_since, st.yield_kind, st.yield_reason = None, "", ""
        silent(linkplay.IDLE_AFTER_S + 1)
        await z._launch_stream("cast:a", "a", gate="input")
        c.check("an idle TV at zone start: joins straight away",
                len(order) == 2 and len(loaded) == 2, (order, loaded))

        async def ignored(ip, command, timeout=0):
            order.append(command)
            return True
        d._send = ignored
        silent(linkplay.IDLE_AFTER_S + 1)
        for _ in range(3):
            await z._launch_stream("cast:a", "a", gate="input")
        c.check("a box that ignores the switch is not asked again at once",
                len(order) == 3 and len(loaded) == 3, (order, loaded))
        del order[2:], loaded[2:]

        silent(linkplay.IDLE_AFTER_S + 1)
        await z.set_policy("cast:a", mode="sticky")
        await z._launch_stream("cast:a", "a", gate="input")
        c.check("sticky still locks, idle or not",
                st.yield_kind == "lock" and len(loaded) == 2 and len(order) == 2)
    asyncio.run(go())


def _cadence(c: Checker, tmp: str) -> None:
    c.section("cadence")

    async def go():
        z = _zone(tmp, _fake_cast())
        reads = []

        async def reader(host):
            reads.append(host)
            await asyncio.sleep(0.05)
            return None
        z.set_input_reader(reader)
        st = _stream(z)
        z._sweep_inputs()
        z._sweep_inputs()
        await asyncio.sleep(0.1)
        c.check("one read in flight, and none before the interval",
                len(reads) == 1, reads)
        c.check("a non-LinkPlay speaker carries no input",
                st.input_mode is None
                and z.status()["devices"][0]["input"] is None)
        z._yield_stream(st, "cast", "YouTube")
        st.input_check_at = 0.0
        z._sweep_inputs()
        await asyncio.sleep(0.1)
        c.check("a yielded speaker is left to its own probe", len(reads) == 1)
        z._preroll = True
        c.check("nothing is read during pre-roll",
                z._sweep_inputs() is None and len(reads) == 1)
    asyncio.run(go())


def run() -> Checker:
    c = Checker("zone_input")
    import tempfile
    for fn in (_dir_learning, _switch, _glitch, _learn, _stale, _policies,
               _claim, _idle_reading, _idle_taken, _cadence):
        with tempfile.TemporaryDirectory() as tmp:
            fn(c, tmp)
    return c


if __name__ == "__main__":
    import sys
    sys.exit(1 if run().failures else 0)

"""
A stand-in strip following a stand-in zone (modules/hue_music.py): the effect, starting and
stopping with the zone, giving way to TV sync and ordinary commands, and restarts.
"""

from __future__ import annotations

import asyncio
import json
import struct
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from harness import Checker

from modules import hue_bridge as B
from modules import hue_music as M
from modules import hue_presets as P
from modules import hue_stream as S
from modules.media.cast_sync import OpenZone
from modules.media.sync_source import RATE as HZ, _Ring
from modules.media.zone_loop import ZoneLoop
from beat_tracks import track
from test_hue_presets import BEFORE, SCALE, STRIP, Strip, _levels, _ping, until

DT = 1 / M.RATE


def drums(bpm: float, seconds: float, level: float = 0.5, bed: float = 0.05) -> np.ndarray:
    t = np.arange(int(seconds * HZ)) / HZ
    into = t % (60 / bpm)
    return (level * np.sin(2 * np.pi * 60 * into) * np.exp(-into / 0.08) + bed * np.sin(2 * np.pi * 440 * t)).astype(np.float32)


def watch(sound: np.ndarray):
    e, out = M.Effect(HZ), []
    for i in range(int(len(sound) / HZ * M.RATE) - 1):
        n = int(i * DT * HZ)
        e.step(sound[n:n + M.WINDOW] if n + M.WINDOW <= len(sound) else None, DT)
        out.append((e.level, e.at))
    return out


def flashes(levels, seconds=1.0):
    """The most rises of a tenth or more starting in any second."""
    ups = [i for i, (a, b) in enumerate(zip(levels, levels[1:])) if b - a >= 0.1]
    n = int(seconds * M.RATE)
    return max((sum(1 for u in ups if k <= u < k + n) for k in ups), default=0)


def _effect(c: Checker) -> None:
    c.section("the effect")
    out = watch(drums(120, 20))
    levels = [l for l, _ in out][5 * M.RATE:]
    ups = [i for i, (a, b) in enumerate(zip(levels, levels[1:])) if b - a > 0.2]
    gaps = np.diff(ups) * DT
    c.check("every beat at 120 a minute is a pulse", 28 <= len(ups) <= 31 and abs(np.median(gaps) - 0.5) < 0.04, (len(ups), list(gaps[:5])))
    c.check("bright on the beat, calm but lit between", max(levels) > 0.85 and M.FLOOR <= min(levels) < 0.5, (min(levels), max(levels)))
    loud, quiet = out[-1][1] - out[-1 - 5 * M.RATE][1], None
    c.check("the colours travel, no faster than the fastest preset", 5 / M.LAP_CALM_S < loud <= 5 / M.LAP_LOUD_S + 1e-9, loud)
    both = watch(np.concatenate([drums(120, 10), drums(120, 10, 0.05, 0.005)]))
    quiet = [l for l, _ in both][13 * M.RATE:]
    c.check("a quiet passage is calmer", max(quiet) < max(l for l, _ in both[:10 * M.RATE]) - 0.25, max(quiet))
    still = watch(np.zeros(5 * HZ, dtype=np.float32))
    c.check("silence is still, and lit", len(set(still)) == 1 and still[0] == (M.FLOOR, 0.0), set(still))
    rng = np.random.default_rng(1)
    hard = {"fast drums": drums(400, 15), "very fast drums": drums(900, 15), "noise": rng.normal(0, 0.3, 15 * HZ).astype(np.float32),
            "bursts": (rng.random(15 * 40) > 0.5).repeat(HZ // 40).astype(np.float32) * drums(60, 15)[:15 * 40 * (HZ // 40)] * 1.5,
            **{f"{b} a minute": drums(b, 15) for b in range(60, 220, 7)}}
    worst = {k: flashes([l for l, _ in watch(v)]) for k, v in hard.items()}
    c.check("nothing flashes more than three times a second", max(worst.values()) <= 3, worst)
    c.check("nor goes dark", all(min(l for l, _ in watch(v)) >= M.FLOOR for v in hard.values()))
    e = M.Effect(HZ)
    e.at = 0.3
    every = [z for p in P.PRESETS for z in e.colours(p, 7, 1.0)]
    c.check("any preset's colours", all(0 < l <= 1 and 0 < x < 0.74 and 0 < y < 0.83 for l, x, y in every))


class Source:
    delay_s = 4.0

    def __init__(self, sound):
        self.ring = _Ring(len(sound) + 10, 2, origin=0)
        self.ring.write(np.repeat(sound[:, None], 2, axis=1))

    def peek(self, n0, n):
        return self.ring.read(n0, n, count=False)

    def earliest_sample(self):
        return self.ring.start


class Engine:
    """Only what ZoneSound reads, and the real `hearing`; anything else fails."""
    hearing, served = OpenZone.hearing, OpenZone.served

    def __init__(self):
        self._groups = {"z1": {"name": "Lounge"}, "z2": {"name": "Kitchen"}}
        self.running, self._active_group, self._session_id, self._preroll = False, "", "", False
        self._epoch, self._target_lag, self._source = 0.0, 6.0, Source(drums(120, 30))
        self._n = 0

    def _reader_head(self):
        return int((time.monotonic() - self._epoch - 3.5) * HZ)          # 2.5 s before it is heard

    def play(self, zone="z1"):
        self._n += 1
        self.running, self._active_group, self._session_id = True, zone, f"s{self._n}"
        self._epoch = time.monotonic() - 10

    def stop(self):
        self.running, self._active_group = False, ""


async def _timing(c: Checker) -> None:
    c.section("the moment being heard")
    e = Engine()
    e._source = Source((np.arange(30 * HZ) / HZ).astype(np.float32))         # each sample says when it is
    sound = M.ZoneSound(lambda: SimpleNamespace(engine=e, hearing=e.hearing))
    c.check("nothing while stopped", await sound.heard(0) is None and sound.playing() is None)
    e.play()

    async def middle(ahead):
        return float((await sound.heard(ahead))[M.WINDOW // 2])
    c.check("behind the timeline by the speakers' lag", abs(await middle(0) - 4.0) < 0.02)
    c.check("and ahead by what is asked", abs(await middle(0.1) - 4.1) < 0.02)
    e._target_lag = None
    c.check("the source's own delay until the lag is known", abs(await middle(0) - 6.0) < 0.02)
    e._preroll = True
    c.check("nothing while the speakers are lined up", await sound.heard(0) is None)
    c.check("zones by name, with no call into the engine", sound.zones() == [{"id": "z1", "name": "Lounge"}, {"id": "z2", "name": "Kitchen"}])
    c.check("OpenZone off: nothing", M.ZoneSound(lambda: None).playing() is None and M.ZoneSound(lambda: None).zones() == [])
    e._preroll, where, loop = False, [], ZoneLoop(e)
    e.start = e.stop = lambda: None
    e._http_task = None
    plain = e._source.peek
    e._source.peek = lambda *a: where.append(threading.current_thread().name) or plain(*a)
    loop.start()
    try:
        sound = M.ZoneSound(lambda: loop)
        got = await sound.heard(0)
        c.check("copied on the engine's own loop, which alone may read its buffer", got is not None and where == ["openzone"], where)
        e._source.peek = lambda *a: time.sleep(0.6)
        t = time.monotonic()
        c.check("a stalled engine holds nothing up", await sound.heard(0) is None and time.monotonic() - t < 0.4)
    finally:
        e.running = False
        await asyncio.to_thread(loop.stop)
    import inspect
    init = inspect.getsource(OpenZone.__init__)
    c.check("the real engine has all it reads", all(f"self.{n}" in init for n in
            ("_groups", "running", "_active_group", "_session_id", "_preroll", "_epoch", "_target_lag", "_source")))


def _hub(tmp, strip, engine):
    sent = []

    async def send_command(command, value=None, **_):
        sent.append(command)
        strip.on = command == "on" or strip.on and command != "off"
        return True
    dev = SimpleNamespace(state={"on": True}, send_command=send_command, sent=sent)
    service = lambda: SimpleNamespace(devices={STRIP: dev})
    presets = P.HuePresets(service, tmp, SCALE, radio=lambda i: strip, ping=lambda i: _ping)
    P.set_hue_presets(presets)
    hub = M.HueMusic(service, M.ZoneSound(lambda: engine), tmp, SCALE, radio=lambda i: strip, ping=lambda i: _ping)
    M.set_hue_music(hub)
    return hub, presets, dev


fades = lambda strip: [struct.unpack_from("<H", f, 4)[0] for f in strip.frames]
doing = lambda hub: hub.status(STRIP)["doing"]


async def _following(c: Checker) -> None:
    c.section("following a zone")
    with tempfile.TemporaryDirectory() as tmp:
        strip, e = Strip(), Engine()
        hub, _, dev = _hub(tmp, strip, e)
        await hub.open()
        for args in (("nope", "party", 0), ("z1", "disco", 0), ("z1", "party", 501), ("z1", "party", 0, "strobe")):
            try:
                await hub.set(STRIP, *args)
                c.check(f"{args} refused", False)
            except ValueError:
                c.check(f"{args} refused", True)
        await hub.set(STRIP, "z1", "party", 0)
        e.play("z2")
        await asyncio.sleep(0.2)
        c.check("another zone playing is nothing to it", not strip.frames and doing(hub) == "waiting")
        e.play("z1")
        c.check("its zone starts: it follows, unasked", await until(lambda: len(strip.frames) > 20) and doing(hub) == "following")
        c.check("frames fade as TV sync's do", set(fades(strip)) == {M.FADE})
        c.check("no brighter than the strip was", max(max(_levels(f)) for f in strip.frames) <= 0x7FF * 0.51)
        c.check("and it changes with the music", len({tuple(_levels(f)) for f in strip.frames}) > 3)
        c.check("others timed", await until(lambda: hub.status(STRIP)["others"]["count"] > 0))
        c.check("brightness is the most it reaches", await M.before_command(STRIP, "brightness", 100))
        n = len(strip.frames)
        c.check("and shows", await until(lambda: max(max(_levels(f)) for f in strip.frames[n:] or [strip.frames[-1]]) > 0x7FF * 0.6))
        e.stop()
        c.check("the zone stops: the strip is as it was", await until(lambda: strip.log[-1] == "restore") and strip.restored[-1] == BEFORE and doing(hub) == "waiting")
        n = len(strip.frames)
        await asyncio.sleep(0.2)
        c.check("and nothing follows", len(strip.frames) == n)

        strip.on = False
        dev.sent.clear()
        e.play()
        c.check("a strip that was off is switched on the ordinary way", await until(lambda: len(strip.frames) > n + 3) and dev.sent == ["on"])
        e.stop()
        c.check("and is off again after", await until(lambda: strip.log[-1] == "restore") and strip.restored[-1]["on_off"] == 0)
        strip.on = True

        for command, value in (("off", None), ("toggle", None), ("color_temp", 2700), ("hs_color", [1, 1]), ("xy_color", [0.3, 0.3]), ("brightness", 0)):
            e.play()
            n = len(strip.frames)
            await until(lambda: len(strip.frames) > n + 2)
            restores = strip.log.count("restore")
            took = await M.before_command(STRIP, command, value)
            n = len(strip.frames)
            await asyncio.sleep(0.15)
            c.check(f"{command} ends it before it is sent, while the zone plays on", not took and doing(hub) == "ended" and len(strip.frames) == n
                    and strip.log[-1] == "stop" and strip.log.count("restore") == restores, strip.log[-3:])
        e.play()
        c.check("the zone's next start picks it up", await until(lambda: len(strip.frames) > n + 2))
        c.check("a group's off ends it", not await M.before_group(STRIP, {"state": "OFF"}) and doing(hub) == "ended")
        await hub.set(STRIP, "z1", "fire", 100)
        c.check("asked for again, it needn't wait", await until(lambda: doing(hub) == "following"))
        n = len(strip.frames)
        await until(lambda: len(strip.frames) > n + 2)
        await hub.forget(STRIP)
        c.check("following nothing puts the strip back", strip.log[-1] == "restore" and doing(hub) == "off" and not hub.cfg)

        await hub.set(STRIP, "z1", "fire", 0)
        await until(lambda: doing(hub) == "following" and hub.followers[STRIP].sent > 2)
        strip.dead = True
        c.check("a silent strip is reported", await until(lambda: "isn't answering" in (hub.status(STRIP).get("problem") or "")))
        strip.dead, n = False, len(strip.frames)
        c.check("and picked up again", await until(lambda: len(strip.frames) > n + 2) and hub.status(STRIP)["problem"] is None)
        e._source = Source(np.zeros(30 * HZ, dtype=np.float32))
        await asyncio.sleep(0.2)
        n = len(strip.frames)
        await asyncio.sleep(10 * SCALE)
        c.check("silence sends next to nothing", len(strip.frames) - n <= 14, len(strip.frames) - n)
        await hub.close()


async def _on_the_beat(c: Checker) -> None:
    c.section("on the beat, in real time")
    with tempfile.TemporaryDirectory() as tmp:
        strip, e, took = Strip(), Engine(), 0.035
        at, plain = [], strip.send

        async def send(command, data, ack=False):
            await asyncio.sleep(took)
            if command == S.CMD_FRAME:
                at.append((time.monotonic(), max(_levels(data))))
            await plain(command, data, ack)
        strip.send = send
        hub, _, _ = _hub(tmp, strip, e)
        hub.scale = 1.0
        e.play()
        await hub.open()
        await hub.set(STRIP, "z1", "party", 0, "pulse")
        await until(lambda: at)
        await asyncio.sleep(6)
        c.check("at most fifteen a second", len(at) <= (at[-1][0] - at[0][0]) * M.RATE + 2, len(at))
        # Half faded in, against the beat then coming out of the speakers.
        late = [((t + 0.5 / M.RATE - e._epoch - e._target_lag + 0.25) % 0.5 - 0.25) * 1000
                for (_, a), (t, b) in zip(at, at[1:]) if b > a * 1.4]
        c.check("the light is up within a frame of the beat", len(late) >= 7 and abs(np.median(late)) < 45 and np.max(np.abs(late)) < 90, [round(x) for x in late])
        took, n = 0.2, len(at)
        await asyncio.sleep(1.5)
        c.check("a slow radio gets fewer, not a queue", 4 <= len(at) - n <= 9, len(at) - n)
        await hub.close()


async def _disco(c: Checker) -> None:
    c.section("rays on the beat, in real time")
    if M.EqChain is None:
        return print("  skipped (no zmm_eq wheel)")
    with tempfile.TemporaryDirectory() as tmp:
        strip, e, at, plain = Strip(), Engine(), [], None
        # Two tracks: 120 a minute, then 100 from 24 s.
        e._source = Source(np.concatenate([track(120, 24)[0], track(100, 30, seed=2)[0]]))
        origin = [0.0]
        e._source.item_origin_s = lambda: origin[0]
        plain = strip.send

        async def send(command, data, ack=False):
            await asyncio.sleep(0.035)
            if command == S.CMD_FRAME:
                at.append((time.monotonic(), _levels(data)))
            await plain(command, data, ack)
        strip.send = send
        hub, _, _ = _hub(tmp, strip, e)
        hub.scale = 1.0
        e.play()                                    # 4 s in: 10 s gone, 6 s behind
        await hub.open()
        await hub.set(STRIP, "z1", "party", 0, "disco", {"pace": "1", "beats": 0, "patterns": ["swap"]})
        c.check("the beat is found at once in what was already played", await until(lambda: hub.status(STRIP).get("bpm") == 120))
        await asyncio.sleep(0.5)
        n = len(at)
        await asyncio.sleep(5)
        heard = lambda t: t - e._epoch - e._target_lag
        lit = [(heard(t) + 0.5 / M.RATE, tuple(i for i, l in enumerate(ls) if l > 0.2 * max(ls))) for t, ls in at[n:]]
        moved = [b[0] for a, b in zip(lit, lit[1:]) if a[1] != b[1] and b[0] < 8]
        late = [((t + 0.25) % 0.5 - 0.25) * 1000 for t in moved]
        # How many fit before the skip depends on how busy the machine is; when they come doesn't.
        c.check("rays change place on the beat", len(late) >= 3 and max(map(abs, late)) < 75, [round(x) for x in late])
        c.check("at most fifteen frames a second", len(at) <= (at[-1][0] - at[0][0]) * M.RATE + 2)
        hub.dj(STRIP, {"mode": "cue"})
        await until(lambda: 0.1 < hub.status(STRIP)["bar"] % 4 < 1.5)
        hub.dj(STRIP, {"cue": {"pattern": "sweep", "preset": "ocean"}, "brightness": 80})
        s = hub.status(STRIP)["dj"]
        c.check("cued, and waiting", s["cued"] == {"pattern": "sweep", "preset": "ocean"} and s["preset"] == "party" and s["brightness"] == 80, s)
        dropped = await until(lambda: hub.status(STRIP)["dj"]["preset"] == "ocean", 3)
        c.check("it drops as the bar begins", dropped and min(hub.status(STRIP)["bar"] % 4, 4 - hub.status(STRIP)["bar"] % 4) < 0.35, hub.status(STRIP)["bar"])
        live = hub.dj_live(STRIP)
        c.check("a live picture: each zone's brightness and colour", len(live["lit"]) == 7 and all(0 <= l <= 1 and len(h) == 7 and h[0] == "#" for l, h in live["lit"])
                and any(l > 0.3 for l, _ in live["lit"]) and live["dj"]["mode"] == "cue", live)
        hub.dj(STRIP, {"cue": {"pattern": "swap"}})
        hub.dj(STRIP, {"cancel": True})
        c.check("cancelled", not hub.status(STRIP)["dj"]["cued"])
        bpm = hub.status(STRIP)["bpm"]
        c.check("taps are answered", hub.dj(STRIP, {"tap": True}) == {} and hub.dj(STRIP, {"tap": True, "taps": [-60 / bpm * k for k in (3, 2, 1, 0)]}) == {"tapped": "matched"})
        hub.dj(STRIP, {"blackout": True})
        n = len(at)
        c.check("blackout, at once", await until(lambda: len(at) > n + 1 and max(at[-1][1]) <= 1, 1), at[-1])
        hub.dj(STRIP, {"leave": True})
        c.check("left: the strip's own show again, lit", await until(lambda: max(at[-1][1]) > 100 and hub.followers[STRIP].desk.preset == "party", 2) and hub.status(STRIP)["dj"] is None)
        try:
            hub.dj(STRIP, {"next": True})
            c.check("controls need DJ mode open", False)
        except ValueError:
            c.check("controls need DJ mode open", True)
        hub.correct(STRIP, 0.5)
        c.check("corrected to half", hub.status(STRIP)["bpm"] == 60)
        for bad in (0.5 / 2, 3):
            try:
                hub.correct(STRIP, bad)
                c.check(f"times {bad} refused", False)
            except ValueError:
                c.check(f"times {bad} refused", True)
        # On to the last seconds of the first track; the second is served before it is heard.
        origin[0] = 24.0
        e._epoch -= 22.5 - heard(time.monotonic())
        c.check("the next track is measured afresh, uncorrected", await until(lambda: hub.status(STRIP).get("bpm") == 100, 12))
        await hub.set(STRIP, "z1", "party", 0, "pulse")
        c.check("Pulse doesn't listen for a beat", await until(lambda: hub._listening is None) and "bpm" not in hub.status(STRIP))
        await hub.set(STRIP, "z1", "party", 0, "disco")
        await until(lambda: hub._listening is not None)
        e.stop()
        c.check("nor does anything once the zone stops", await until(lambda: hub._listening is None))
        await hub.close()


async def _turns(c: Checker) -> None:
    c.section("TV, then music, then a preset")
    with tempfile.TemporaryDirectory() as tmp:
        strip, e = Strip(), Engine()
        hub, presets, _ = _hub(tmp, strip, e)
        await hub.open()

        class Tv:
            n = 0

            def latest(self, after):
                self.n += 1
                return self.n, [(i, 1.0, 0.3, 0.3) for i in range(7)]
        tv = B.Sender(Tv(), lambda: strip, lambda: _ping, scale=SCALE, turn=lambda: M.tv_turn(STRIP))
        white = S.pack_xy(0.3, 0.3)
        on_tv = lambda f: all(f[10 + 7 * i:13 + 7 * i] == white for i in range(7))
        preset = lambda f: struct.unpack_from("<H", f, 4)[0] == P.FADE
        music = lambda f: not on_tv(f) and not preset(f)
        await hub.set(STRIP, "z1", "party", 0)
        await presets.start(STRIP, "ocean", True, "slow")
        await until(lambda: len(strip.frames) > 3)
        e.play()
        c.check("music takes over from a preset", await until(lambda: music(strip.frames[-1])) and presets.status(STRIP)["waiting"] == "music")
        n = len(strip.frames)
        await asyncio.sleep(0.2)
        c.check("alone", all(map(music, strip.frames[n:])))
        tv.streaming.set()
        c.check("the TV takes over from the music", await until(lambda: on_tv(strip.frames[-1])) and doing(hub) == "tv")
        n = len(strip.frames)
        await asyncio.sleep(0.2)
        c.check("alone", all(map(on_tv, strip.frames[n:])))
        tv.streaming.clear()
        c.check("the music comes back", await until(lambda: music(strip.frames[-1])) and doing(hub) == "following")
        e.stop()
        c.check("then the preset", await until(lambda: preset(strip.frames[-1])) and not presets.status(STRIP)["waiting"])
        c.check("with the strip never put back in between", "restore" not in strip.log and strip.log.count("capture") == 1, strip.log)
        await presets.stop(STRIP)
        c.check("stopped, it is as it was before them all", strip.restored[-1] == BEFORE)

        e.play()
        await until(lambda: music(strip.frames[-1]))
        tv.streaming.set()
        await until(lambda: on_tv(strip.frames[-1]))
        e.stop()
        await asyncio.sleep(0.2)
        c.check("the zone stops during the TV: the TV goes on", on_tv(strip.frames[-1]) and strip.log.count("restore") == 1)
        tv.streaming.clear()
        c.check("and the strip is as it was at the end", await until(lambda: strip.log.count("restore") == 2) and strip.restored[-1] == BEFORE)
        tv.streaming.set()
        await until(lambda: on_tv(strip.frames[-1]))
        e.play()
        await asyncio.sleep(0.2)
        c.check("the zone starts during the TV: the TV goes on", on_tv(strip.frames[-1]) and doing(hub) == "tv")
        tv.streaming.clear()
        c.check("and the music follows it", await until(lambda: music(strip.frames[-1])))
        try:
            await presets.start(STRIP, "fire", True, "slow")
            c.check("no preset starts over the music", False)
        except ValueError as err:
            c.check("no preset starts over the music", "following the music" in str(err))
        n, restores = len(strip.frames), strip.log.count("restore")
        tv.streaming.set()
        await until(lambda: on_tv(strip.frames[-1]))
        await M.before_command(STRIP, "off")
        tv.streaming.clear()
        c.check("switched off during the TV: not followed after", await until(lambda: strip.log.count("restore") == restores + 1) and doing(hub) == "ended")
        await tv.close()
        await hub.close()
        M.set_hue_music(None)
        async with M.tv_turn(STRIP) as turn:
            c.check("TV sync works without music sync", turn.before is None and not turn.returns())


async def _restarts(c: Checker) -> None:
    c.section("restarts")
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp) / "hue_music.json"
        strip, e = Strip(), Engine()
        hub, _, _ = _hub(tmp, strip, e)
        await hub.open()
        await hub.set(STRIP, "z1", "sunset", -50)
        e.play()
        await until(lambda: len(strip.frames) > 3)
        c.check("how the strip was is on disk while it follows", json.loads(file.read_text())[STRIP]["before"] == BEFORE)
        killed = file.read_text()
        old = json.loads(killed)
        for k in ("look", "pace", "beats", "patterns", "shuffle"):
            old[STRIP].pop(k)
        killed = json.dumps(old)                    # as saved before there were looks
        await hub.close()
        c.check("ZMM closing puts the strip back", strip.log[-1] == "restore" and not json.loads(file.read_text())[STRIP].get("before"))
        hub, _, _ = _hub(tmp, strip, e)
        n = len(strip.frames)
        await hub.open()
        s = hub.status(STRIP)
        c.check("the choice comes back", (s["zone"], s["preset"], s["offset_ms"]) == ("z1", "sunset", -50))
        c.check("and following with it", await until(lambda: len(strip.frames) > n + 2))
        await M.before_command(STRIP, "off")
        await hub.close()
        hub, _, _ = _hub(tmp, strip, e)
        n = len(strip.frames)
        e.play()
        await hub.open()
        await asyncio.sleep(0.2)
        c.check("a strip switched off stays off when the zone resumes after a restart", len(strip.frames) == n and doing(hub) == "ended")
        e.stop()
        await asyncio.sleep(0.1)
        e.play()
        c.check("until the zone next starts", await until(lambda: len(strip.frames) > n + 2))
        await hub.close()
        e.stop()
        file.write_text(killed)
        restores = strip.log.count("restore")
        saved, M.LEFTOVER_S = M.LEFTOVER_S, 2.0
        hub, _, _ = _hub(tmp, strip, e)
        await hub.open()
        s = hub.status(STRIP)
        c.check("a strip set up before there were shows keeps its choices", (s["zone"], s["look"], s["preset"], s["offset_ms"], s["pace"], s["beats"]) == ("z1", "disco", "sunset", -50, "auto", 4), s)
        c.check("killed while following: put back once ZMM is up", await until(lambda: strip.log.count("restore") == restores + 1) and strip.restored[-1] == BEFORE)
        M.LEFTOVER_S = saved
        await hub.close()
    M.set_hue_music(None)
    P.set_hue_presets(None)


async def _routes(c: Checker) -> None:
    c.section("over the API")
    try:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
    except ImportError:
        return print("  skipped (no FastAPI)")
    from routes.hue_music_routes import register_hue_music_routes
    with tempfile.TemporaryDirectory() as tmp:
        hub, _, _ = _hub(tmp, Strip(), Engine())
        app = FastAPI()
        register_hue_music_routes(app, lambda: hub)
        api, at = TestClient(app), f"/api/device/{STRIP}/music"
        c.check("off at first, with zones and colours to choose", (r := api.get(at).json())["doing"] == "off" and len(r["zones"]) == 2 and len(r["presets"]) == 9)
        c.check("chosen", api.put(at, json={"zone": "z2", "preset": "fire", "offset_ms": 25}).json()["offset_ms"] == 25)
        c.check("nonsense refused", {api.put(at, json=b).status_code for b in ({}, {"zone": "z1"}, {"zone": "z1", "preset": "fire", "offset_ms": "x"})} == {400})
        c.check("disco unless told otherwise", api.get(at).json()["look"] == "disco" and api.put(at, json={"zone": "z1", "preset": "fire", "look": "pulse"}).json()["look"] == "pulse")
        r = api.put(at, json={"zone": "z1", "preset": "fire", "beats": 8, "patterns": ["sweep", "swap"], "pace": "2", "shuffle": True}).json()
        c.check("a show of one's own", (r["beats"], r["patterns"], r["pace"], r["shuffle"]) == (8, ["sweep", "swap"], "2", True))
        c.check("kept by a change of something else", api.put(at, json={"zone": "z1", "preset": "ocean"}).json()["patterns"] == ["sweep", "swap"])
        c.check("nonsense refused there too", {api.put(at, json={"zone": "z1", "preset": "fire", **b}).status_code for b in ({"beats": 5}, {"patterns": []}, {"patterns": 3}, {"pace": 1}, {"beats": [4]})} == {400})
        mine = api.put(at + "/sets", json={"name": "Mine", "colours": ["#ff0000", "#0000ff"]}).json()
        c.check("a colour set, there to choose", mine["presets"][-1] == {"id": mine["saved"], "name": "Mine", "colours": ["#ff0000", "#0000ff"], "own": True})
        api.put(at, json={"zone": "z1", "preset": mine["saved"]})
        friday = api.put(at + "/shows", json={"name": "Friday"}).json()
        c.check("a show saved as it is now, and known to be the one playing", friday["show"] == friday["saved"] and friday["shows"][0]["preset"] == mine["saved"])
        c.check("colours in use can't go", api.delete(f"{at}/sets/{mine['saved']}").status_code == 400)
        api.put(at, json={"zone": "z1", "preset": "fire", "beats": 1, "pace": "glide"})
        back = api.put(at, json={"zone": "z1", "show": friday["saved"]}).json()
        c.check("the show back in one press", (back["preset"], back["beats"], back["pace"]) == (mine["saved"], 8, "2"))
        api.put(at, json={"zone": "z1", "preset": "fire"})
        c.check("both deleted", not api.delete(f"{at}/shows/{friday['saved']}").json()["shows"] and len(api.delete(f"{at}/sets/{mine['saved']}").json()["presets"]) == 9)
        c.check("no such thing", api.put(at + "/nope", json={}).status_code == 404 and api.delete(at + "/nope/x").status_code == 404)
        c.check("no DJ without music", api.post(at + "/dj", json={"mode": "cue"}).status_code == 400 and api.get(at + "/dj").json()["dj"] is None and api.get(at + "/dj/live").json() == {"bpm": None, "bar": None, "dj": None})
        c.check("no beat, nothing to correct", api.post(at + "/tempo", json={"times": 2}).status_code == 400)
        c.check("and dropped", api.delete(at).json()["zone"] is None)
    M.set_hue_music(None)
    P.set_hue_presets(None)


def run() -> Checker:
    c = Checker("hue_music")
    _effect(c)
    for part in (_timing, _following, _on_the_beat, _disco, _turns, _restarts, _routes):
        asyncio.run(part(c))
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

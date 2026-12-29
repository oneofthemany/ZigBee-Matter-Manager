"""
Hue gradient strips following the music of an OpenZone zone (docs/hue-sync.md, "Following music").

The engine only copies the sound being heard, on its own loop (open-zone.md A.1); it is measured
here, so the speakers' loop does no analysis. Two looks: Disco, rays that change place on the beat
(beat_tracker), and Pulse, which it falls back on while no beat is known. One sender owns a strip at a time: TV sync, then the
music, then a preset.
"""

import asyncio
import contextlib
import json
import logging
import math
import os
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from modules import hue_presets, hue_stream
from modules.beat_tracker import SPAN_S, Beat, BeatTracker, EqChain

logger = logging.getLogger("hue_music")

RATE = 15                                  # frames a second, as TV sync
FADE = int(65536 / RATE / 2.56)
WATCH_S = 0.5                              # how soon a zone starting or stopping is noticed
REST_S = 2.0
FAILS_BEFORE_REST = 5
CHECK_EVERY_S = 10.0
ZONES_EVERY_S = 60.0                       # a strip that lost power forgets its zones, and may not say so
PING_EVERY_S = 10.0
SAME_FRAME_S = 1.0                         # an unchanged frame is only repeated this often
MAX_OFFSET_MS = 500
RESUME_S = 600.0                           # a zone back within this of ZMM starting is the same playing (media resume_max_age_s)
LEFTOVER_S = 60.0
HEAR_TIMEOUT_S = 0.2                       # a stalled engine leaves the strip calm, not stuck

WINDOW = 2048
BASS_HZ = (40, 150)
SILENT = 0.003                             # -50 dBFS
TOP_FALL_S = 30.0                          # loudness is judged against this much music, so quiet passages stay calm
BEAT_AVERAGE_S = 1.0
FLOOR = 0.25                               # never dark between beats
RISE_GAP_S = 0.35                          # between rises in brightness: under three flashes a second
SMALL_RISE, SMALL_RISE_GAP_S = 0.12, 1.0   # a small one must not use up the beat's turn
FALL_S = 0.4
LAP_CALM_S, LAP_LOUD_S = 60.0, 7.0         # once round the strip; the presets' slowest and fastest

LOOKS = ("disco", "pulse")
PATTERN_BEATS = 16
GAP = 0.04                                 # nearly dark, between rays
RISE = 0.1                                 # of full brightness: a smaller one is no flash
RAYS_BPM = 180.0                           # above it, rays change every second beat
SLOWEST_BPM, FASTEST_BPM = 30.0, 240.0
LISTEN_S = 0.25


class Effect:
    """Sound in, brightness and position along the palette out."""

    def __init__(self, rate: int):
        self._win = np.hanning(WINDOW).astype(np.float32)
        lo, hi = (int(round(f * WINDOW / rate)) for f in BASS_HZ)
        self._bass = slice(lo, hi + 1)
        self._top_bass = self._top_all = SILENT * 4
        self._average = self._energy = 0.0
        self._t = 0.0
        self._rose = -math.inf
        self.silent = True
        self.level, self.at = FLOOR, 0.0

    def step(self, sound: Optional[np.ndarray], dt: float) -> None:
        """sound: WINDOW mono samples, or None when nothing is heard yet."""
        self._t += dt
        loud = float(np.sqrt(np.mean(sound * sound))) if sound is not None else 0.0
        self.silent = loud < SILENT
        if self.silent:
            self._energy = self._average = 0.0
            return self._towards(FLOOR, dt)
        bass = float(np.sqrt(np.sum(np.abs(np.fft.rfft(sound * self._win)[self._bass]) ** 2))) * 4 / WINDOW
        keep = math.exp(-dt / TOP_FALL_S)
        self._top_bass, self._top_all = max(bass, self._top_bass * keep), max(loud, self._top_all * keep)
        beat, energy = bass / self._top_bass, loud / self._top_all
        hit = min(1.0, max(0.0, beat - self._average) / max(0.2, 1 - self._average))
        self._average += (beat - self._average) * min(1.0, dt / BEAT_AVERAGE_S)
        self._energy += (energy - self._energy) * min(1.0, dt / BEAT_AVERAGE_S)
        self.at += dt * (1 / LAP_CALM_S + self._energy * (1 / LAP_LOUD_S - 1 / LAP_CALM_S))
        self._towards(min(1.0, FLOOR + 0.25 * self._energy + 0.6 * hit * energy), dt)

    def _towards(self, want: float, dt: float) -> None:
        since = self._t - self._rose
        if want > self.level:
            if since >= (RISE_GAP_S if want - self.level > SMALL_RISE else SMALL_RISE_GAP_S):
                self.level, self._rose = want, self._t
        else:
            self.level = max(want, FLOOR, self.level * math.exp(-dt / FALL_S))

    def colours(self, preset: str, zones: int, brightness: float) -> List[tuple]:
        """(level, x, y) for each zone."""
        palette = hue_presets.palette(preset)
        return [(self.level * brightness, *hue_stream.rgb_xy(*hue_presets.along(palette, i / zones - self.at))) for i in range(zones)]


class ZoneSound:
    """What an OpenZone zone is playing. Beside `heard`, plain attributes only: an ordinary call would block on the engine."""

    def __init__(self, zone: Callable[[], Any]):
        from modules.media.sync_source import RATE as rate
        self._zone, self.rate = zone, rate

    def _engine(self):
        z = self._zone()
        return getattr(z, "engine", z)

    def zones(self) -> List[Dict[str, str]]:
        e = self._engine()
        return [{"id": i, "name": g.get("name") or i} for i, g in list(e._groups.items())] if e is not None else []

    def playing(self) -> Optional[Tuple[str, str]]:
        """(zone, session), the session new each time a zone starts."""
        e = self._engine()
        return (e._active_group, e._session_id) if e is not None and e.running and e._active_group else None

    async def heard(self, ahead_s: float) -> Optional[np.ndarray]:
        """The WINDOW samples around what the speakers play ahead_s from now."""
        zone = self._zone()
        if zone is None:
            return None
        try:
            block = await asyncio.wait_for(zone.hearing(ahead_s - WINDOW / 2 / self.rate, WINDOW), HEAR_TIMEOUT_S)
        except Exception as e:          # the zone may be stopping; the strip is not at fault
            logger.debug("[hue_music] nothing heard: %s", e or type(e).__name__)
            return None
        return None if block is None else block.mean(axis=1)

    async def served(self, after: Optional[int]):
        """Up to a second of what follows sample `after`, as OpenZone.served."""
        zone = self._zone()
        return None if zone is None else await asyncio.wait_for(zone.served(after, SPAN_S, self.rate), 2.0)


class Rays:
    """Rays of light, one or two zones wide, that change place on the beat."""

    @staticmethod
    def lit(at: float, zones: int) -> List[Optional[Tuple[float, int]]]:
        """For each zone, how long its ray has been lit, in beats, and which colour it is; None in the gaps.
        No pattern lights a zone twice within two beats."""
        n, into, out = int(at), at % 1, []
        pattern = n // PATTERN_BEATS % 4
        there = n % (2 * zones - 2)
        there = min(there, 2 * zones - 2 - there)
        for i in range(zones):
            ray = None
            if pattern == 0:                            # every other zone, swapping
                ray = (into, i // 2 + n) if i % 2 == n % 2 else None
            elif pattern == 1:                          # bursts from the middle
                away = abs(i - zones // 2)
                since = at % 2 - 0.4 * away
                ray = (since, n // 2 + away) if 0 <= since < 1 else None
            elif pattern == 2:                          # chases
                ray = (into, (i - n) // 3) if (i - n) % 3 == 0 else None
            elif i in (there, zones - 1 - there):       # sweeps from both ends
                ray = (into, n + (i == there))
            out.append(ray)
        return out

    @staticmethod
    def palette(preset: str) -> List[tuple]:
        """The preset's colours without repeats in a row, which would merge two rays."""
        colours = hue_presets.palette(preset)
        return [c for i, c in enumerate(colours) if c != colours[i - 1]]

    @classmethod
    def colours(cls, at: float, zones: int, preset: str, brightness: float) -> List[tuple]:
        """(level, x, y) for each zone."""
        palette, out = cls.palette(preset), []
        for ray in cls.lit(at, zones):
            since, colour = ray or (0, 0)
            level = (1 - 0.6 * min(1, since)) if ray else GAP
            out.append((level * brightness, *hue_stream.rgb_xy(*palette[colour % len(palette)])))
        return out


class Calm:
    """Holds back any zone that would flash more than three times a second, whatever asks for it."""

    def __init__(self):
        self._last: Dict[int, float] = {}
        self._rose: Dict[int, float] = {}

    def hold(self, zones: List[tuple], now: float) -> List[tuple]:
        out = []
        for i, (level, x, y) in enumerate(zones):
            last = self._last.get(i, level)
            if level - last >= RISE:
                if now - self._rose.get(i, -math.inf) < RISE_GAP_S:
                    level = last
                else:
                    self._rose[i] = now
            self._last[i] = level
            out.append((level, x, y))
        return out


class Listening:
    """The beat of what a zone plays: a tracker for each track, kept ahead of what is heard."""

    def __init__(self, sound: "ZoneSound", session: Tuple[str, str]):
        self.sound, self.session = sound, session
        self._trackers: List[BeatTracker] = []
        self._next: Optional[int] = None                # the first sample not yet taken
        self._starts: List[int] = []                    # where tracks begin, those still ahead included
        self._heard: Optional[Tuple[float, int]] = None
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            more = False
            try:
                more = await self._take()
            except Exception as e:                      # the zone may be stopping
                logger.debug("[hue_music] not listening: %s", e or type(e).__name__)
            await asyncio.sleep(0 if more else LISTEN_S)

    async def _take(self) -> bool:
        got = await self.sound.served(self._next)
        if got is None:
            return False
        first, block, heard, begins = got
        self._heard = (time.monotonic(), heard)
        if begins is not None and begins not in self._starts:
            # A skip replaces whatever was to come next.
            self._starts = [s for s in self._starts if s < begins][-4:] + [begins]
        if block is None:
            return False
        end = first + len(block)
        cuts = [first, *(s for s in self._starts if first < s < end), end]
        if not self._trackers or first != self._next or first in self._starts:
            self._trackers = self._trackers[-2:] + [BeatTracker(self.sound.rate, first)]
        for a, b in zip(cuts, cuts[1:]):
            if a != first:
                self._trackers = self._trackers[-2:] + [BeatTracker(self.sound.rate, a)]
            await asyncio.to_thread(self._trackers[-1].feed, block[a - first:b - first].mean(axis=1))
        self._next = end
        return len(block) >= self.sound.rate

    def _track(self, ahead_s: float = 0.0):
        if self._heard is None:
            return None, 0.0
        at, heard = self._heard
        sample = heard + (time.monotonic() - at + ahead_s) * self.sound.rate
        return next((t for t in reversed(self._trackers) if t.start <= sample), None), sample

    def beat(self, ahead_s: float = 0.0) -> Optional[Beat]:
        """The beat the speakers play ahead_s from now, corrected if the user has."""
        tracker, sample = self._track(ahead_s)
        beat = tracker.at(sample) if tracker else None
        return beat and Beat(beat.at * tracker.times, beat.bpm * tracker.times)

    def correct(self, times: float) -> None:
        """Count this track's beat at half or double."""
        tracker, beat = self._track()[0], self.beat()
        if beat is None:
            raise ValueError("No beat has been found yet")
        if times not in (0.5, 2) or not SLOWEST_BPM <= beat.bpm * times <= FASTEST_BPM:
            raise ValueError("The beat can't be counted that way")
        tracker.times *= times


class Turn:
    """TV sync's turn when it displaces the music: the music puts the strip back."""

    def __init__(self, follower: "Follower"):
        self._follower, self.before = follower, follower.before

    def returns(self) -> bool:
        return not self._follower.task.done()


class Follower:
    """One strip following one playing of its zone."""

    def __init__(self, hub: "HueMusic", ieee: str, session: Tuple[str, str], before: Optional[Dict[str, Any]]):
        self.hub, self.ieee, self.session, self.before = hub, ieee, session, before
        self.brightness: Optional[float] = None
        self.sent = self.failed = 0
        self.problem: Optional[str] = None
        self.times: deque = deque(maxlen=200)
        self.pings: deque = deque(maxlen=200)
        self.dismissed = self.put_back = False
        self.tv, self.quiet, self.nudge = False, asyncio.Event(), asyncio.Event()
        self._counter = 0
        self.effect, self.calm = Effect(hub.sound.rate), Calm()
        self.task = asyncio.create_task(self._run())

    def over(self) -> bool:
        return self.dismissed or self.hub.session != self.session or self.hub.cfg.get(self.ieee, {}).get("zone") != self.session[0]

    def wake(self) -> None:
        self.nudge.set()

    async def _rest(self, seconds: float) -> None:
        self.nudge.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.nudge.wait(), seconds * self.hub.scale)

    async def _run(self) -> None:
        async with hue_presets.turn(self.ieee, "music") as turn:
            self.before = self.before or turn.before
            pinger = asyncio.create_task(self._measure())
            try:
                while not self.over() or self.tv:
                    if self.tv:
                        self.quiet.set()
                        await self._rest(CHECK_EVERY_S)
                        continue
                    self.quiet.clear()
                    try:
                        radio = self.hub.radio(self.ieee)
                        await self.capture(radio)
                        await self._frames(radio, await radio.zones())
                    except Exception as e:      # the strip may be back at any time
                        problem = f"The strip isn't answering: {e or type(e).__name__}"
                        if problem != self.problem:
                            logger.info("[hue_music] %s", problem)
                        self.problem = problem
                        if not self.over() and not self.tv:
                            await self._rest(REST_S)
            finally:
                pinger.cancel()
                await asyncio.shield(self._leave(turn))
                self.quiet.set()

    async def capture(self, radio) -> None:
        if self.before is not None:
            return
        self.before = await radio.capture()
        self.hub.remember(self.ieee, self.before)
        if not self.before["on_off"]:
            await self.hub.switch_on(self.ieee)     # by the ordinary way, so ZMM shows the strip on

    async def _leave(self, turn) -> None:
        self._counter += 1
        end = hue_stream.stop(self._counter)
        try:
            if self.before is not None:
                radio = self.hub.radio(self.ieee)
                if turn.returns() or self.dismissed and not self.put_back:
                    await radio.send(hue_stream.CMD_STOP, end, ack=True)
                else:
                    await radio.restore(self.before, end)
        except Exception as e:
            logger.warning("[hue_music] leaving the strip: %s", e)
        self.hub.remember(self.ieee, None)

    async def _measure(self) -> None:
        ping = None
        while True:
            await asyncio.sleep(PING_EVERY_S * self.hub.scale)
            with contextlib.suppress(Exception):       # nothing to ask, or no answer: neither is a time
                ping = ping or self.hub.ping(self.ieee)
                took = await ping() * 1000
                if not self.tv:
                    self.pings.append(took)

    async def _frames(self, radio, addresses: List[int]) -> None:
        """Until over or the TV's turn; raises when the strip stops taking frames."""
        scale, clock = self.hub.scale, time.monotonic
        self.problem, row, was_on, last, shown = None, 0, False, None, 0.0
        checked = mapped = before = clock()
        if self.brightness is None:
            self.brightness = max(0.01, min(1.0, (self.before.get("current_level") or 254) / 254))
        while not self.over() and not self.tv:
            start = clock()
            known = self.hub.is_on(self.ieee)
            if was_on and known is False:
                return self.dismiss()
            was_on = was_on or known is True
            cfg = self.hub.cfg[self.ieee]
            # A colour is seen once it has been sent and is half faded in.
            ahead = (self._typical_ms() + 500 / RATE - cfg["offset_ms"]) / 1000
            self.effect.step(await self.hub.sound.heard(ahead), (start - before) / scale)
            before = start
            lit, wait = None, scale / RATE
            beat = self.hub.listen(self.session).beat(ahead) if cfg["look"] == "disco" else None
            if beat is not None and not self.effect.silent:
                at, bpm = (beat.at / 2, beat.bpm / 2) if beat.bpm > RAYS_BPM else beat
                lit = Rays.colours(at, len(addresses), cfg["preset"], self.brightness)
                # The next frame waits for the beat when it is nearly due, so the rays change on it.
                left = (1 - at % 1) * 60 / bpm
                wait = left + 0.002 if wait <= left < 2 * wait else wait
            lit = self.calm.hold(lit or self.effect.colours(cfg["preset"], len(addresses), self.brightness), clock())
            zones = [(a, *z) for a, z in zip(addresses, lit)]
            if zones != last or start - shown >= SAME_FRAME_S * scale:
                self._counter += 1
                began = clock()
                try:
                    async with asyncio.timeout(hue_stream.SEND_TIMEOUT_S):
                        await radio.send(hue_stream.CMD_FRAME, hue_stream.frame(self._counter, zones, FADE))
                    self.times.append((clock() - began) * 1000)
                    self.sent, row, last, shown = self.sent + 1, 0, zones, start
                except Exception:
                    self.failed, row = self.failed + 1, row + 1
                    if row >= FAILS_BEFORE_REST:
                        raise
            if start - checked >= CHECK_EVERY_S * scale:
                if not await radio.is_on():
                    return self.dismiss()
                checked = clock()
            if start - mapped >= ZONES_EVERY_S * scale:
                await radio.send(hue_stream.CMD_ZONES, hue_stream.zone_map(addresses), ack=True)
                mapped = clock()
            await asyncio.sleep(max(0.005, start + wait - clock()))

    def _typical_ms(self) -> float:
        return sorted(self.times)[len(self.times) // 2] if self.times else 35.0

    def dismiss(self) -> None:
        """The strip was given something else to do: not again until the zone next starts."""
        self.dismissed, self.put_back = True, self.tv
        self.hub.dismiss(self.ieee, self.session)
        self.wake()


class HueMusic:
    def __init__(self, service: Callable[[], Any], sound: Any, data_dir: Optional[str] = None, scale: float = 1.0,
                 radio: Optional[Callable[[str], Any]] = None, ping: Optional[Callable[[str], Any]] = None):
        self._service, self.sound, self.scale = service, sound, scale
        self.radio = radio or (lambda ieee: hue_stream.StripRadio(self._service(), ieee))
        self.ping = ping or (lambda ieee: hue_stream.ordinary_ping(self._service(), ieee))
        self._file = Path(data_dir or os.environ.get("ZMM_DATA_DIR", "./data")) / "hue_music.json"
        self.cfg: Dict[str, Dict[str, Any]] = {}       # strip -> zone, look, preset, offset_ms; ended; before
        self.followers: Dict[str, Follower] = {}
        self.session: Optional[Tuple[str, str]] = None
        self._dismissed: Dict[str, Any] = {}           # strip -> the session it was dismissed from
        self._left: Dict[str, Dict[str, Any]] = {}     # strips ZMM didn't get to put back
        self._tv: set = set()
        self._listening: Optional[Listening] = None
        self._opened = 0.0
        self._task: Optional[asyncio.Task] = None

    def _save(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg, indent=2))
        os.replace(tmp, self._file)

    def remember(self, ieee: str, before: Optional[Dict[str, Any]]) -> None:
        """How the strip was, in case ZMM is killed while it follows."""
        cfg = self.cfg.get(ieee)
        if cfg is not None and cfg.get("before") != before:
            cfg["before"] = before
            self._save()

    def is_on(self, ieee: str):
        dev = (getattr(self._service(), "devices", None) or {}).get(ieee)
        return (getattr(dev, "state", None) or {}).get("on")

    async def switch_on(self, ieee: str) -> None:
        await self._service().devices[ieee].send_command("on")

    async def open(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            for ieee, c in json.loads(self._file.read_text()).items():
                if c.get("zone") and c.get("preset") in hue_presets.PRESETS:
                    self.cfg[ieee] = {"offset_ms": 0, "look": LOOKS[0], **c}
        self._dismissed = {i: None for i, c in self.cfg.items() if c.get("ended")}
        self._left = {i: c["before"] for i, c in self.cfg.items() if c.get("before")}
        self._opened = time.monotonic()
        self._task = asyncio.create_task(self._watch())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        self.session = None
        await self._settle(list(self.followers.values()))
        self._stop_listening()

    def listen(self, session: Tuple[str, str]) -> Listening:
        """The beat of this playing of the zone, found only while a strip shows it."""
        if self._listening is None or self._listening.session != session:
            self._stop_listening()
            self._listening = Listening(self.sound, session)
        return self._listening

    def _stop_listening(self) -> None:
        if self._listening is not None:
            self._listening.task.cancel()
            self._listening = None

    async def _settle(self, followers: List[Follower]) -> None:
        for f in followers:
            f.wake()
        await asyncio.gather(*(f.task for f in followers), return_exceptions=True)

    async def _watch(self) -> None:
        while True:
            try:
                await self._look()
            except Exception as e:
                logger.warning("[hue_music] %s", e)
            await asyncio.sleep(WATCH_S * self.scale)

    async def _look(self) -> None:
        now = self.sound.playing()
        if now != self.session:
            self.session = now
            for f in self.followers.values():
                f.wake()
        if not any(self.cfg.get(i, {}).get("look") == "disco" and not f.tv and not f.over() for i, f in self.followers.items()):
            self._stop_listening()
        since = (time.monotonic() - self._opened) / self.scale
        for ieee, cfg in list(self.cfg.items()):
            if ieee in self.followers or ieee in self._tv:
                continue
            if now is None or now[0] != cfg["zone"]:
                if ieee in self._left and since > LEFTOVER_S:
                    await self.radio(ieee).restore(self._left.pop(ieee), hue_stream.stop(1))
                    self.remember(ieee, None)
                continue
            if ieee in self._dismissed:
                if self._dismissed[ieee] is None and since < RESUME_S:
                    self._dismissed[ieee] = now
                if self._dismissed[ieee] == now:
                    continue
                self._forgive(ieee)
            if not hue_stream.test_status()["running"]:
                self._follow(ieee, now)

    def _follow(self, ieee: str, session: Tuple[str, str]) -> None:
        f = self.followers[ieee] = Follower(self, ieee, session, self._left.pop(ieee, None))

        def done(task: asyncio.Task) -> None:
            if self.followers.get(ieee) is f:
                del self.followers[ieee]
            if not task.cancelled() and task.exception():
                logger.warning("[hue_music] %s", task.exception())
        f.task.add_done_callback(done)

    def dismiss(self, ieee: str, session: Tuple[str, str]) -> None:
        self._dismissed[ieee] = session
        if ieee in self.cfg:
            self.cfg[ieee]["ended"] = True
            self._save()

    def _forgive(self, ieee: str) -> None:
        self._dismissed.pop(ieee, None)
        if self.cfg.get(ieee, {}).pop("ended", None):
            self._save()

    def status(self, ieee: str) -> Dict[str, Any]:
        cfg, f = self.cfg.get(ieee), self.followers.get(ieee)
        doing = ("off" if cfg is None else "tv" if f and f.tv or ieee in self._tv else "following" if f
                 else "ended" if self.session and self.session[0] == cfg["zone"] and ieee in self._dismissed else "waiting")
        out = {"zones": self.sound.zones(), "doing": doing, "max_offset_ms": MAX_OFFSET_MS,
               "presets": [{"id": k, "name": v["name"], "colours": v["colours"]} for k, v in hue_presets.PRESETS.items()],
               **{k: (cfg or {}).get(k) for k in ("zone", "look", "preset", "offset_ms")}}
        if doing == "following" and cfg["look"] == "disco":
            beat = self._listening.beat() if self._listening else None
            out.update(bpm=beat and round(beat.bpm), finds_beat=EqChain is not None)
        if f:
            out.update(problem=f.problem, sent=f.sent, failed=f.failed, send=hue_stream.spread(list(f.times)),
                       others=hue_stream.spread(list(f.pings)))
        return out

    async def set(self, ieee: str, zone: str, preset: str, offset_ms: int, look: str = LOOKS[0]) -> None:
        self.radio(ieee)                # raises for anything but a strip
        if zone not in {z["id"] for z in self.sound.zones()}:
            raise ValueError("No such zone")
        if preset not in hue_presets.PRESETS or abs(offset_ms) > MAX_OFFSET_MS or look not in LOOKS:
            raise ValueError("No such look, colours or timing")
        self.cfg[ieee] = {**self.cfg.get(ieee, {}), "zone": zone, "look": look, "preset": preset, "offset_ms": offset_ms}
        self._save()
        self._forgive(ieee)             # asked for now, so it needn't wait for the zone's next start
        if ieee in self.followers:
            self.followers[ieee].wake()

    def correct(self, ieee: str, times: float) -> None:
        """Count the beat of the track being heard at half or double, until it ends."""
        if self.status(ieee).get("bpm") is None:
            raise ValueError("No beat has been found yet")
        self._listening.correct(times)

    async def forget(self, ieee: str) -> None:
        """The strip follows nothing, and is as it was. During TV sync, that is done when the TV ends."""
        f = self.followers.get(ieee)
        self.cfg.pop(ieee, None)
        self._dismissed.pop(ieee, None)
        self._save()
        if f:
            f.wake()
            if not f.tv:
                await self._settle([f])

    async def ordinary(self, ieee: str, command: str, value: Any) -> bool:
        """As HuePresets.ordinary, for a strip that is following."""
        f = self.followers.get(ieee)
        if f is None:
            return False
        if command == "brightness" and value:
            f.brightness = max(0.01, min(1.0, float(value) / 100))
            return True
        if command in hue_presets.ENDS or command == "brightness":
            # The waiting preset first, or it would start in between.
            await hue_presets.before_command(ieee, command, value)
            f.dismiss()
            if not f.tv:
                await self._settle([f])
        return False

    @contextlib.asynccontextmanager
    async def tv(self, ieee: str):
        """Around TV sync: the music waits, and comes back if it is still playing."""
        self._tv.add(ieee)
        f = self.followers.get(ieee)
        try:
            if f is None:
                async with hue_presets.turn(ieee, "TV") as turn:
                    yield turn
                return
            f.tv = True
            f.wake()
            try:
                await f.quiet.wait()
                await f.capture(self.radio(ieee))
                yield Turn(f)
            finally:
                f.tv = False
                f.wake()
        finally:
            self._tv.discard(ieee)


_music: Optional[HueMusic] = None


def get_hue_music() -> Optional[HueMusic]:
    return _music


def set_hue_music(m: Optional[HueMusic]) -> None:
    global _music
    _music = m


def tv_turn(ieee: str):
    """An async context for TV sync: whatever it displaces waits for as long as it is held."""
    return _music.tv(ieee) if _music is not None else hue_presets.turn(ieee, "TV")


async def before_command(ieee: str, command: str, value: Any = None) -> bool:
    """Before an ordinary command goes out. True: it was taken, so it needn't be sent."""
    if _music is not None and await _music.ordinary(str(ieee), command, value):
        return True
    return await hue_presets.before_command(ieee, command, value)


async def before_group(ieee: str, command: Dict[str, Any]) -> bool:
    """before_command for a group's command. True: nothing is left to send to this member."""
    if _music is not None and str(ieee) in _music.followers:
        return await hue_presets.group_command(ieee, command, before_command)
    return await hue_presets.before_group(ieee, command)

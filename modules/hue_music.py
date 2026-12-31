"""
Hue gradient strips following the music of an OpenZone zone (docs/hue-sync.md, "Following music").

The engine only copies the sound being heard, on its own loop (open-zone.md A.1); it is measured
here, so the speakers' loop does no analysis. Two looks: Disco, a show of rays on the beat
(light_desk, beat_tracker), and Pulse, which follows the bass. One sender owns a strip at a time:
TV sync, then the music, then a preset.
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

from modules import hue_presets, hue_stream, light_shows
from modules.beat_tracker import SETTLED, SPAN_S, Beat, BeatTracker, EqChain
from modules.light_desk import RISE_GAP_S, Calm, Desk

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
SMALL_RISE, SMALL_RISE_GAP_S = 0.12, 1.0   # a small one must not use up the beat's turn
FALL_S = 0.4
LAP_CALM_S, LAP_LOUD_S = 60.0, 7.0         # once round the strip; the presets' slowest and fastest

LOOKS = ("disco", "pulse")
SLOWEST_BPM, FASTEST_BPM = 30.0, 240.0
LISTEN_S = 0.25
LOUD_S, LOUD_OVER_S, LOUD_KEPT_S = 0.1, 1.5, 90.0      # loudness: measured every, judged over, compared with
QUIET = 0.02                               # never full below this, however quiet the rest
TAPS = 4
TAP_UNEVEN = 0.15                          # of a beat
TAP_NEAR = 0.06                            # a tapped tempo this near the found one means that one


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
        self.loud = 0.0                                 # now, against the loudest of late
        self.level, self.at = FLOOR, 0.0

    def step(self, sound: Optional[np.ndarray], dt: float) -> None:
        """sound: WINDOW mono samples, or None when nothing is heard yet."""
        self._t += dt
        loud = float(np.sqrt(np.mean(sound * sound))) if sound is not None else 0.0
        self.silent = loud < SILENT
        if self.silent:
            self._energy = self._average = self.loud = 0.0
            return self._towards(FLOOR, dt)
        bass = float(np.sqrt(np.sum(np.abs(np.fft.rfft(sound * self._win)[self._bass]) ** 2))) * 4 / WINDOW
        keep = math.exp(-dt / TOP_FALL_S)
        self._top_bass, self._top_all = max(bass, self._top_bass * keep), max(loud, self._top_all * keep)
        beat, energy = bass / self._top_bass, loud / self._top_all
        self.loud = energy
        hit = min(1.0, max(0.0, beat - self._average) / max(0.2, 1 - self._average))
        self._average += (beat - self._average) * min(1.0, dt / BEAT_AVERAGE_S)
        self._energy += (energy - self._energy) * min(1.0, dt / BEAT_AVERAGE_S)
        self.at += dt * (1 / LAP_CALM_S + self._energy * (1 / LAP_LOUD_S - 1 / LAP_CALM_S))
        self._towards(min(1.0, FLOOR + 0.25 * self._energy + 0.6 * hit * energy), dt)

    @property
    def energy(self) -> float:
        return self._energy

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


class Listening:
    """The beat of what a zone plays: a tracker for each track, kept ahead of what is heard."""

    def __init__(self, sound: "ZoneSound", session: Tuple[str, str]):
        self.sound, self.session = sound, session
        self._trackers: List[BeatTracker] = []
        self._next: Optional[int] = None                # the first sample not yet taken
        self._starts: List[int] = []                    # where tracks begin, those still ahead included
        self._heard: Optional[Tuple[float, int]] = None
        self._loud: deque = deque(maxlen=int((LOUD_KEPT_S + 10) / LOUD_S))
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
        self._measure(first, block)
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

    def bar(self, ahead_s: float = 0.0) -> Optional[Tuple[float, float]]:
        """As beat(), counted so that a bar starts at every multiple of four."""
        tracker, sample = self._track(ahead_s)
        beat = tracker.at(sample) if tracker else None
        return beat and ((beat.at - tracker.one) * tracker.times, beat.bpm * tracker.times)

    def _measure(self, first: int, block: np.ndarray) -> None:
        step = int(LOUD_S * self.sound.rate)
        while self._loud and self._loud[-1][0] >= first:        # replaced by a skip
            self._loud.pop()
        mono = block.mean(axis=1)
        for i in range(0, len(mono), step):
            self._loud.append((first + i, float(np.sqrt(np.mean(mono[i:i + step] ** 2)))))

    def full(self, ahead_s: float = 0.0) -> float:
        """How loud the music about to be heard is, against its loudest of late, 0-1. None at all
        until the count is settled: a slow track may at first be taken for one twice as fast."""
        n, tracker = int(LOUD_OVER_S / LOUD_S), self._track(ahead_s)[0]
        if tracker is None or not (tracker.corrected or tracker.settled >= SETTLED) or len(self._loud) < n:
            return 0.0
        at, heard = self._heard
        now = heard + (time.monotonic() - at + ahead_s) * self.sound.rate
        when, loud = np.array(self._loud).T
        means = np.convolve(loud, np.ones(n) / n, "valid")      # each over what follows it
        here = means[min(len(means) - 1, int(np.searchsorted(when, now)))]
        best = means[when[:len(means)] > now - LOUD_KEPT_S * self.sound.rate].max(initial=1e-6)
        return min(1.0, float(here / best)) if here > QUIET else 0.0

    def this_is_one(self) -> None:
        """The beat now heard starts a bar, until the track ends."""
        tracker, sample = self._track()
        beat = tracker.at(sample) if tracker else None
        if beat is None:
            raise ValueError("No beat has been found yet")
        tracker.one, tracker.told = round(beat.at * tracker.times) / tracker.times, True

    def tap(self, taps: List[float]) -> str:
        """taps: seconds, the last one now. "matched" when they only confirm the beat found; otherwise "used":
        the tempo until the track ends, its first tap the start of a bar."""
        if len(taps) < TAPS or not all(map(math.isfinite, taps)) or any(b <= a for a, b in zip(taps, taps[1:])):
            raise ValueError(f"Tap at least {TAPS} times")
        gap, first = np.polyfit(np.arange(len(taps)), np.array(taps) - taps[-1], 1)
        bpm = 60 / max(gap, 1e-3)
        if np.abs(np.array(taps) - taps[-1] - first - gap * np.arange(len(taps))).max() > TAP_UNEVEN * gap:
            raise ValueError("Those taps were uneven. Keep tapping steadily")
        if not SLOWEST_BPM <= bpm <= FASTEST_BPM:
            raise ValueError("That is too slow or too fast to follow")
        tracker, sample = self._track()
        if tracker is None:
            raise ValueError("Nothing is heard yet")
        found = tracker.at(sample) if tracker.tapped is None else None
        for times in (1.0, 0.5, 2.0) if found else ():
            if abs(bpm / (found.bpm * times) - 1) < TAP_NEAR:
                tracker.times, tracker.corrected = times, True      # the found beat keeps better time than a finger
                return "matched"
        tracker.tapped = ((sample - tracker.start) / self.sound.rate + float(first), float(gap))
        tracker.times, tracker.one, tracker.told, tracker.corrected = 1.0, 0.0, True, True
        return "used"

    def correct(self, times: float) -> None:
        """Count this track's beat at half or double."""
        tracker, beat = self._track()[0], self.beat()
        if beat is None:
            raise ValueError("No beat has been found yet")
        if times not in (0.5, 2) or not SLOWEST_BPM <= beat.bpm * times <= FASTEST_BPM:
            raise ValueError("The beat can't be counted that way")
        tracker.times, tracker.corrected = tracker.times * times, True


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
        self.lit: List[tuple] = []                      # what each zone was last sent: brightness, x, y
        self.problem: Optional[str] = None
        self.times: deque = deque(maxlen=200)
        self.pings: deque = deque(maxlen=200)
        self.dismissed = self.put_back = False
        self.tv, self.quiet, self.nudge = False, asyncio.Event(), asyncio.Event()
        self._counter = 0
        self.effect, self.calm, self.desk = Effect(hub.sound.rate), Calm(), Desk()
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
            dt, before = (start - before) / scale, start
            self.effect.step(await self.hub.sound.heard(ahead), dt)
            wait = scale / RATE
            if self.on_desk():
                ears = self.hub.listen(self.session)
                moment = None if self.effect.silent else ears.bar(ahead)
                self.desk.turn({k: cfg[k] for k in light_shows.FIELDS}, moment, lambda: ears.full(ahead), dt)
                lit = self._desk_colours(len(addresses), moment, dt)
                if moment:
                    # The next frame waits for the beat when it is nearly due, so the rays change on it.
                    left = (1 - moment[0] % 1) * 60 / moment[1]
                    wait = left + 0.002 if wait <= left < 2 * wait else wait
            else:
                lit = self.effect.colours(cfg["preset"], len(addresses), self.brightness)
            lit = self.calm.hold(lit, clock())
            zones = [(a, *z) for a, z in zip(addresses, lit)]
            if zones != last or start - shown >= SAME_FRAME_S * scale:
                self._counter += 1
                began = clock()
                try:
                    async with asyncio.timeout(hue_stream.SEND_TIMEOUT_S):
                        await radio.send(hue_stream.CMD_FRAME, hue_stream.frame(self._counter, zones, FADE))
                    self.times.append((clock() - began) * 1000)
                    self.sent, row, last, shown = self.sent + 1, 0, zones, start
                    self.lit = lit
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

    def on_desk(self) -> bool:
        return self.hub.cfg.get(self.ieee, {}).get("look") == "disco" or self.desk.mode is not None

    def _desk_colours(self, zones: int, moment, dt: float) -> List[tuple]:
        desk = self.desk
        # Without a beat, a pace set by hand still moves with the bass; Auto takes the music for a gentle one.
        gentle = desk.flash < 0.02 if desk.flash is not None else desk.pace == "glide" or desk.pace == "auto" and EqChain is not None
        if self.effect.silent or moment is None and not gentle:
            return [(level * desk.gain(), x, y) for level, x, y in self.effect.colours(desk.preset, zones, self.brightness)]
        return desk.colours(zones, self.brightness, self.effect.energy, dt, self.effect.level, self.effect.loud)

    def _typical_ms(self) -> float:
        return sorted(self.times)[len(self.times) // 2] if self.times else 35.0

    def dismiss(self) -> None:
        """The strip was given something else to do: not again until the zone next starts."""
        self.dismissed, self.put_back = True, self.tv
        self.hub.dismiss(self.ieee, self.session)
        self.wake()


class HueMusic:
    def __init__(self, service: Callable[[], Any], sound: Any, data_dir: Optional[str] = None, scale: float = 1.0,
                 radio: Optional[Callable[[str], Any]] = None, ping: Optional[Callable[[str], Any]] = None,
                 library: Optional[light_shows.Library] = None):
        self._service, self.sound, self.scale = service, sound, scale
        self.library = library or light_shows.Library(data_dir)
        self.radio = radio or (lambda ieee: hue_stream.StripRadio(self._service(), ieee))
        self.ping = ping or (lambda ieee: hue_stream.ordinary_ping(self._service(), ieee))
        self._file = Path(data_dir or os.environ.get("ZMM_DATA_DIR", "./data")) / "hue_music.json"
        self.cfg: Dict[str, Dict[str, Any]] = {}       # strip -> zone, look, offset_ms, a show; ended; before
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
                if c.get("zone"):
                    if hue_presets.find(c.get("preset")) is None:
                        c["preset"] = "party"
                    self.cfg[ieee] = {"offset_ms": 0, "look": LOOKS[0], **light_shows.DEFAULT, **c}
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
        if not any(f.on_desk() and not f.tv and not f.over() for f in self.followers.values()):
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
               "presets": hue_presets.listed(), "pattern_names": [{"id": k, "name": v} for k, v in light_shows.PATTERNS.items()],
               "paces": light_shows.PACES, "beat_choices": light_shows.BEATS, "dj": None,
               "shows": [{"id": k, **v} for k, v in self.library.shows.items()],
               **{k: {**light_shows.DEFAULT, **(cfg or {})}.get(k) for k in ("zone", "look", "offset_ms", *light_shows.FIELDS)}}
        out["show"] = next((s["id"] for s in out["shows"] if cfg and all(s[k] == out[k] for k in light_shows.FIELDS)), None)
        if doing == "following" and f.on_desk():
            out.update(self._live(f), finds_beat=EqChain is not None)
        if f:
            out.update(problem=f.problem, sent=f.sent, failed=f.failed, send=hue_stream.spread(list(f.times)),
                       others=hue_stream.spread(list(f.pings)))
        return out

    def _live(self, f: Follower) -> Dict[str, Any]:
        bar = self._listening.bar() if self._listening else None
        out = {"bpm": bar and round(bar[1]), "bar": bar and bar[0], "stride": f.desk.stride, "dj": None}
        if f.desk.mode:
            out["dj"] = {**f.desk.status(), "brightness": round((f.brightness or 1) * 100)}
            out["lit"] = [[round(level, 2), "#" + "".join(f"{round(255 * c):02x}" for c in hue_stream.xy_rgb(x, y))] for level, x, y in f.lit]
        return out

    async def set(self, ieee: str, zone: str, preset: str, offset_ms: int, look: str = LOOKS[0], show: Optional[Dict[str, Any]] = None) -> None:
        """show: whichever of pace, beats, patterns and shuffle are to change."""
        self.radio(ieee)                # raises for anything but a strip
        if zone not in {z["id"] for z in self.sound.zones()}:
            raise ValueError("No such zone")
        if abs(offset_ms) > MAX_OFFSET_MS or look not in LOOKS:
            raise ValueError("No such look or timing")
        show = light_shows.check({**light_shows.DEFAULT, **self.cfg.get(ieee, {}), **(show or {}), "preset": preset})
        self.cfg[ieee] = {**self.cfg.get(ieee, {}), "zone": zone, "look": look, "offset_ms": offset_ms, **show}
        self._save()
        self._forgive(ieee)             # asked for now, so it needn't wait for the zone's next start
        if ieee in self.followers:
            self.followers[ieee].wake()

    def correct(self, ieee: str, times: float) -> None:
        """Count the beat of the track being heard at half or double, until it ends."""
        if self.status(ieee).get("bpm") is None:
            raise ValueError("No beat has been found yet")
        self._listening.correct(times)

    def delete_set(self, key: str) -> None:
        presets = hue_presets.get_hue_presets()
        playing = [c.get("preset") for c in self.cfg.values()] + [f.desk.preset for f in self.followers.values()]
        self.library.delete_set(key, playing + [p.cfg["preset"] for p in (presets.players.values() if presets else ())])

    def dj(self, ieee: str, do: Dict[str, Any]) -> Dict[str, Any]:
        """One or more of the DJ page's controls (docs/hue-sync.md, "DJ mode"). What came of taps, if any were sent."""
        f = self.followers.get(ieee)
        if do.get("leave"):
            if f:
                f.desk.leave()
            return {}
        if f is None or f.tv or f.over():
            raise ValueError("Play something in the strip's zone first")
        desk = f.desk
        desk.seen = time.monotonic()
        if "mode" in do:
            if do["mode"] not in ("cue", "auto"):
                raise ValueError("No such mode")
            desk.mode = do["mode"]
        if desk.mode is None:
            raise ValueError("DJ mode isn't open")
        if do.get("cancel"):
            desk.cued = {}
        if do.get("go"):
            desk.go()
        if do.get("tap"):
            desk.blink()
        for what, value in (do.get("cue") or {}).items():
            if what == "show":
                value = {"id": value, **self.library.show(value)}
            elif not (what == "preset" and hue_presets.find(value) or what == "pattern" and value in light_shows.PATTERNS):
                raise ValueError("No such pattern or colours")
            desk.cue(what, value)
        if do.get("next"):
            desk.next()
        for what in ("hold", "blackout"):
            if what in do:
                setattr(desk, what, bool(do[what]))
        if "build" in do:
            if do["build"] and self.status(ieee).get("bpm") is None:
                raise ValueError("A build-up needs a beat, and none has been found yet")
            desk.build = -1 if do["build"] else None
        if "flash" in do:
            desk.flash = None if do["flash"] is None else min(1.0, max(0.0, float(do["flash"])))
        if "brightness" in do:
            f.brightness = min(1.0, max(0.01, float(do["brightness"]) / 100))
        if do.get("one") or do.get("taps"):
            if self._listening is None:
                raise ValueError("Nothing is heard yet")
            if do.get("one"):
                self._listening.this_is_one()
            else:
                return {"tapped": self._listening.tap([float(t) for t in do["taps"]])}
        return {}

    def dj_seen(self, ieee: str) -> Dict[str, Any]:
        self._seen(ieee)
        return self.status(ieee)

    def dj_live(self, ieee: str) -> Dict[str, Any]:
        """The part of status() that changes as the music plays: asked for several times a second."""
        f = self._seen(ieee)
        return self._live(f) if f and not f.tv and f.on_desk() else {"bpm": None, "bar": None, "dj": None}

    def _seen(self, ieee: str) -> Optional[Follower]:
        f = self.followers.get(ieee)
        if f:
            f.desk.seen = time.monotonic()
        return f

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

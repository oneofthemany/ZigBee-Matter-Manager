"""
Colour presets for Hue gradient strips (docs/hue-sync.md, "Colour presets").

Moving presets stream frames, as TV sync does; a still one is a single gradient message the
strip keeps by itself. One sender owns a strip at a time: TV sync, then music (hue_music), then
its preset.
"""

import asyncio
import contextlib
import json
import logging
import math
import os
import random
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from modules import hue_stream

logger = logging.getLogger("hue_presets")

RATE = 5                                   # frames a second: the strip test's rate that lost nothing
FADE = int(65536 / RATE / 2.56)            # one frame's time, so movement has no steps
LAP_S = {"slow": 60.0, "medium": 20.0, "fast": 7.0}      # once round the strip
FAILS_BEFORE_REST = 5
REST_S = 2.0
CHECK_EVERY_S = 10.0
REPEAT_EVERY_S = 60.0                      # a strip that lost power forgets its zones or layout, and may not say so
PING_EVERY_S = 10.0
BASELINE_PINGS, BASELINE_MAX_S, BASELINE_KEEP_S = 5, 2.0, 3600.0
ENDS = {"off", "toggle", "color_temp", "xy_color", "hs_color"}      # ordinary commands a preset gives way to

# colours: once round the strip. twinkle: how far each zone's brightness wanders, 0-1, with a new
# target every `beat` seconds. burst: a white flash about this often, in seconds.
PRESETS: Dict[str, Dict[str, Any]] = {
    "rainbow": {"name": "Rainbow", "colours": ["#ff0000", "#ffb000", "#50ff00", "#00ff90", "#0090ff", "#3000ff", "#ff00c0"]},
    "halloween": {"name": "Halloween", "colours": ["#ff5000", "#ff7800", "#7000ff", "#4000c0", "#30ff00", "#ff5000", "#8000ff"], "twinkle": 0.35, "beat": 1.6},
    "new_year": {"name": "New Year", "colours": ["#ffb030", "#ffe0a0", "#ffffff", "#ffc040", "#ff9820", "#fff0d0", "#ffb030"], "twinkle": 0.4, "beat": 1.0, "burst": 4.0},
    "sparkle": {"name": "Sparkle", "colours": ["#fff4e0", "#ffffff", "#d8e8ff", "#fff4e0", "#ffffff", "#d8e8ff", "#ffffff"], "twinkle": 0.85, "beat": 0.8},
    "christmas": {"name": "Christmas", "colours": ["#ff0000", "#00c020", "#ff0000", "#ffd080", "#00c020", "#ff0000", "#00c020"], "twinkle": 0.25, "beat": 1.6},
    "fire": {"name": "Fire", "colours": ["#ff3000", "#ff6000", "#ff2000", "#ff8010", "#ff4000", "#ff7000", "#ff2800"], "twinkle": 0.6, "beat": 0.6},
    "ocean": {"name": "Ocean", "colours": ["#0020ff", "#0070ff", "#00c8ff", "#00ffd0", "#00a0ff", "#0040ff", "#0010c0"], "twinkle": 0.25, "beat": 2.4},
    "sunset": {"name": "Sunset", "colours": ["#ff2040", "#ff5020", "#ff8820", "#ffb040", "#ff6050", "#c02080", "#6010a0"]},
    "party": {"name": "Party", "colours": ["#ff00a0", "#00e0ff", "#ffe000", "#8000ff", "#00ff50", "#ff3000", "#0040ff"], "twinkle": 0.3, "beat": 0.8},
}
BURST_FADE_S = 1.2
OWN: Dict[str, Dict[str, Any]] = {}        # the house's own colour sets, kept by light_shows.Library


def _rgb(colour: str) -> tuple:
    return tuple(int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5))


def find(preset: Any) -> Optional[Dict[str, Any]]:
    return PRESETS.get(preset) or OWN.get(preset)


def listed() -> List[Dict[str, Any]]:
    return [{"id": k, "name": v["name"], "colours": v["colours"], "own": k in OWN} for k, v in (*PRESETS.items(), *OWN.items())]


def palette(preset: str) -> List[tuple]:
    """Any preset's or own set's colours; one that is gone shows as Party."""
    return [_rgb(c) for c in (find(preset) or PRESETS["party"])["colours"]]


def along(colours: List[tuple], at: float) -> tuple:
    """The colour `at` laps along the palette, blended with the next."""
    at = at % 1 * len(colours)
    a, b, part = colours[int(at) % len(colours)], colours[(int(at) + 1) % len(colours)], at % 1
    return tuple(x + (y - x) * part for x, y in zip(a, b))


def _wander(zone: int, t: float, beat: float) -> float:
    """0-1, gliding from one target to the next. The same for the same moment."""
    n = math.floor(t / beat)
    a, b = (random.Random(f"{zone}:{k}").random() for k in (n, n + 1))
    return a + (b - a) * (t / beat - n)


def colours(preset: str, t: float, zones: int, speed: str, brightness: float) -> List[tuple]:
    """(level, x, y) for each zone, t seconds in."""
    p = find(preset) or {}
    round_strip, twinkle, burst = palette(preset), p.get("twinkle", 0), p.get("burst")
    flash, centre = 0.0, 0
    if burst:
        n, into = divmod(t, burst)
        flash, centre = max(0.0, 1 - into / BURST_FADE_S), random.Random(f"burst:{int(n)}").randrange(zones)
    out = []
    for i in range(zones):
        r, g, bl = along(round_strip, i / zones - t / LAP_S[speed])
        level = 1 - twinkle * _wander(i, t, p["beat"]) if twinkle else 1.0
        white = flash * max(0.0, 1 - abs(i - centre) / 3)
        r, g, bl, level = (v + (1 - v) * white for v in (r, g, bl, level))
        out.append((level * brightness, *hue_stream.rgb_xy(r, g, bl)))
    return out


class Player:
    """One strip's preset, until it is ended."""

    def __init__(self, cfg: Dict[str, Any], radio: Callable[[], Any], ping: Callable[[], Any], ended: Callable[[], None],
                 is_on: Callable[[], Any], clock=time.monotonic, scale: float = 1.0):
        self.cfg, self._radio, self._ping, self._ended, self._is_on = cfg, radio, ping, ended, is_on
        self.clock, self.scale = clock, scale
        self.problem: Optional[str] = None
        self.sent = self.failed = 0
        self.changed = asyncio.Event()
        self._counter, self._started = 0, self.clock()
        self._streaming = False
        self.pings: deque = deque(maxlen=200)
        self._tasks: List[asyncio.Task] = []

    def play(self, returning: bool = False) -> None:
        """returning: after a ZMM restart, when the strip may have been switched off meanwhile."""
        self._tasks = [asyncio.create_task(self._run(returning)), asyncio.create_task(self._measure())]

    async def pause(self) -> None:
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def leave(self) -> None:
        """Out of streaming, so ordinary commands show. Colours are left to whoever comes next."""
        await self.pause()
        if self._streaming:
            self._streaming = False
            try:
                await self._radio().send(hue_stream.CMD_STOP, self._stop(), ack=True)
            except Exception as e:
                logger.warning("[hue_presets] leaving the preset: %s", e)

    async def restore(self) -> None:
        await self.pause()
        await self._radio().restore(self.cfg["before"], self._stop())

    async def freeze(self) -> None:
        """ZMM is closing: the strip holds the layout by itself until ZMM is back."""
        moving = self._streaming
        await self.leave()
        if moving:
            await self._still(self._radio())

    def _stop(self) -> bytes:
        self._counter += 1
        return hue_stream.stop(self._counter)

    async def _measure(self) -> None:
        ping = None
        while True:
            await asyncio.sleep(PING_EVERY_S * self.scale)
            with contextlib.suppress(Exception):       # nothing to ask, or no answer: neither is a time
                ping = ping or self._ping()
                took = await ping() * 1000
                if self.cfg["motion"]:
                    self.pings.append(took)

    async def _run(self, returning: bool) -> None:
        while True:
            try:
                radio = self._radio()
                if returning and not await radio.is_on():
                    return self._ended()
                returning = False
                self.changed.clear()
                if await (self._move(radio) if self.cfg["motion"] else self._hold(radio)):
                    return self._ended()
            except Exception as e:
                # The strip may be back at any time.
                problem = f"The strip isn't answering: {e or type(e).__name__}"
                if problem != self.problem:
                    logger.info("[hue_presets] %s", problem)
                self.problem = problem
                await asyncio.sleep(REST_S * self.scale)

    async def _still(self, radio) -> None:
        zones = colours(self.cfg["preset"], 0, radio.count, "slow", 1.0)
        await radio.gradient([(x, y) for _, x, y in zones], self.cfg["brightness"])

    async def _hold(self, radio) -> bool:
        """True when the strip was switched off, False when the settings changed."""
        if self._streaming:
            await radio.send(hue_stream.CMD_STOP, self._stop(), ack=True)
            self._streaming = False
        await self._still(radio)
        self.problem, repeated = None, self.clock()
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.changed.wait(), CHECK_EVERY_S * self.scale)
                return False
            if not await radio.is_on():
                return True
            if self.clock() - repeated >= REPEAT_EVERY_S * self.scale:
                await self._still(radio)
                repeated = self.clock()

    async def _move(self, radio) -> bool:
        """As _hold; raises when the strip stops taking frames."""
        addresses = await radio.zones()
        self._streaming = True
        self.problem, row, was_on = None, 0, False
        checked = mapped = self.clock()
        while self.cfg["motion"]:
            start = self.clock()
            known = self._is_on()
            if was_on and known is False:
                return True
            was_on = was_on or known is True
            t = (start - self._started) / self.scale
            zones = colours(self.cfg["preset"], t, len(addresses), self.cfg["speed"], self.cfg["brightness"])
            self._counter += 1
            try:
                async with asyncio.timeout(hue_stream.SEND_TIMEOUT_S):
                    await radio.send(hue_stream.CMD_FRAME, hue_stream.frame(self._counter, [(a, *z) for a, z in zip(addresses, zones)], FADE))
                self.sent, row = self.sent + 1, 0
            except Exception:
                self.failed, row = self.failed + 1, row + 1
                if row >= FAILS_BEFORE_REST:
                    raise
            if start - checked >= CHECK_EVERY_S * self.scale:
                if not await radio.is_on():
                    return True
                checked = self.clock()
            if start - mapped >= REPEAT_EVERY_S * self.scale:
                await radio.send(hue_stream.CMD_ZONES, hue_stream.zone_map(addresses), ack=True)
                mapped = self.clock()
            await asyncio.sleep(max(0.01, start + self.scale / RATE - self.clock()))
        return False


class Turn:
    """What TV sync or music needs to know about the preset it displaces."""

    def __init__(self, presets: Optional["HuePresets"], ieee: str):
        self._presets, self._ieee = presets, ieee
        player = presets.players.get(ieee) if presets else None
        self.before = player.cfg["before"] if player else None

    def returns(self) -> bool:
        """A preset comes back after this, so the strip needn't be put back first."""
        return self._presets is not None and self._ieee in self._presets.players


class HuePresets:
    def __init__(self, service: Callable[[], Any], data_dir: Optional[str] = None, scale: float = 1.0,
                 radio: Optional[Callable[[str], Any]] = None, ping: Optional[Callable[[str], Any]] = None):
        self._service, self.scale = service, scale
        self._radio = radio or (lambda ieee: hue_stream.StripRadio(self._service(), ieee))
        self._ping = ping or (lambda ieee: hue_stream.ordinary_ping(self._service(), ieee))
        self._file = Path(data_dir or os.environ.get("ZMM_DATA_DIR", "./data")) / "hue_presets.json"
        self.players: Dict[str, Player] = {}
        self._waiting: Dict[str, str] = {}      # strip -> what it follows instead: TV or music
        self._baseline: Dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._leaving: set = set()

    def _save(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps({i: p.cfg for i, p in self.players.items()}, indent=2))
        os.replace(tmp, self._file)

    def _player(self, ieee: str, cfg: Dict[str, Any]) -> Player:
        def ended() -> None:
            if self.players.get(ieee) is player:
                self._drop(ieee)
                task = asyncio.create_task(player.leave())
                self._leaving.add(task)
                task.add_done_callback(self._leaving.discard)
        player = Player(cfg, lambda: self._radio(ieee), lambda: self._ping(ieee), ended,
                        lambda: self._state(ieee).get("on"), scale=self.scale)
        self.players[ieee] = player
        return player

    def _state(self, ieee: str) -> Dict[str, Any]:
        return getattr((getattr(self._service(), "devices", None) or {}).get(ieee), "state", None) or {}

    async def open(self) -> None:
        try:
            stored = json.loads(self._file.read_text())
        except (OSError, ValueError):
            return
        for ieee, cfg in stored.items():
            if find(cfg.get("preset")) and cfg.get("speed") in LAP_S and cfg.get("before"):
                self._player(ieee, cfg).play(returning=True)

    async def close(self) -> None:
        """The presets stay stored, to come back with ZMM."""
        players, self.players = list(self.players.values()), {}
        await asyncio.gather(*(p.freeze() for p in players), return_exceptions=True)

    def status(self, ieee: str) -> Dict[str, Any]:
        p = self.players.get(ieee)
        out = {"presets": listed(),
               "speeds": list(LAP_S), "playing": None}
        if p:
            out.update(playing=p.cfg["preset"], motion=p.cfg["motion"], speed=p.cfg["speed"], problem=p.problem,
                       waiting=self._waiting.get(ieee), sent=p.sent, failed=p.failed,
                       others={"playing": hue_stream.spread(list(p.pings)), "before": self._baseline.get(ieee, {}).get("times")})
        return out

    async def start(self, ieee: str, preset: str, motion: bool, speed: str) -> None:
        if find(preset) is None or speed not in LAP_S:
            raise ValueError("No such preset or speed")
        if hue_stream.test_status()["running"]:
            raise ValueError("The strip speed test is running")
        async with self._lock:
            player = self.players.get(ieee)
            if player:
                player.cfg.update(preset=preset, motion=motion, speed=speed)
                player.changed.set()
                self._save()
                return
            if ieee in self._waiting:
                raise ValueError("The strip is following the TV. Switch light sync off first" if self._waiting[ieee] == "TV"
                                 else "The strip is following the music. Stop that first")
            radio = self._radio(ieee)       # raises for anything but a strip
            await self._measure_before(ieee)
            before = await radio.capture()
            if not before["on_off"]:
                # By the ordinary way, so ZMM shows the strip on.
                await self._service().devices[ieee].send_command("on")
            level = before.get("current_level") or 254
            self._player(ieee, {"preset": preset, "motion": motion, "speed": speed, "before": before,
                                "brightness": max(0.01, min(1.0, level / 254))}).play()
            self._save()

    async def _measure_before(self, ieee: str) -> None:
        """Other devices' reply times with nothing playing, to compare with."""
        have = self._baseline.get(ieee)
        if have and time.monotonic() - have["at"] < BASELINE_KEEP_S:
            return
        times: List[float] = []
        with contextlib.suppress(Exception):
            ping = self._ping(ieee)
            async with asyncio.timeout(BASELINE_MAX_S):
                for _ in range(BASELINE_PINGS):
                    times.append(await ping() * 1000)
        if times:
            self._baseline[ieee] = {"at": time.monotonic(), "times": hue_stream.spread(times)}

    async def stop(self, ieee: str) -> None:
        """The strip as it was before the preset. During TV sync or music, that is done when they end."""
        async with self._lock:
            player = self._drop(ieee)
            if player and ieee not in self._waiting:
                await player.restore()

    def _drop(self, ieee: str) -> Optional[Player]:
        player = self.players.pop(ieee, None)
        if player:
            self._save()
        return player

    async def ordinary(self, ieee: str, command: str, value: Any) -> bool:
        """Before an ordinary command goes out. True: the preset took it, so it needn't be sent."""
        player = self.players.get(ieee)
        if player is None:
            return False
        if command == "brightness" and value:
            player.cfg["brightness"] = max(0.01, min(1.0, float(value) / 100))
            player.changed.set()
            self._save()
            return True
        if command in ENDS or command == "brightness":
            async with self._lock:
                if self._drop(ieee) and ieee not in self._waiting:
                    await player.leave()
        return False

    @contextlib.asynccontextmanager
    async def turn(self, ieee: str, what: str):
        """Around TV sync or music: the preset waits, and comes back unless it was ended meanwhile."""
        async with self._lock:
            self._waiting[ieee] = what
            if ieee in self.players:
                await self.players[ieee].pause()
            turn = Turn(self, ieee)
        try:
            yield turn
        finally:
            self._waiting.pop(ieee, None)
            if ieee in self.players:
                self.players[ieee].play()


_presets: Optional[HuePresets] = None


def get_hue_presets() -> Optional[HuePresets]:
    return _presets


def set_hue_presets(p: Optional[HuePresets]) -> None:
    global _presets
    _presets = p


def turn(ieee: str, what: str):
    """An async context giving a Turn, held for as long as `what` (TV or music) has the strip."""
    return _presets.turn(ieee, what) if _presets is not None else contextlib.nullcontext(Turn(None, ieee))


async def before_command(ieee: str, command: str, value: Any = None) -> bool:
    return _presets is not None and await _presets.ordinary(str(ieee), command, value)


async def before_group(ieee: str, command: Dict[str, Any]) -> bool:
    """before_command for a group's command. True: nothing is left to send to this member."""
    if _presets is None or str(ieee) not in _presets.players:
        return False
    return await group_command(ieee, command, before_command)


async def group_command(ieee: str, command: Dict[str, Any], ask: Callable) -> bool:
    if str(command.get("state", "")).upper() == "OFF":
        await ask(ieee, "off")
    for key in ("color_temp", "hs_color"):
        if key in command:
            await ask(ieee, key, command[key])
    return "brightness" in command and await ask(ieee, "brightness", int(command["brightness"]) / 2.54)

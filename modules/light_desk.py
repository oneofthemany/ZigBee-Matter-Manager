"""
What a strip shows from one beat to the next: the show it was given, or a DJ over it
(docs/hue-sync.md, "Light shows" and "DJ mode").

Positions are in beats, and a bar starts at every multiple of four.
"""

import math
import random
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from modules import hue_presets, hue_stream
from modules.light_shows import PATTERNS

GAP = 0.04                                 # nearly dark, between rays
RISE = 0.1                                 # of full brightness: a smaller one is no flash
RISE_GAP_S = 0.35                          # between rises in brightness: under three flashes a second
RAYS_BPM = 180.0                           # above it, rays change every second beat at most
BAR = 4

SLOW_BPM, QUICK_BPM = 90, 120              # Auto: glide below the first, every beat above the second
CALM, FULL = 0.5, 0.75                     # how full the music is, against its fullest of late
STICK, STICK_BPM = 0.1, 3                  # a pace is kept until it is clearly wrong, so it doesn't hover

GLIDE_LAP = 32                             # beats for the colours to go once round
GLIDE_BPM = 60.0                           # its speed while no beat is known
BLEND_S, GLOW_S, FADE_OUT_S = 0.5, 1.0, 1.0
BUILD = (4, 2, 1, 1)                       # beats from flash to flash, bar by bar
BUILD_FROM = 0.35
COLOURS_BEATS = 64                         # Autopilot's turn for a colour set
AUTOPILOT = ("party", "rainbow", "sunset", "ocean", "fire")      # nothing tied to a season
PICKED_BEATS = 16                          # how long Autopilot leaves a cued pattern on, at least
BLINK_S = 0.3
GONE_S = 15.0                              # a DJ page not heard from for this long leaves nobody in the dark

Moment = Optional[Tuple[float, float]]     # where in the bars, and beats a minute


class Rays:
    """Rays of light, one or two zones wide, that change place at each step."""

    @staticmethod
    def lit(at: float, zones: int, pattern: str) -> List[Optional[Tuple[float, int]]]:
        """For each zone, how long its ray has been lit, in steps, and which colour it is; None in the gaps.
        No pattern lights a zone twice within two steps."""
        n, into, out = int(at), at % 1, []
        there = n % (2 * zones - 2)
        there = min(there, 2 * zones - 2 - there)
        for i in range(zones):
            ray = None
            if pattern == "swap":                       # every other zone
                ray = (into, i // 2 + n) if i % 2 == n % 2 else None
            elif pattern == "burst":                    # from the middle
                away = abs(i - zones // 2)
                since = at % 2 - 0.4 * away
                ray = (since, n // 2 + away) if 0 <= since < 1 else None
            elif pattern == "chase":
                ray = (into, (i - n) // 3) if (i - n) % 3 == 0 else None
            elif i in (there, zones - 1 - there):       # sweep, from both ends
                ray = (into, n + (i == there))
            out.append(ray)
        return out

    @staticmethod
    def palette(colours: List[tuple]) -> List[tuple]:
        """Without repeats in a row, which would merge two rays."""
        return [c for i, c in enumerate(colours) if c != colours[i - 1]]


class Calm:
    """Holds back any zone that would flash more than three times a second, whatever asks for it."""

    def __init__(self):
        self._last: Dict[int, float] = {}
        self._low: Dict[int, float] = {}                # where the present rise began; a slow one counts too
        self._rose: Dict[int, float] = {}
        self._rising: Dict[int, bool] = {}              # this rise has had its turn

    def hold(self, zones: List[tuple], now: float) -> List[tuple]:
        out = []
        for i, (level, x, y) in enumerate(zones):
            last = self._last.get(i, level)
            if level < last or i not in self._low:
                self._low[i], self._rising[i] = level, False
            elif level - self._low[i] >= RISE and not self._rising[i]:
                if now - self._rose.get(i, -math.inf) < RISE_GAP_S:
                    level = last
                else:
                    self._rose[i], self._rising[i] = now, True
            self._last[i] = level
            out.append((level, x, y))
        return out


class Desk:
    """One strip's show, moved on by turn() before each frame."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock, self._random = clock, random.Random()
        self.pattern: Optional[str] = None
        self.stride: Optional[int] = None               # beats from flash to flash; 0 glides
        self.depth = 0.0                                # 0 glides, 1 flashes
        self._beat: Optional[int] = None
        self._since = self._coloured = self._stepped = 0
        self._n = self._shade = 0
        self._step = 1
        self._travel, self._glow = 0.0, 0.6
        self._hues: List[List[float]] = []
        self._picked = False                            # the pattern was cued, so it needn't be a ticked one
        self._shown = 0                                 # the beat until which a cue shows itself in flashes
        self._blinked = -math.inf
        self._go = False
        self._moment: Moment = None
        self._show: Dict[str, Any] = {}
        self.leave()

    # --- the DJ ---

    def leave(self) -> None:
        """Back to the show."""
        self.mode: Optional[str] = None                 # "cue" or "auto" while a DJ is on
        self.cued: Dict[str, Any] = {}                  # pattern, preset, show: from the next bar
        self.over: Dict[str, Any] = {}                  # what the DJ put over the show
        self.hold = self.blackout = self._picked = False
        self.build: Optional[int] = None                # the beat it began on, or -1 until the next bar
        self.flash: Optional[float] = None              # the fader, 0-1, or None for the pace itself
        self.seen = self._clock()

    def cue(self, what: str, value: Any) -> None:
        """For the next bar; the same again takes it back."""
        if self.cued.get(what) == value:
            del self.cued[what]
        else:
            self.cued[what] = value

    def go(self) -> None:
        """What waits starts now."""
        self._go = True

    def blink(self) -> None:
        """The strip answers a tap."""
        self._blinked = self._clock()

    def next(self) -> None:
        self.cued["pattern"] = self._next(self.cued.get("pattern") or self.pattern)

    @property
    def pace(self) -> str:
        return "auto" if self.mode == "auto" else self._show["pace"]

    @property
    def preset(self) -> Optional[str]:
        return self._show.get("preset")

    # --- from beat to beat ---

    def turn(self, show: Dict[str, Any], moment: Moment, full: Callable[[], float], dt: float) -> None:
        """moment: None while no beat is known. full: how full the music is, 0-1, asked once a bar."""
        if self.mode and (self.blackout or self.build is not None) and self._clock() - self.seen > GONE_S:
            self.blackout, self.build = False, None
        self._show, self._moment = {**show, **self.over}, moment
        self.pattern = self.pattern or self._show["patterns"][0]
        if moment is None:
            self._beat = self.build = None
            if self.cued:
                self._drop(0)
        else:
            beat = math.floor(moment[0])
            # One back is the grid being nudged, not a new count.
            if beat != self._beat and (self._beat is None or beat != self._beat - 1):
                if self._beat is None or not 0 < beat - self._beat < 2 * BAR:
                    self._since = beat - beat % (self._show["beats"] or BAR)
                    self._coloured = self._stepped = beat
                self._beat = beat
                self._on_beat(beat, moment[1], full)
            if self._go and self.cued:
                self._drop(beat)
        self._go = False
        self._travel += dt * (moment[1] if moment else GLIDE_BPM) / 60 / GLIDE_LAP
        if self.build is not None and self.build >= 0:
            self.depth = 1.0
        elif self._showing():
            self.depth = 1.0
        elif self.flash is not None:
            self.depth = min(1.0, 2 * self.flash)
        else:
            self.depth = 1.0 if self.stride and moment else max(0.0, self.depth - dt / FADE_OUT_S)

    def _on_beat(self, beat: int, bpm: float, full: Callable[[], float]) -> None:
        bar, free = beat % BAR == 0, self.mode != "cue" and not self.hold
        if self.build is not None:
            if self.build < 0 and bar:
                self.build = beat
            elif 0 <= self.build <= beat - BAR * len(BUILD):
                self.build = None
        if bar and self.cued:
            self._drop(beat)
        elif free:
            beats = self._show["beats"]
            self._picked = self._picked and beat - self._since < PICKED_BEATS
            if not self._picked and (beats and beat - self._since >= beats or self.pattern not in self._show["patterns"]):
                self._change(self._next(self.pattern), beat)
        if self.mode == "auto" and free and bar and beat - self._coloured >= COLOURS_BEATS:
            sets = list(dict.fromkeys([*hue_presets.OWN, *AUTOPILOT]))
            now = self._show["preset"]
            self.over["preset"] = self._show["preset"] = sets[(sets.index(now) + 1) % len(sets) if now in sets else 0]
            self._coloured = beat
        if self.stride is None or bar and self.mode != "cue":
            self.stride = self._auto(bpm, full()) if self.pace == "auto" else 0 if self.pace == "glide" else int(self.pace)
        self._step = self._steps(beat, bpm)
        if bar or beat - self._stepped >= self._step:
            if beat != self._stepped:
                self._n += 1
            self._stepped = beat

    def _showing(self) -> bool:
        return self._beat is not None and self._shown - BAR <= self._beat < self._shown

    def _steps(self, beat: int, bpm: float) -> int:
        if self.build is not None and self.build >= 0:
            step = BUILD[(beat - self.build) // BAR]
        elif self._showing():
            step = 1
        elif self.flash is not None:
            step = 4 if self.flash < 1 / 3 else 2 if self.flash < 2 / 3 else 1
        else:
            step = self.stride or 4
        return max(step, 2 if bpm > RAYS_BPM else 1)

    def _auto(self, bpm: float, full: float) -> int:
        was, bpm = self.stride, round(bpm)
        if full < CALM + STICK * (was == 0) or bpm < SLOW_BPM + STICK_BPM * (was == 0):
            return 0
        return 1 if bpm > QUICK_BPM - STICK_BPM * (was == 1) and full >= FULL - STICK * (was == 1) else 2

    def _next(self, after: str) -> str:
        order = self._show["patterns"]
        if self._show["shuffle"] and len(order) > 1:
            return self._random.choice([p for p in order if p != after])
        return order[(order.index(after) + 1) % len(order)] if after in order else order[0]

    def _change(self, pattern: str, beat: int) -> None:
        self._since = beat
        if pattern != self.pattern:
            # On from the colour before, or a short turn would only ever show the first few.
            self._shade += self._n + 1
            self.pattern, self._n, self._stepped = pattern, 0, beat

    def _drop(self, beat: int) -> None:
        cued, self.cued, self._since = self.cued, {}, beat
        if self._moment is None:
            self.blink()                                # no beat to flash on
        else:
            self._shown = beat + BAR                    # while gliding, a new pattern alone is hard to see
        if "show" in cued:
            self.over = dict(cued["show"])
            self._show.update(self.over)
            self.stride, self._picked, self._coloured = None, False, beat
            self._change(self._show["patterns"][0], beat)
        if "preset" in cued:
            self.over["preset"] = self._show["preset"] = cued["preset"]
            self._coloured = beat
        if "pattern" in cued:
            self._change(cued["pattern"], beat)
            self._picked = True

    # --- the colours ---

    def gain(self) -> float:
        if self.blackout:
            return 0.0
        if self.build is None or self.build < 0 or self._moment is None:
            return 1.0
        return BUILD_FROM + (1 - BUILD_FROM) * min(1.0, (self._moment[0] - self.build) / (BAR * len(BUILD)))

    def colours(self, zones: int, brightness: float, energy: float, dt: float) -> List[tuple]:
        """(level, x, y) for each zone."""
        whole = hue_presets.palette(self._show["preset"])
        self._glow += (0.5 + 0.35 * min(1.0, energy) - self._glow) * min(1.0, dt / GLOW_S)
        want = [hue_presets.along(whole, self._place(i, zones) - self._travel) for i in range(zones)]
        if len(self._hues) != zones:
            self._hues = [list(c) for c in want]
        part = min(1.0, dt / BLEND_S)                   # a new pattern or colour set melts in
        self._hues = [[a + (b - a) * part for a, b in zip(have, c)] for have, c in zip(self._hues, want)]
        rays: List[Any] = [None] * zones
        if self._moment is not None:
            into = min(0.999, max(0.0, (self._moment[0] - self._stepped) / self._step))
            rays = Rays.lit(self._n + into, zones, self.pattern)
        bright, out = Rays.palette(whole), []
        blink = max(0.0, 1 - (self._clock() - self._blinked) / BLINK_S)
        for ray, hue in zip(rays, self._hues):
            level = 1 - 0.6 * min(1, ray[0]) if ray else GAP
            colour = bright[(ray[1] + self._shade) % len(bright)] if ray else hue
            d = self.depth if self._moment is not None else 0.0
            level = self._glow + (level - self._glow) * d
            level += (1 - level) * blink
            colour = [a + (b - a) * d for a, b in zip(hue, colour)]
            out.append((level * brightness * self.gain(), *hue_stream.rgb_xy(*colour)))
        return out

    def _place(self, i: int, zones: int) -> float:
        """How far along the colours a zone is, so that they glide the way the pattern moves."""
        if self.pattern == "burst":
            return abs(i - zones // 2) / zones
        if self.pattern == "chase":
            return 2 * i / zones
        if self.pattern == "sweep":
            return min(i, zones - 1 - i) / zones
        return i / zones

    def status(self) -> Dict[str, Any]:
        return {"mode": self.mode, "pattern": self.pattern, "preset": self.preset, "hold": self.hold, "blackout": self.blackout,
                "build": self.build is not None, "flash": self.flash, "stride": self.stride,
                "cued": {k: v.get("id") if k == "show" else v for k, v in self.cued.items()}}


assert set(PATTERNS) == {"swap", "burst", "chase", "sweep"}

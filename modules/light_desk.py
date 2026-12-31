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

GAP = 0.04                                 # nearly dark, between rays
RISE = 0.1                                 # of full brightness: a smaller one is no flash
RISE_GAP_S = 0.35                          # between rises in brightness: under three flashes a second
RAYS_BPM = 180.0                           # above it, rays change every second beat at most
BAR = 4

SLOW_BPM, QUICK_BPM = 90, 120              # Auto: flow below the first, every beat above the second
CALM, FULL = 0.5, 0.75                     # how full the music is, against its fullest of late
STICK, STICK_BPM = 0.1, 3                  # a pace is kept until it is clearly wrong, so it doesn't hover

FLOW_LAP, FLOW_COLOURS = 8, 16             # beats for a wave, and for the colours, to go once round
FLOW_BPM = 60.0                            # its speed while no beat is known
FLOW_LOW = 0.2                             # between waves
BLEND_S, SWELL_S, FADE_OUT_S = 0.5, 0.12, 1.0
NARROW_BEATS, OPEN_S = 8, 2.0              # Auto, while the music thins out: closing in, and opening again
THIN_BEATS = 32                            # with no drop by then, it is just a quiet passage
BUILD = (4, 2, 1, 1)                       # beats from flash to flash, bar by bar
BUILD_FROM = 0.35
COLOURS_BEATS = 64                         # Autopilot's turn for a colour set
AUTOPILOT = ("party", "rainbow", "sunset", "ocean", "fire")      # nothing tied to a season
PICKED_BEATS = 16                          # how long Autopilot leaves a cued pattern on, at least
BLINK_S = 0.3
GONE_S = 15.0                              # a DJ page not heard from for this long leaves nobody in the dark

Moment = Optional[Tuple[float, float]]     # where in the bars, and beats a minute


DARK = (GAP, None, 0.0)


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
    def drawn(at: float, zones: int, pattern: str, one: bool = False, fill: float = 0.0,
              peak: float = 0.0) -> List[Tuple[float, Optional[int], float]]:
        """For each zone, how bright, which colour (None: the strip's own there) and how white.
        one: this step starts a bar. fill, peak: how far the meter reaches, 0-1."""
        n, into, middle, out = int(at), at % 1, zones // 2, []
        if pattern not in ("comet", "collide", "ripple", "fireworks", "meter"):
            return [(1 - 0.6 * min(1, ray[0]), ray[1], 0.0) if ray else DARK for ray in Rays.lit(at, zones, pattern)]
        for i in range(zones):
            away, spot = abs(i - middle), DARK
            if pattern == "comet":                      # end to end in a step, and back in the next
                passes = i / (zones - 1) if n % 2 == 0 else 1 - i / (zones - 1)
                if into >= passes:
                    spot = Rays._spark(into - passes, n, 3)
                elif n:                                 # its tail from the way here
                    spot = Rays._spark(into + passes, n - 1, 3)
            elif pattern == "collide":                  # in from both ends in one step, a burst in the next
                passes, burst = 1 - away / middle, into + (n % 2 == 0) - 0.12 * away
                if n % 2 and burst >= 0 or n % 2 == 0 and into < passes:
                    if n:
                        spot = Rays._spark(burst, n | 1 if n % 2 else n - 1, 2.5)
                elif passes > 0.5:                      # held until the burst, so the two are one rise
                    spot = (0.7, n - n % 2, 0.0)
                else:
                    spot = Rays._spark(into + n % 2 - passes, n - n % 2, 3, 0.8)
            elif pattern == "ripple":                   # a ring three zones out from a new place
                for k in (n, n - 1):
                    far = abs(i - Rays._place(k, zones))
                    since = into + n - k - 0.12 * far
                    if k >= 0 and far <= 3 and since >= 0:
                        spot = max(spot, Rays._spark(since, k, 3, 1 - 0.12 * far), key=lambda s: s[0])
            elif pattern == "fireworks" and one:
                since = into - 0.05 * abs(i - Rays._place(n, zones))
                spot = Rays._spark(since, n, 1.6) if since >= 0 else DARK
            elif pattern == "fireworks":
                far, k = min((abs(i - Rays._place(k, zones)), k) for k in (2 * n, 2 * n + 1))
                spot = Rays._spark(into, k, 3.2, 0.85 if far == 0 else 0.3) if far < 2 else DARK
            elif i == min(zones - 1, int(peak * zones)) and peak > 0.05:
                spot = (1.0, i, 0.8)
            else:
                spot = (GAP + (0.9 - GAP) * min(1.0, max(0.0, fill * zones - i)), i, 0.0)
            out.append(spot)
        return out

    @staticmethod
    def _spark(age: float, colour: int, fall: float, top: float = 1.0) -> Tuple[float, int, float]:
        return max(GAP, top * math.exp(-fall * age)), colour, 0.6 * top * max(0.0, 1 - 5 * age)

    @staticmethod
    def _place(n: int, zones: int) -> int:
        """All over the strip, never the same place twice running."""
        return int(n * 0.618034 % 1 * zones)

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
        self.stride: Optional[int] = None               # beats from flash to flash; 0 flows
        self.depth = 0.0                                # 0 flows, 1 flashes
        self._beat: Optional[int] = None
        self._since = self._coloured = self._stepped = 0
        self._n = self._shade = 0
        self._step = 1
        self._travel = self._wave = self._swell = 0.0
        self._fill = self._peak = 0.0                   # the meter
        self._thin: Optional[int] = None                # the beat the music thinned out on
        self._dropped: Optional[int] = None             # and the one it came back on
        self._narrow = 0.0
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
            self._beat = self.build = self._thin = self._dropped = None
            if self.cued:
                self._drop(0)
        else:
            beat = math.floor(moment[0])
            # One back is the grid being nudged, not a new count.
            if beat != self._beat and (self._beat is None or beat != self._beat - 1):
                if self._beat is None or not 0 < beat - self._beat < 2 * BAR:
                    self._since = beat - beat % (self._show["beats"] or BAR)
                    self._coloured = self._stepped = beat
                    self._thin = self._dropped = None
                self._beat = beat
                self._on_beat(beat, moment[1], full)
            if self._go and self.cued:
                self._drop(beat)
        self._go = False
        beats = dt * (moment[1] if moment else FLOW_BPM) / 60
        self._travel += beats / FLOW_COLOURS
        self._wave += beats / FLOW_LAP
        if not self._by_itself() or self._thin is not None and moment[0] - self._thin >= THIN_BEATS:
            self._thin = None
        self._narrow = min(1.0, self._narrow + beats / NARROW_BEATS) if self._thin is not None else max(0.0, self._narrow - dt / OPEN_S)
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
            if self.pace == "auto":
                was, much = self.stride, full()
                self.stride = self._auto(bpm, much)
                if self.stride and self._thin is not None:
                    self._thin, self._dropped, self._narrow = None, beat, 0.0
                elif was and not self.stride and 0 < much and bpm >= SLOW_BPM and self._by_itself():
                    self._thin = beat               # 0 is a track not yet known, not a quiet one
            else:
                self.stride = 0 if self.pace == "glide" else int(self.pace)
        self._step = self._steps(beat, bpm)
        if bar or beat - self._stepped >= self._step:
            if beat != self._stepped:
                self._n += 1
            self._stepped = beat

    def _by_itself(self) -> bool:
        """Whether the music decides, so a drop may be shown."""
        return self.pace == "auto" and self.mode != "cue" and self.flash is None and self.build is None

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

    def colours(self, zones: int, brightness: float, energy: float, dt: float, bass: float = 0.0,
                loud: Optional[float] = None) -> List[tuple]:
        """(level, x, y) for each zone. bass, loud: how strong they are now, 0-1; energy: loudness over a second."""
        whole = hue_presets.palette(self._show["preset"])
        self._swell += (0.4 * min(1.0, energy) + 0.6 * bass - self._swell) * min(1.0, dt / SWELL_S)
        want = [hue_presets.along(whole, self._place(i, zones) - self._travel) for i in range(zones)]
        if len(self._hues) != zones:
            self._hues = [list(c) for c in want]
        part = min(1.0, dt / BLEND_S)                   # a new pattern or colour set melts in
        self._hues = [[a + (b - a) * part for a, b in zip(have, c)] for have, c in zip(self._hues, want)]
        rays, breath, d = [DARK] * zones, 0.5, 0.0
        if self._moment is not None:
            (pos, bpm), d = self._moment, self.depth
            into = min(0.999, max(0.0, (pos - self._stepped) / self._step))
            self._meter(energy if loud is None else loud, into, dt * bpm / 60)
            rays = Rays.drawn(self._n + into, zones, self.pattern, self._stepped % BAR == 0, self._fill, self._peak)
            breath += 0.5 * math.cos(2 * math.pi * pos / (2 if bpm > QUICK_BPM else 1))
        bright, out = Rays.palette(whole), []
        blink = max(0.0, 1 - (self._clock() - self._blinked) / BLINK_S)
        for i, ((level, which, white), hue) in enumerate(zip(rays, self._hues)):
            away = abs(i - zones // 2)
            colour = hue if which is None else bright[(which + self._shade) % len(bright)]
            colour = [a + (b - a) * d for a, b in zip(hue, colour)]
            crest = (0.5 + 0.5 * math.cos(2 * math.pi * (self._place(i, zones) - self._wave))) ** 1.5
            flow = FLOW_LOW + crest * (0.3 + 0.2 * breath + 0.3 * self._swell)
            level, white = flow + (level - flow) * d, white * d
            if self._narrow:                            # down to the middle, and dimmer
                left = min(1.0, max(0.0, zones / 2 * (1 - self._narrow) + 1.5 - away))
                level = max(GAP, level * (1 + (0.6 * left - 1) * self._narrow))
            since = -1.0 if self._dropped is None else self._moment[0] - self._dropped - 0.15 * away
            if 0 <= since < BAR:                        # the drop, from the middle out
                flare = math.exp(-1.2 * since)
                level, white = max(level, flare), max(white, 0.7 * flare)
            level += (1 - level) * blink
            colour = [c + (1 - c) * white for c in colour]
            out.append((level * brightness * self.gain(), *hue_stream.rgb_xy(*colour)))
        return out

    def _meter(self, loud: float, into: float, beats: float) -> None:
        """Fills on the beat and falls until the next; its peak takes twelve beats to come down."""
        self._fill = max(self._fill * math.exp(-beats / 0.6 / self._step), min(1.0, loud) if into < 0.3 else 0.0)
        self._peak = max(self._fill, self._peak - beats / 12)

    def _place(self, i: int, zones: int) -> float:
        """How far round a zone is, so that waves and colours flow the way the pattern moves."""
        if self.pattern in ("burst", "ripple", "fireworks"):
            return abs(i - zones // 2) / zones
        if self.pattern == "chase":
            return 2 * i / zones
        if self.pattern in ("sweep", "collide"):
            return min(i, zones - 1 - i) / zones
        return i / zones

    def status(self) -> Dict[str, Any]:
        return {"mode": self.mode, "pattern": self.pattern, "preset": self.preset, "hold": self.hold, "blackout": self.blackout,
                "build": self.build is not None, "flash": self.flash, "stride": self.stride,
                "cued": {k: v.get("id") if k == "show" else v for k, v in self.cued.items()}}


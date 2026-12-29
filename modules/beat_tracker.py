"""
The beat of the music, from a copy of its sound (docs/hue-sync.md, "Finding the beat").

ZMM's own equaliser (zmm_eq) isolates the hits: private chains, never the ones the speakers play
through, each cutting every band but the ones it listens to. The kick comes first; the spacing of
the hits gives the tempo, and a grid of beats is laid on them and nudged so it doesn't drift. Fed
ahead of what is heard, so each beat is known before it is due.
"""

from functools import lru_cache
from typing import List, NamedTuple, Optional

import numpy as np

try:
    from zmm_eq import EqChain
except ImportError:                 # no wheel in this build: no beat, and the strip pulses instead
    EqChain = None

HOPS = 100                          # hit strengths a second
CUT_DB, PASSES = -24.0, 2           # the most the equaliser takes, taken twice
SMOOTH = 3                          # hops a level is averaged over: a low kick's own wave would show as hits
# Which of the equaliser's bands (31 Hz to 16 kHz, an octave apart) each chain listens to.
KICK = ((1,), (2,), (1, 2))         # 62, 125, both
SWEEP = ((3,), (4,), (5,))          # 250, 500, 1000: where a muddy kick may still stand out
SNARE = ((6, 7),)                   # 2000 and 4000
HATS = ((8, 9),)                    # never lead: they play between beats. They only show a beat isn't empty
BANDS = KICK + SWEEP + SNARE + HATS
LEADS = len(BANDS) - 1
KICK_FIRST = 1.15                   # a kick leads unless another band is clearly steadier
CLEAR, SURE = 0.40, 0.47            # least to go on following a beat, and to begin; random hits reach about 0.4
SLOWEST, FASTEST = 60.0, 200.0
USUAL, SPREAD = 120.0, 0.9          # which of 60, 120 and 240 is meant, when all fit
STEP = 0.5
HARMONICS = 4
LATE_S = -0.006                     # the averaging and the filters show a hit this late
SPAN_S, FIRST_S = 8.0, 3.5          # sound looked at, and the least for a first answer
EVERY_S = 0.5
FEWEST = 4
BACKBEAT = 2.5                      # how much more say the others have in where the beat falls than in its tempo
RECENT_S = 2.5
NUDGE = 0.35
OFF_GRID = 0.2                      # of a beat
PATIENCE = 4                        # looks that must disagree before the grid is laid again
BAR = 4
BAR_KEEP = 0.97                     # how long a beat has a say in where the bar starts
BAR_SURE = 4                        # beats in a row that must favour another start, at first
BAR_FIRST, BAR_HOLD, BAR_LEAD = 16, 16, 0.5     # after so many beats: this long, and by this much a beat. A cue waits for it
HOLLOW, SOLID = 0.35, 0.55          # every other beat this much weaker than the rest: counted at half, and back
SETTLED = 12                        # beats judged before the count is to be trusted
COAST_S = 10.0                      # how long the grid runs on through a passage without a beat

BPMS = np.arange(SLOWEST, FASTEST + STEP, STEP)
LIKELY = np.exp(-0.5 * (np.log2(BPMS / USUAL) / SPREAD) ** 2)


@lru_cache(maxsize=1)
def _turns() -> np.ndarray:
    """Every tempo and its multiples, at each hop of a span."""
    per_hop = np.outer(np.arange(1, HARMONICS + 1), BPMS).ravel() / 60 / HOPS
    return np.exp(-2j * np.pi * np.outer(per_hop, np.arange(int(SPAN_S * HOPS)))).astype(np.complex64)


# In the order of BANDS: the three kick chains are one voice.
OTHERS = np.array([0.1, 0.1, 0.1, 0.1, 0.1, 0.1, 0.35, 0.35])


class Beat(NamedTuple):
    at: float                       # beats since the grid began; whole on the beat
    bpm: float


class BeatTracker:
    """feed() contiguous sound, then ask at() for any sample up to what was fed. One per track."""

    def __init__(self, rate: int, start: int = 0):
        self.rate, self.start, self.end = rate, start, start
        self._hop = rate // HOPS
        self._chains = []                            # (how much the sound is thinned first, its passes)
        for keep in BANDS if EqChain else ():
            thin = max(1, int(rate / (EqChain.bands()[max(keep)] * 2.6)))
            thin = next(n for n in (4, 2, 1) if n <= thin and rate % n == 0 and rate / n >= 8000)
            passes = [EqChain(rate / thin) for _ in range(PASSES)]
            for chain in passes:
                chain.set_gains([0.0 if i in keep else CUT_DB for i in range(len(EqChain.bands()))])
            self._chains.append((thin, passes))
        self._rest = np.zeros(0, np.float32)
        self._levels = np.zeros((0, len(BANDS)), np.float32)
        self._first = 0                              # the hop _levels begins at
        self._looked = 0.0
        self.grid: List[float] = []                  # beats, in seconds from start
        self._origin = 0                             # the number of grid[0]
        self._period = 0.0
        self._good = 0.0                             # when a beat was last clear
        self._odd, self._firm = 0, False             # looks that disagreed; enough hits to say so
        self._maybe = None                           # a first sight of a beat, to be seen again
        self.times = 1.0                             # half or double of the grid is what is counted
        self.corrected = False                       # by the user, so it is no longer judged
        self.one = 0.0                               # a beat that starts a bar, by this count
        self.told = False                            # the user said which, so it is no longer judged
        self.tapped = None                           # (a beat in seconds from start, seconds a beat), over what is found
        self._bar = np.zeros(2 * BAR)                # how much each beat looks like the first of a bar, over two
        self._strong = np.zeros((2, 2))              # how hard even and odd beats are struck, by kick and by snare
        self._hardest = np.zeros(2)
        self._usual = np.full(3, 1e-6)
        self._tone: Optional[np.ndarray] = None
        self._judged = self._better = self._hollow = self.settled = 0
        self.band: Optional[int] = None
        self.clear = 0.0

    def feed(self, sound: np.ndarray) -> None:
        """Mono samples following those fed before."""
        self.end += len(sound)
        if not self._chains or not len(sound):
            return
        self._rest = np.concatenate([self._rest, sound.astype(np.float32)])
        n = len(self._rest) // self._hop // 4 * 4        # whole hops, however the sound is thinned
        if not n:
            return
        sound, self._rest = self._rest[:n * self._hop], self._rest[n * self._hop:].copy()
        thinned = {k: self._pcm(sound.reshape(-1, k).mean(axis=1)) for k in {k for k, _ in self._chains}}
        self._levels = np.concatenate([self._levels, np.stack([self._level(thinned[k], passes, n) for k, passes in self._chains], axis=1)])
        extra = len(self._levels) - int((SPAN_S + 1) * HOPS)
        if extra > 0:
            self._levels, self._first = self._levels[extra:], self._first + extra
        edge = (self._first + len(self._levels)) / HOPS
        if edge >= FIRST_S and edge - self._looked >= EVERY_S:
            self._looked = edge
            self._look(edge)

    @staticmethod
    def _pcm(sound: np.ndarray) -> bytes:
        return np.repeat((np.clip(sound, -1, 1) * 32767).astype("<i2"), 2).tobytes()

    @staticmethod
    def _level(pcm: bytes, passes, hops: int) -> np.ndarray:
        """How loud what the equaliser leaves is, hop by hop."""
        for chain in passes:
            pcm = chain.process(pcm)
        kept = np.frombuffer(pcm, "<i2")[::2].astype(np.float32) / 32768
        return np.sqrt(np.add.reduceat(kept ** 2, np.arange(hops) * len(kept) // hops) * hops / len(kept))

    def _hits(self) -> np.ndarray:
        """How hard each band is struck at each hop of the span: rises in loudness, quiet detail ignored."""
        levels = self._levels[-int(SPAN_S * HOPS):]
        kernel = np.ones(SMOOTH) / SMOOTH
        levels = np.stack([np.convolve(levels[:, b], kernel)[:len(levels)] for b in range(levels.shape[1])], axis=1)
        top = np.maximum(np.percentile(levels, 98, axis=0), 1e-4)
        loud = np.log1p(20 * levels / top)
        rise = np.maximum(0, loud[2:] - loud[:-2])
        kernel = np.ones(21) / 21
        around = np.stack([np.convolve(rise[:, b], kernel, "same") for b in range(rise.shape[1])], axis=1)
        return np.maximum(0, rise - 1.5 * around)

    def _look(self, edge: float) -> None:
        hits = self._hits()
        t = np.arange(len(hits)) / HOPS + edge - len(hits) / HOPS + LATE_S
        total = hits.sum(axis=0)
        # How well each band's hits line up with every tempo and its multiples, 0 to 1.
        waves = (_turns()[:, :len(hits)] @ hits).reshape(HARMONICS, len(BPMS), -1) / np.maximum(total, 1e-6)
        fit = np.abs(waves).mean(axis=0) * (self._count(hits) >= FEWEST)
        # One band leads, but a syncopated one can keep a tempo of its own: the others have a say.
        say = fit[:, :LEADS] * np.where(np.arange(LEADS) < len(KICK), KICK_FIRST, 1) + (fit @ OTHERS)[:, None]
        i, lead = np.unravel_index((say * LIKELY[:, None]).argmax(), say.shape)
        self.clear, self.band = float(fit[i, lead]), int(lead)
        # Once the drums drop out, what is left of them says less with each look: run on instead.
        gone = hits[-int(RECENT_S * HOPS):, lead].max() < 0.3 * hits[:, lead].max()
        if gone or self.clear < (CLEAR if self.grid else SURE):
            self._maybe = None
            if self.grid and edge - self._good > COAST_S:
                self.grid, self._period = [], 0.0
            return self._extend(edge, None)
        self._good = edge
        self._firm = self._count(hits)[lead] >= 2 * FEWEST
        bpm = BPMS[i]
        if 0 < i < len(BPMS) - 1:
            a, b, c = fit[i - 1:i + 2, lead]
            bpm += STEP * 0.5 * (a - c) / min(a - 2 * b + c, -1e-6)
        period = 60 / bpm
        turn = np.exp(-2j * np.pi * np.outer(np.arange(1, HARMONICS + 1) / period, t)) @ (hits / np.maximum(total, 1e-6) @ (BACKBEAT * OTHERS + (np.arange(len(BANDS)) == lead)))
        phases = np.arange(96) / 96
        phase = phases[np.real(np.exp(2j * np.pi * np.outer(phases, np.arange(1, HARMONICS + 1))) @ turn).argmax()] * period
        period, phase = self._empty(hits, t, period, phase)
        if not self.grid:
            # Twice running, or a chance run of syllables would do.
            maybe, self._maybe = self._maybe, (period, phase)
            if maybe is None or abs(maybe[0] / period - 1) > 0.03 or abs(self._off(maybe[1] + maybe[0] * round((edge - maybe[1]) / maybe[0]), period, phase)) > OFF_GRID * period:
                return
        self._extend(edge, (period, phase))

    @staticmethod
    def _count(hits: np.ndarray) -> np.ndarray:
        """Separate hits in each band. One or two would fit any tempo."""
        strong = hits > 0.3 * np.maximum(hits.max(axis=0), 0.05)
        return (strong[1:] & ~strong[:-1]).sum(axis=0) + strong[0]

    @staticmethod
    def _empty(hits: np.ndarray, t: np.ndarray, period: float, phase: float):
        """Half the tempo when nothing at all is struck on every other beat."""
        if 30 / period < SLOWEST:
            return period, phase
        beat = (t - phase) / period
        near = np.abs(beat - np.round(beat)) * period < 0.04
        odd = np.round(beat).astype(int) % 2 == 1
        a, b = hits[near & ~odd].sum(), hits[near & odd].sum()
        if min(a, b) > 0.12 * max(a, b):
            return period, phase
        return period * 2, phase + (period if b > a else 0)

    def _extend(self, edge: float, seen) -> None:
        """Beats up to the edge, nudged towards the ones just seen."""
        if seen is not None:
            period, phase = seen
            if self.grid:
                # The same beat counted at half or double is still the same grid.
                ratio = self._period / period
                if abs(ratio - 2) < 0.1:
                    period *= 2
                    phase += period / 2 if abs(self._off(self.grid[-1], period, phase)) > 0.25 * period else 0
                elif abs(ratio - 0.5) < 0.025:
                    period /= 2
                off = self._off(self.grid[-1], period, phase)
                agrees = abs(off) < OFF_GRID * period and abs(period / self._period - 1) < 0.04
                self._odd = 0 if agrees else self._odd + self._firm
                if agrees:
                    # A few hits show where the beat is, not its tempo.
                    self._period += NUDGE * (period - self._period) if self._firm else 0
                elif self._odd >= PATIENCE:
                    keep = [b for b in self.grid if b < edge - SPAN_S / 2]
                    self._period, self._odd = period, 0
                    self._bar[:] = self._strong[:] = 0  # the count may not run on
                    first = keep[-1] if keep else 0.0
                    first -= self._off(first, period, phase)
                    if keep:
                        first += period if first - keep[-1] < period / 2 else 0
                    self.grid = keep + [first]
                    seen = period, phase
                else:
                    seen = None
                if agrees:
                    seen = period, phase
            else:
                self._period = period
                # Back to the start of the span: those beats are still to be heard.
                since = max(0.0, edge - SPAN_S)
                self.grid = [phase + period * np.ceil((since - phase) / period)]
        while self.grid and self.grid[-1] + self._period < edge:
            beat = self.grid[-1] + self._period
            if seen is not None:
                beat -= NUDGE * self._off(beat, *seen)
            self.grid.append(float(beat))
        spare = len(self.grid) - 256
        if spare > 0:
            del self.grid[:spare]
            self._origin += spare

        self._judge_bar(edge)

    def _judge_bar(self, edge: float) -> None:
        """Which beat starts the bar: kicks fall on it, snares don't, and the bass or the chord changes there.
        And whether every other beat has neither, when the music is felt at half the tempo."""
        self._judged = max(self._judged, self._origin)
        while self._judged - self._origin + 1 < len(self.grid) and self.grid[self._judged - self._origin + 1] + 0.1 < edge:
            i = self._judged - self._origin
            a, b = (int((t - LATE_S) * HOPS) - self._first for t in self.grid[i:i + 2])
            self._judged += 1
            if a < 10 or b - a < 12:
                continue
            levels = self._levels
            struck = np.maximum(0, levels[a - 2:a + 8].max(axis=0) - levels[a - 10:a - 3].mean(axis=0))
            # What lasts from this beat to the next, whatever is struck in between.
            tone = np.log1p(200 * np.median(levels[a + 8:b - 2, :LEADS - 1], axis=0))
            seen = np.array([struck[:len(KICK)].max(), struck[LEADS - 1], 0 if self._tone is None else np.abs(tone - self._tone).sum()])
            self._tone = tone
            self._usual += 0.1 * (seen - self._usual)
            kick, snare, change = np.minimum(3, seen / np.maximum(self._usual, 1e-6))
            self._bar *= BAR_KEEP
            self._bar[(self._judged - 1) % (2 * BAR)] += kick - snare + 2 * change
            self._strong *= BAR_KEEP
            # Against the hardest hits, and squared: hats leak into the snare's band on every beat.
            self._hardest = np.maximum(seen[:2], 0.98 * self._hardest)
            self._strong[(self._judged - 1) % 2] += (seen[:2] / np.maximum(self._hardest, 1e-6)) ** 2
            self.settled += 1
            struck_by = self._strong[self._strong.sum(axis=1).argmax()]
            hollow = self._strong.max(axis=1).min() / max(struck_by.sum(), 1e-6)
            if struck_by[0] < struck_by[1] / 2:
                hollow = 1.0                        # snares alone: the kick between them is only hard to hear
            if self.settled >= SETTLED and not self.corrected and 60 / self._period / 2 >= SLOWEST / 2:
                times = 0.5 if hollow < (HOLLOW if self.times == 1 else SOLID) else 1.0
                self._hollow = self._hollow + 1 if times != self.times else 0
                if self._hollow >= (1 if self.settled <= BAR_FIRST else BAR_HOLD):
                    self.times, self._hollow = times, 0
            count, first = 2 * BAR if self.times < 1 else BAR, self.settled <= BAR_FIRST
            sums, now = self._bar.reshape(-1, count).sum(axis=0), int(self.one) % count
            best = int(sums.argmax())
            lead = 0 if first else BAR_LEAD * (1 - BAR_KEEP ** self.settled) / (1 - BAR_KEEP) / count
            self._better = self._better + 1 if best != now and sums[best] - sums[now] >= lead else 0
            if self._better >= (BAR_SURE if first else BAR_HOLD) and not self.told:
                self.one, self._better = float(best), 0

    @staticmethod
    def _off(at: float, period: float, phase: float) -> float:
        """How far `at` is after the nearest seen beat."""
        return (at - phase + period / 2) % period - period / 2

    def at(self, sample: float) -> Optional[Beat]:
        """Where in the beat this sample is, or None when no beat is known there."""
        t, grid = (sample - self.start) / self.rate, self.grid
        if self.tapped is not None:
            first, period = self.tapped
            return Beat((t - first) / period, 60 / period)
        if not grid or t < grid[0] - self._period or t > grid[-1] + COAST_S:
            return None
        i = int(np.searchsorted(grid, t, "right")) - 1
        if i < 0:
            at = (t - grid[0]) / self._period
        elif i + 1 < len(grid):
            at = i + (t - grid[i]) / (grid[i + 1] - grid[i])
        else:
            at = i + (t - grid[i]) / self._period
        return Beat(self._origin + at, 60 / self._period)

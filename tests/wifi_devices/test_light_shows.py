"""
Light shows (modules/light_shows.py) and the desk that plays them (modules/light_desk.py), on its
own and with generated music going through the beat finder.
"""

from __future__ import annotations

import itertools
import json
import tempfile
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from beat_tracks import HZ, _put, track
from harness import Checker

from modules import hue_music as M
from modules import hue_presets as P
from modules import light_desk as D
from modules import light_shows as L
from modules.beat_tracker import BeatTracker

DT = 1 / M.RATE
SHOW = {**L.DEFAULT, "preset": "party"}


def most_flashes(levels) -> int:
    """The most rises of a tenth or more begun in any second, however slowly they climb."""
    ups, low, rising = [], levels[0], False
    for i, (a, b) in enumerate(zip(levels, levels[1:])):
        if b < a:
            low, rising = b, False
        elif b - low >= 0.1 and not rising:
            ups.append(i)
            rising = True
    return max((sum(k <= u < k + M.RATE for u in ups) for k in ups), default=0)


class Stage:
    """A desk and seven zones, moved on a frame at a time at a steady tempo."""

    def __init__(self, bpm=128.0, full=1.0, **show):
        self.now = 0.0
        self.desk, self.calm = D.Desk(lambda: self.now), D.Calm()
        self.show, self.bpm, self.full, self.pos = {**SHOW, **show}, bpm, full, 0.0
        self.seen = []                      # (beat, pattern, preset, stride, levels, colours)

    def run(self, beats: float):
        end = self.pos + beats
        while self.pos < end - 1e-9:
            self.desk.turn(self.show, (self.pos, self.bpm), lambda: self.full, DT)
            zones = self.calm.hold(self.desk.colours(7, 1.0, 0.7, DT), self.now)
            self.seen.append((self.pos, self.desk.pattern, self.desk.preset, self.desk.stride, [z[0] for z in zones], [z[1:] for z in zones]))
            self.now += DT
            self.pos += DT * self.bpm / 60
        return self

    def changes(self, what=1):
        """The beat each change of pattern (1), colours (2) or pace (3) came on."""
        return [int(b[0]) for a, b in zip(self.seen, self.seen[1:]) if a[what] != b[what]]

    def patterns(self):
        return [k for k, _ in itertools.groupby(s[1] for s in self.seen)]

    def flashes(self, first=0.0):
        """The most in a second, over the zones."""
        return max(most_flashes([s[4][z] for s in self.seen if s[0] >= first]) for z in range(7))


def _patterns(c: Checker) -> None:
    c.section("the patterns")
    where = lambda pattern, at: tuple(i for i, z in enumerate(D.Rays.lit(at + 0.01, 7, pattern)) if z)
    c.check("every other zone, swapping", [where("swap", n) for n in range(3)] == [(0, 2, 4, 6), (1, 3, 5), (0, 2, 4, 6)])
    c.check("bursts from the middle", [where("burst", a) for a in (0.1, 0.5, 0.9, 1.5)] == [(3,), (2, 3, 4), (1, 2, 3, 4, 5), (0, 1, 5, 6)])
    c.check("chases", [where("chase", n) for n in range(3)] == [(0, 3, 6), (1, 4), (2, 5)])
    c.check("sweeps from both ends", [where("sweep", n) for n in range(4)] == [(0, 6), (1, 5), (2, 4), (3,)])
    ok = True
    for preset in P.PRESETS:
        colours = D.Rays.palette(P.palette(preset))
        for pattern, n in itertools.product(("swap", "burst", "chase", "sweep"), range(24)):
            rays = [colours[z[1] % len(colours)] for z in D.Rays.lit(n + 0.01, 7, pattern) if z]
            ok &= len(rays) == 1 or pattern == "burst" or all(a != b for a, b in zip(rays, rays[1:]))
    c.check("neighbouring rays differ in colour, in every preset", ok)

    def levels(pattern, at, **more):
        return [z[0] for z in D.Rays.drawn(at, 7, pattern, **more)]

    def top(pattern, at, **more):
        got = levels(pattern, at, **more)
        return got.index(max(got))
    c.check("a comet is at an end on every beat, and crosses between them",
            [top("comet", n + 0.001) for n in range(4)] == [0, 6, 0, 6] and [top("comet", k / 6 + 0.001) for k in range(6)] == list(range(6)))
    tail = levels("comet", 0.99)
    c.check("with a tail that fades behind it", tail[:6] == sorted(tail[:6]) and tail[1] < 0.2 < tail[4], tail)
    inward = [[i for i, l in enumerate(levels("collide", 2 + at)) if l > 0.6] for at in (0.01, 0.4, 0.7)]
    c.check("two comets come in from the ends", inward == [[0, 6], [1, 5], [2, 4]], inward)
    c.check("and burst in the middle on the beat, outwards", top("collide", 3.001) == 3 and min(levels("collide", 3.4)) > 0.35, levels("collide", 3.4))
    starts = [top("ripple", n + 0.001) for n in range(12)]
    c.check("ripples start on the beat, each somewhere else", all(a != b for a, b in zip(starts, starts[1:])) and len(set(starts)) >= 6, starts)
    big, small = [sum(l > 0.3 for l in levels("fireworks", 5.32, one=one)) for one in (True, False)]
    c.check("a big firework on the one, small ones between", big >= 5 and 1 <= small <= 2, (big, small))
    c.check("the meter reaches as far as the music is loud, under its peak", [round(l, 2) for l in levels("meter", 1, fill=3 / 7, peak=5 / 7)] == [0.9, 0.9, 0.9, 0.04, 0.04, 1.0, 0.04], levels("meter", 1, fill=3 / 7, peak=5 / 7))
    for zones, pattern, at in itertools.product((2, 3, 5, 10), L.PATTERNS, np.arange(0, 6, 0.13)):
        assert all(0 <= z[0] <= 1 for z in D.Rays.drawn(float(at), zones, pattern, True, 1.0, 1.0)), (zones, pattern, at)
    for pattern in list(L.PATTERNS)[4:]:
        s = Stage(120, beats=0, patterns=[pattern], pace="1").run(24)
        ups = [b[0] % 1 for a, b in zip(s.seen, s.seen[1:]) if a[0] > 4 and max(b[4]) - max(a[4]) > 0.12 or max(y - x for x, y in zip(a[4], b[4])) > 0.6]
        onbeat = [u for u in ups if min(u, 1 - u) < 0.14]
        c.check(f"{pattern}: something lands on the beats", len({round(s2[0]) for s2 in s.seen if s2[0] % 1 < 0.14}) > 20 and len(onbeat) >= (0 if pattern == "comet" else 8), (len(onbeat), len(ups)))
        raw = Stage(120, beats=0, patterns=[pattern], pace="1")
        raw.calm = SimpleNamespace(hold=lambda zones, now: zones)
        raw.run(24)
        cut = np.mean([abs(x - y) > 0.1 for a, b in zip(s.seen, raw.seen) for x, y in zip(a[4], b[4])])
        c.check(f"{pattern}: the flash limit leaves its shape alone", cut < 0.06, round(float(cut), 3))


def _order(c: Checker) -> None:
    c.section("how often, which and in what order")
    for beats in (1, 2, 4, 8, 16, 32):
        got = Stage(beats=beats, pace="1").run(4 * beats + 0.5).changes()
        c.check(f"every {beats}: the pattern changes on that beat", got == [beats, 2 * beats, 3 * beats, 4 * beats], got)
    c.check("never means never", not Stage(beats=0).run(200).changes())
    s = Stage(patterns=["sweep", "swap", "chase"]).run(16)
    c.check("only those ticked, in their order", s.patterns() == ["sweep", "swap", "chase", "sweep"], s.patterns())
    s = Stage(patterns=["burst"]).run(40)
    c.check("a single one stays", s.patterns() == ["burst"])
    s = Stage(shuffle=True).run(400)
    c.check("shuffled: never the same twice running, all of them in time, in no fixed order",
            len(s.changes()) == 99 and set(s.patterns()) == set(L.PATTERNS) and len(set(zip(s.patterns(), s.patterns()[1:]))) > 8)
    s = Stage(beats=0).run(5)
    s.show["patterns"] = ["chase"]
    c.check("unticked while it plays: gone on the next beat", s.run(2).changes() == [5] and s.desk.pattern == "chase", s.changes())
    s = Stage(beats=16, pace="1").run(6)
    s.show["beats"] = 2
    c.check("a new number of beats counts at once", s.run(3).changes()[0] == 6, s.changes())
    lit = [tuple(s[5][next(i for i, l in enumerate(s[4]) if l == max(s[4]))]) for s in Stage(pace="1", patterns=["swap", "sweep"]).run(64).seen]
    c.check("short turns still use every colour", len(set(lit)) >= 7, len(set(lit)))


def _pace(c: Checker) -> None:
    c.section("the pace")
    want = {"glide": 0, "4": 4, "2": 2, "1": 1}
    for pace, stride in want.items():
        s = Stage(pace=pace, beats=0, patterns=["swap"], bpm=100).run(33)
        ups = [b[0] for a, b in zip(s.seen, s.seen[1:]) if any(y - x > 0.5 for x, y in zip(a[4], b[4]))][1:]
        gaps = {round(b - a) for a, b in zip(ups, ups[1:])}
        c.check(f"{pace}: " + ("no flash at all" if not stride else f"a flash every {stride}, on the beat"),
                (not ups and s.flashes(4) <= 2 and min(min(x[4]) for x in s.seen[30:]) > 0.15) if not stride else gaps == {stride} and max(u % 1 for u in ups) < 0.12, (gaps, ups[:4]))
    for bpm, full, stride in ((70, 1.0, 0), (89, 1.0, 0), (90, 1.0, 2), (120, 1.0, 2), (121, 1.0, 1), (128, 0.6, 2), (128, 0.4, 0), (100, 0.4, 0)):
        got = Stage(bpm, full).run(6).desk.stride
        c.check(f"auto: {bpm} a minute, {full:.0%} full: {stride or 'glides'}", got == stride, got)
    s = Stage(128).run(9)
    s.full = 0.3
    s.run(10)
    s.full = 1.0
    s.run(9)
    c.check("it follows the music down and up again, at the start of a bar", s.changes(3) == [12, 20] and [x[3] for x in s.seen[::20]].count(0) > 0, s.changes(3))
    s = Stage(121).run(8)
    for wobble in (119.4, 121, 118.6, 120.4) * 3:
        s.bpm = wobble
        s.run(4)
    c.check("a tempo hovering about a limit doesn't change it back and forth", not s.changes(3), s.changes(3))
    s = Stage(200, pace="1", patterns=["swap"], beats=0).run(40)
    c.check("above 180 a minute rays change every second beat", s.desk._step == 2)
    s = Stage(100, 1.0, pace="glide", patterns=["swap"]).run(40)
    crest = [x[4].index(max(x[4])) for x in s.seen if x[0] >= 16]
    rounds = sum(a > b for a, b in zip(crest, crest[1:]))
    c.check("flow: a wave goes round every eight beats", rounds == 3 and set(crest) == set(range(7)), rounds)
    c.check("light and dark enough to see", all(max(x[4][z] for x in s.seen[-90:]) - min(x[4][z] for x in s.seen[-90:]) > 0.35 for z in range(7)))
    c.check("with no sudden step", max(abs(p - q) for a, b in zip(s.seen[9:], s.seen[10:]) for p, q in zip(a[4], b[4])) < 0.15)
    total = {near: np.mean([sum(x[4]) for x in s.seen if x[0] > 8 and (min(x[0] % 1, 1 - x[0] % 1) < 0.15) == near]) for near in (True, False)}
    c.check("brighter on the beat", total[True] > total[False] + 0.2, total)
    def swell(bass):
        desk = Stage(100, pace="glide").run(1).desk
        return max(z[0] for _ in range(15) for z in desk.colours(7, 1.0, 0.7, DT, bass))
    c.check("and with the bass", swell(1.0) > swell(0.0) + 0.12, (swell(1.0), swell(0.0)))
    s = Stage(100, 1.0, pace="glide").run(40)
    c.check("its colours move", len({tuple(x[5]) for x in s.seen[-60:]}) > 20)
    jump = max(abs(a - b) for x, y in zip(s.seen, s.seen[1:]) for p, q in zip(x[5], y[5]) for a, b in zip(p, q))
    c.check("and melts from one pattern to the next", jump < 0.12, jump)


def _drops(c: Checker) -> None:
    c.section("drops")
    def thinned(beats=16, then=1.0, act=lambda s: None, **show):
        s = Stage(128, **{"patterns": ["swap"], "beats": 0, **show}).run(8.5)
        act(s)
        s.full = 0.3
        s.run(beats)
        s.full = then
        return s.run(8)
    span = lambda s, a, b: [x for x in s.seen if a <= x[0] < b]
    s = thinned()
    late = span(s, 21, 24)
    c.check("while the music thins out the light narrows to the middle", all(max(x[4][0], x[4][1], x[4][5], x[4][6]) < 0.1 for x in late) and max(x[4][3] for x in late) > 0.15, late[-1][4])
    c.check("and dims", max(max(x[4]) for x in late) < 0.65)
    # Full again at 24.5, so the bar on 28.
    hit = span(s, 28, 28.7)
    c.check("then bursts across the whole strip on the bar", s.changes(3)[-1] == 28 and all(max(x[4][z] for x in hit) > 0.8 for z in range(7)), [max(x[4][z] for x in hit) for z in range(7)])
    c.check("never over three flashes a second", s.flashes() <= 3)
    quiet = thinned(60, 0.3)
    c.check("with no drop for eight bars, it opens out again", quiet.desk._thin is None and quiet.desk._narrow == 0 and max(x[4][0] for x in quiet.seen[-60:]) > 0.4)
    def leading(s):
        s.desk.mode = "cue"
    for name, was in (("a pace set by hand", thinned(pace="1")), ("DJ Manual", thinned(act=leading))):
        c.check(f"not with {name}", was.desk._dropped is None and was.desk._narrow == 0)
    def autopilot(s):
        s.desk.mode = "auto"
    c.check("but in Autopilot, whatever the show's pace", thinned(act=autopilot, pace="2").desk._dropped is not None)
    s = Stage(128).run(9)
    s.full = 0.0
    c.check("a track not yet known isn't a breakdown", s.run(8).desk._thin is None and s.desk.stride == 0)


def _dj(c: Checker) -> None:
    c.section("DJ mode")
    s = Stage(pace="1").run(5)
    s.desk.mode = "cue"
    now = s.desk.pattern
    c.check("cue: what is playing stays", s.run(40).patterns()[-1] == now and s.changes()[-1] == 4)
    s.desk.cue("pattern", "sweep")
    s.run(1)
    c.check("a cued pattern waits", s.desk.pattern == now and s.desk.status()["cued"] == {"pattern": "sweep"})
    s.run(4)
    c.check("and starts on the first beat of the next bar", s.changes()[-1] == 48 and s.desk.pattern == "sweep" and not s.desk.cued, s.changes())
    s.desk.cue("pattern", "chase")
    s.desk.cue("pattern", "chase")
    c.check("the same press again takes it back", s.run(8).desk.pattern == "sweep")
    s.desk.cue("pattern", "swap")
    s.desk.cue("preset", "ocean")
    s.run(4)
    c.check("two cues drop together", s.changes()[-1] == s.changes(2)[-1] and s.changes()[-1] % 4 == 0 and s.desk.preset == "ocean")
    s.desk.next()
    s.run(4)
    c.check("next: the one after, on the bar", s.desk.pattern == "burst" and s.changes()[-1] % 4 == 0)
    s.desk.cue("show", {"id": "show-1", **SHOW, "preset": "fire", "pace": "2", "patterns": ["chase"]})
    s.run(4)
    c.check("a whole show", (s.desk.pattern, s.desk.preset, s.desk.stride) == ("chase", "fire", 2))
    s.desk.leave()
    left = s.pos
    s.run(9)
    c.check("leaving brings the strip's own show back", s.desk.preset == "party" and s.desk.stride == 1 and sum(b > left for b in s.changes()) >= 2, (s.desk.preset, s.desk.stride, s.changes()))

    s = Stage(128).run(5)
    s.desk.mode = "auto"
    s.run(300)
    c.check("autopilot changes patterns and colours by itself", len(s.changes()) > 60 and len(set(x[2] for x in s.seen)) > 3)
    c.check("colours every sixteen bars, on the bar, never the seasonal ones", {b - a for a, b in zip(s.changes(2), s.changes(2)[1:])} == {64}
            and all(b % 4 == 0 for b in s.changes(2)) and not {x[2] for x in s.seen} & {"halloween", "christmas", "new_year"}, s.changes(2))
    s.full = 0.3
    c.check("and its pace with the music, whatever the show's own", s.run(8).desk.stride == 0)
    s.full = 1.0
    s.run(4 - s.pos % 4 + 0.5)
    n = int(s.pos)
    s.show["patterns"] = ["swap", "burst"]
    s.desk.cue("pattern", "sweep")
    s.run(4)
    c.check("a cue takes over", s.desk.pattern == "sweep")
    c.check("for four bars, however short a turn is", s.run(8).desk.pattern == "sweep" and s.run(8).desk.pattern in ("swap", "burst"), s.desk.pattern)
    s.desk.cue("pattern", "sweep")
    s.run(4)
    s.desk.hold = True
    c.check("or as long as it is held", s.run(40).desk.pattern == "sweep")
    s.desk.hold = False
    c.check("until released", s.run(5).desk.pattern != "sweep")

    s = Stage(120, beats=0, patterns=["swap"], pace="1").run(6)
    s.desk.mode = "cue"
    s.desk.cue("pattern", "chase")
    s.desk.go()
    c.check("Start now doesn't wait for the bar", s.run(0.2).desk.pattern == "chase" and not s.desk.cued)
    s.desk.go()
    s.run(0.2)
    s.desk.cue("pattern", "swap")
    c.check("and holds for nothing cued later", s.run(0.5).desk.pattern == "chase" and s.desk.cued)
    for show in ({"pace": "glide"}, {"pace": "auto"}):
        s = Stage(80, beats=0, patterns=["swap"], **show).run(8.5)
        quiet = [b[0] for a, b in zip(s.seen, s.seen[1:]) if a[0] > 4 and any(y - x > 0.3 for x, y in zip(a[4], b[4]))]
        s.desk.mode = "cue"
        s.desk.cue("pattern", "chase")
        s.run(12)
        ups = [b[0] for a, b in zip(s.seen, s.seen[1:]) if b[0] > 8.6 and any(y - x > 0.3 for x, y in zip(a[4], b[4]))]
        c.check(f"{show['pace']}: a gliding strip shows a cue in flashes, for one bar", not quiet and len({int(u) for u in ups}) >= 3 and 12 <= min(ups) and max(ups) < 16.2, ups)
    s = Stage(80, pace="glide").run(12)
    before = max(s.seen[-1][4])
    s.desk.blink()
    s.run(0.2)
    c.check("the strip answers a tap", max(max(x[4]) for x in s.seen[-3:]) > before + 0.15)
    s.run(1)
    c.check("and settles", max(s.seen[-1][4]) < before + 0.1)

    s = Stage(120, pace="1").run(8)
    s.desk.mode, s.desk.blackout = "cue", True
    s.run(0.2)
    c.check("blackout is at once", max(s.seen[-1][4]) == 0)
    s.now += D.GONE_S
    s.run(1)
    c.check("and ends when the DJ's page is gone", max(s.seen[-1][4]) > 0.1 and not s.desk.blackout)
    s = Stage(120, pace="glide").run(9)
    s.desk.mode, s.desk.build = "cue", -1
    s.desk.seen = 1e9
    s.run(20)
    tops = [max(max(x[4]) for x in s.seen if a <= x[0] < a + 4) for a in (12, 16, 20, 24)]
    c.check("a build-up starts on the bar and climbs for four", 0.3 < tops[0] < tops[1] < tops[2] < tops[3] <= 1 and s.desk.build is None or s.desk.build == 12, (tops, s.desk.build))
    s.run(4)
    c.check("then lets go", s.desk.build is None and s.desk.gain() == 1)
    s = Stage(128, pace="1").run(8)
    s.desk.mode, depth = "cue", []
    for v in np.linspace(0, 1, 41):
        s.desk.flash = float(v)
        s.run(1)
        depth.append((s.desk.depth, s.desk._step))
    c.check("the flash fader brings flashes in smoothly, then faster", depth[0] == (0, 4) and depth[-1] == (1, 1)
            and max(b[0] - a[0] for a, b in zip(depth, depth[1:])) < 0.1 and [k for k, _ in itertools.groupby(d[1] for d in depth)] == [4, 2, 1], depth[::8])
    s.desk.flash = None
    c.check("and lets go of them again", s.run(4).desk.depth == 1)
    s = Stage().run(4)
    s.desk.mode = "cue"
    s.desk.cue("preset", "ocean")
    s.desk.turn(s.show, None, lambda: 1, DT)
    c.check("with no beat to wait for, a cue starts at once", s.desk.preset == "ocean")


def _calm(c: Checker) -> None:
    c.section("never more than three flashes a second")
    worst = {}
    for bpm, pace, beats in itertools.product((60, 97, 128, 174, 181, 239), ("auto", "1", "2"), (1, 4)):
        worst[f"{bpm} {pace} {beats}"] = Stage(bpm, pace=pace, beats=beats, shuffle=True).run(60).flashes()
    c.check("at any tempo, pace and turn", max(worst.values()) <= 3, worst)
    rng, s = np.random.default_rng(5), Stage(174, pace="1", beats=1)
    s.desk.mode = "cue"
    for _ in range(400):                            # a DJ at every control at once
        d, pick = s.desk, rng.integers(10)
        if pick == 0:
            d.blackout = not d.blackout
        elif pick == 1:
            d.flash = float(rng.random())
        elif pick == 2:
            d.build = -1 if d.build is None else None
        elif pick == 3:
            d.cue("pattern", str(rng.choice(list(L.PATTERNS))))
        elif pick == 4:
            d.mode = str(rng.choice(["cue", "auto"]))
        elif pick == 5:
            s.pos += float(rng.random() * 3)        # This is 1
        elif pick == 6:
            s.bpm = float(rng.uniform(60, 240))
        elif pick == 7:
            d.go()
        elif pick == 8:
            for _ in range(6):                      # taps faster than the limit
                d.blink()
                s.run(0.3)
        else:
            d.next()
        d.seen = s.now
        s.run(float(rng.uniform(0.1, 1.5)))
    c.check("nor with every DJ control worked at once", s.flashes() <= 3, s.flashes())
    calm, climb = D.Calm(), []
    for i in range(300):                            # a climb too gentle for any one frame to be a rise
        climb.append(calm.hold([(0.09 * (i % 3), 0.3, 0.3)], i * DT)[0][0])
    c.check("a flash that climbs over several frames counts", most_flashes(climb) <= 3, most_flashes(climb))


def _library(c: Checker) -> None:
    c.section("colour sets and shows")
    def refused(call, *args):
        try:
            call(*args)
        except ValueError:
            return True
        return False
    with tempfile.TemporaryDirectory() as tmp:
        lib = L.Library(tmp)
        mine = lib.save_set("  Blue   and gold ", ["#0000FF", "#ffcc00"])
        c.check("a set of one's own, found like any preset", P.find(mine) == {"name": "Blue and gold", "colours": ["#0000ff", "#ffcc00"]}
                and any(p["id"] == mine and p["own"] for p in P.listed()))
        c.check("plays without music too", len(P.colours(mine, 1.0, 7, "slow", 1.0)) == 7)
        for bad in (["#0000ff"], ["#0000ff"] * 3, ["#0000ff"] * 8, ["blue", "red"], ["#000000", "#ffffff"], "#0000ff", None):
            c.check(f"refused: {bad}", refused(lib.save_set, "x", bad))
        c.check("and a set without a name", refused(lib.save_set, " ", ["#0000ff", "#ffcc00"]))
        lib.save_set("Ink", ["#0000ff", "#ffcc00", "#ff0000"], mine)
        c.check("renamed and changed, it is still the same one", P.find(mine)["name"] == "Ink" and len(P.OWN) == 1)
        show = {**SHOW, "preset": mine, "pace": "2", "beats": 8, "patterns": ["chase", "swap"]}
        key = lib.save_show("Friday", show)
        c.check("a show comes back whole", lib.show(key) == show)
        for k, v in (("pace", "3"), ("beats", 3), ("beats", True), ("patterns", []), ("patterns", ["swap", "swap"]), ("patterns", ["strobe"]), ("patterns", [["swap"]]), ("preset", "nope"), ("shuffle", 1)):
            c.check(f"refused: {k} {v}", refused(lib.save_show, "x", {**show, k: v}))
        c.check("a set that a show uses stays", refused(lib.delete_set, mine, []) and mine in P.OWN)
        again = L.Library(tmp)
        c.check("all there after a restart", again.show(key) == show and P.find(mine)["name"] == "Ink")
        again.delete_show(key)
        c.check("and one a strip is set to", refused(again.delete_set, mine, [mine]))
        again.delete_set(mine, [])
        c.check("otherwise gone", not P.OWN and json.loads((Path(tmp) / "light_shows.json").read_text()) == {"sets": {}, "shows": {}})
        c.check("a built-in set can't be written over", refused(again.save_set, "x", ["#0000ff", "#ffcc00"], "party"))
    L.Library("no such folder")


class Listener:
    """Listening, fed as the speakers' buffer is, 2.5 s ahead, on a clock of its own."""

    def __init__(self, sound):
        self.now, self._sound = 0.0, sound
        self.ears = M.Listening.__new__(M.Listening)
        self.ears.sound = SimpleNamespace(rate=HZ)
        self.ears._trackers, self.ears._loud, self.ears._heard = [BeatTracker(HZ)], deque(maxlen=1000), None
        self._fed = 0

    def to(self, t: float):
        while self._fed < min(len(self._sound), int((t + 2.5) * HZ)):
            block = self._sound[self._fed:self._fed + HZ // 4]
            self.ears._measure(self._fed, block[:, None])
            self.ears._trackers[0].feed(block)
            self._fed += len(block)
        self.now = t
        self.ears._heard = (t, int(t * HZ))
        return self.ears


def play(sound, act=lambda t, ears, desk: None, **show):
    """[(when, beat in the bar's count, stride, depth, levels)] of a strip following it."""
    at = Listener(sound)
    desk, calm, out = D.Desk(lambda: at.now), D.Calm(), []
    clock, M.time = M.time, SimpleNamespace(monotonic=lambda: at.now)
    try:
        for i in range(int((len(sound) / HZ - 1) * M.RATE)):
            ears = at.to(i * DT)
            act(at.now, ears, desk)
            moment = ears.bar()
            desk.turn({**SHOW, **show}, moment, ears.full, DT)
            zones = calm.hold(desk.colours(7, 1.0, 0.7, DT), at.now)
            out.append((at.now, moment and moment[0], desk.stride if moment else 0, desk.depth, [z[0] for z in zones]))
    finally:
        M.time = clock
    return out


def rises(seen, first, last):
    return [b[0] for a, b in zip(seen, seen[1:]) if first <= b[0] < last and any(y - x > 0.3 for x, y in zip(a[4], b[4]))]


def _music(c: Checker) -> None:
    c.section("with music")
    if M.EqChain is None:
        return print("  skipped (no zmm_eq wheel)")
    slow = play(track(70, 24, "rock", seed=1)[0])
    c.check("a slow track glides from start to end", not rises(slow, 0, 24) and any(s[1] is not None for s in slow), rises(slow, 0, 24)[:4])
    mid = play(track(100, 24, seed=1)[0], beats=0, patterns=["swap"])
    gaps = np.diff(rises(mid, 10, 24))
    c.check("one at 100 a minute flashes every second beat", len(gaps) > 5 and abs(np.median(gaps) - 1.2) < 0.08, list(gaps))
    sound, beats = track(128, 40, "break", seed=2)            # drums out from 16 to 24 s
    fast = play(sound, beats=0, patterns=["swap"])
    on = rises(fast, 8, 15.5)
    late = [min(abs(t - b) for b in beats) for t in on]
    c.check("a fast, full one flashes on every beat", len(on) >= 14 and max(late) < 0.08, (len(on), max(late, default=None)))
    c.check("glides through the breakdown", not rises(fast, 18, 23.5), rises(fast, 18, 23.5))
    drop = next(b for b in beats if b >= 24)
    back = next((s[0] for s in fast if s[0] > 20 and s[2]), None)
    # The kicks on one and three are alike here, so the bar may be counted from either.
    half = 2 * 60 / 128
    c.check("and comes in with the drop, on its bar", back is not None and min(abs(back - drop), abs(back - drop - half)) < 0.15 and bool(rises(fast, back, back + 1.1)), (back, drop))
    c.check("never more than three flashes a second", max(most_flashes([s[4][z] for s in p]) for p in (slow, mid, fast) for z in range(7)) <= 3)

    c.section("slow music taken for fast")
    for kind, bpm in (("rock", 62), ("rock", 70), ("rock", 80), ("half", 140), ("half", 150), ("floor", 124), ("floor", 140), ("rock", 128), ("buried", 128), ("muddy", 123)):
        felt = bpm / 2 if kind == "half" else bpm
        got = []
        play(track(bpm, 22, kind, seed=4)[0], lambda t, ears, desk: got.append(ears.bar()) if 20 <= t < 20 + DT else None)
        c.check(f"{kind}, {bpm} a minute, is counted at {felt:g}", got[0] is not None and abs(got[0][1] / felt - 1) < 0.02, got)

    c.section("the start of the bar")
    def bars(kind, bpm, seed, bass):
        sound, beats = track(bpm, 30, kind, seed=seed)
        sound = sound.copy()
        for k in range(0, len(beats), 4) if bass else ():       # a new bass note each bar
            t = np.arange(int(240 / bpm * HZ)) / HZ
            _put(sound, beats[k], 0.12 * np.sin(2 * np.pi * (55, 82, 62, 98)[k // 4 % 4] * t))
        at = Listener(sound)
        ears, clock = at.to(25), M.time
        M.time = SimpleNamespace(monotonic=lambda: at.now)
        try:
            pos, counted = ears.bar()
        finally:
            M.time = clock
        true = np.interp(25, beats, np.arange(len(beats)))
        return round(pos * bpm / counted - true) % 4
    found = {(k, b, s): bars(k, b, s, True) for k, b, s in (("floor", 124, 1), ("floor", 140, 2), ("rock", 100, 3), ("rock", 118, 4), ("half", 110, 5))}
    # A kick on one and three sounds alike: half a bar out is what This is 1 is for.
    c.check("found from the drums and the bass, and never on a snare", sum(v == 0 for v in found.values()) >= 3 and all(v % 2 == 0 for v in found.values()), found)
    def moves(kind, bpm, seed):
        """How often the count jumps once it has settled, in music with nothing to tell one from three."""
        sound, beats = track(bpm, 60, kind, seed=seed)
        sound, rng = sound.copy(), np.random.default_rng(seed)
        for k in range(0, len(beats), 2):
            t = np.arange(int(120 / bpm * HZ)) / HZ
            _put(sound, beats[k], 0.12 * np.sin(2 * np.pi * rng.choice([55, 62, 73, 82, 98]) * t))
        seen = [s[1] for s in play(sound, beats=0) if s[0] > 20 and s[1] is not None]
        return sum(abs(b - a) > 1.5 for a, b in zip(seen, seen[1:]))
    jumps = {(k, b, s): moves(k, b, s) for k, b, s in (("rock", 105, 1), ("rock", 74, 2), ("rock", 124, 3))}
    c.check("stays put in a track that doesn't make it clear", max(jumps.values()) <= 1, jumps)
    off = []
    def told(t, ears, desk):
        if 12 <= t < 12 + DT:
            before = ears.bar()[0]
            ears.this_is_one()
            off.append((before, ears.bar()[0]))
    seen = play(track(120, 20, seed=1)[0], told)
    c.check("This is 1 moves it to the beat being heard", min(off[0][1] % 4, 4 - off[0][1] % 4) <= 0.5, off)
    c.check("and it stays there", all(abs((b[1] - a[1]) - DT * 2) < 0.05 for a, b in zip(seen, seen[1:]) if a[0] > 12.1), off)

    c.section("tapping")
    def tapping(gap, kind="pads"):
        got = []
        def act(t, ears, desk):
            if 14 <= t < 14 + DT:
                said = ears.tap([(k - 7) * gap for k in range(8)])
                got.append((ears.bar(), ears._trackers[0].tapped is not None))
                assert said == ("used" if got[0][1] else "matched")
        play(track(120, 17, kind, seed=3)[0], act)
        return got[0]
    (pos, bpm), own = tapping(0.6)
    c.check("gives a beat to music without one", own and abs(bpm - 100) < 0.5 and abs(pos - 7) < 0.05, (pos, bpm))
    (_, bpm), own = tapping(0.51, "floor")
    c.check("near the found tempo, the found one is kept", not own and abs(bpm - 120) < 1, bpm)
    (_, bpm), own = tapping(1.0, "floor")
    c.check("at half of it, it is counted at half", not own and abs(bpm - 60) < 1, bpm)
    for bad in ([0, 1], [-2, -1.2, -0.9, 0], [0, 0, 0, 0], [-3, -2, -1, float("nan")], [-0.3, -0.2, -0.1, 0]):
        ears = Listener(np.zeros(HZ * 4, np.float32)).to(1)
        try:
            ears.tap(bad)
            c.check(f"{bad} refused", False)
        except ValueError:
            c.check(f"{bad} refused", True)


def run() -> Checker:
    c = Checker("light_shows")
    for part in (_patterns, _order, _pace, _drops, _dj, _calm, _library, _music):
        part(c)
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

"""The beat finder (modules/beat_tracker.py) on generated tracks of known tempo."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from beat_tracks import HZ, track
from harness import Checker

from modules import beat_tracker as T


def follow(sound, bpm, step=HZ // 2):
    """(when the tempo was first right and stayed so, how far each beat after 10 s is out in ms, the tempo, its bands)"""
    b, known, bands = T.BeatTracker(HZ), None, []
    for i in range(0, len(sound) - step, step):
        b.feed(sound[i:i + step])
        got = 60 / b._period if b._period else None
        right = got and min(abs(got / k - bpm) for k in (0.5, 1, 2)) < 1
        known = (known or (i + step) / HZ) if right else None
        bands.append(b.band)
    if known is None:
        return None, np.array([np.inf]), got, bands
    beat = 60 / bpm / (2 if got > bpm * 1.5 else 1)
    at = np.array([g for g in b.grid if g > max(10, known)])
    return known, np.abs((at + beat / 2) % beat - beat / 2) * 1000, got, bands


def run() -> Checker:
    c = Checker("beat_tracker")
    c.section("finding the beat")
    if T.EqChain is None:
        b = T.BeatTracker(HZ)
        b.feed(np.zeros(HZ, np.float32))
        c.check("without the equaliser there is no beat, and no error", b.at(0) is None)
        print("  the rest is skipped (no zmm_eq wheel)")
        return c
    jobs = [(kind, bpm) for kind in ("floor", "rock") for bpm in (70, 97, 123.3, 140, 180)]
    jobs += [("buried", 84.5), ("buried", 128), ("muddy", 97), ("muddy", 123.3), ("half", 110), ("half", 140), ("break", 110), ("break", 152)]
    sounds = {j: track(j[1], 34, j[0], seed=i, jitter_ms=4)[0] for i, j in enumerate(jobs)}
    # The equaliser works outside the interpreter's lock.
    with ThreadPoolExecutor(min(6, os.cpu_count() or 1)) as pool:
        found = dict(zip(jobs, pool.map(lambda j: follow(sounds[j], j[1]), jobs)))
    for (kind, bpm), (known, out, got, _) in found.items():
        c.check(f"{kind}, {bpm} a minute: right within 10 s, and every beat within 50 ms", known is not None and known <= 10 and out.max() < 50, (known, got, out.max()))
    leads = lambda *kinds: {T.BANDS[b] for j, f in found.items() if j[0] in kinds for b in f[3] if b is not None}
    c.check("a buried kick is followed by its snare", bool(leads("buried") & set(T.SNARE)), leads("buried"))
    c.check("a clear kick by itself", leads("floor") <= set(T.KICK), leads("floor"))
    for kind in ("noise", "pads", "speech"):
        b = T.BeatTracker(HZ)
        b.feed(track(120, 25, kind, seed=3)[0])
        c.check(f"{kind}: no beat claimed", b.at(20 * HZ) is None)

    c.section("the grid")
    b = T.BeatTracker(HZ, 5 * HZ)
    sound = track(120, 30)[0]
    for i in range(0, len(sound), 9973):            # blocks of no particular size
        b.feed(sound[i:i + 9973])
    at = [b.at((5 + s) * HZ).at for s in (12.0, 12.25, 12.5, 20.0)]
    near = [(a - at[0]) for a in at]
    c.check("counts beats from the track's own start", np.allclose(near, [0, 0.5, 1, 16], atol=0.06) and abs(at[0] - round(at[0])) < 0.06, near)
    c.check("knows the beats before the first look too", b.at(6 * HZ) is not None)
    c.check("and none before the track", b.at(2 * HZ) is None)
    quiet = np.zeros(20 * HZ, np.float32)
    b.feed(quiet)
    c.check("forgets the beat when the drums are long gone", b.at(b.end) is None)
    chains = [p for _, passes in b._chains for p in passes]
    c.check("every chain is its own", len({id(p) for p in chains}) == len(T.BANDS) * T.PASSES)
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

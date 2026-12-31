"""Generated music of known tempo, for the beat tests."""

import numpy as np

HZ = 44100


def _put(out, at, hit):
    i = int(round(at * HZ))
    if 0 <= i < len(out):
        n = min(len(hit), len(out) - i)
        out[i:i + n] += hit[:n]


def _env(seconds, fall):
    t = np.arange(int(seconds * HZ)) / HZ
    return t, np.exp(-t / fall)


def kick(level=0.7):
    t, e = _env(0.3, 0.09)
    return level * e * np.sin(2 * np.pi * (50 * t + 60 * 0.03 * (1 - np.exp(-t / 0.03))))


def snare(rng, level=0.35):
    t, e = _env(0.2, 0.05)
    noise = np.diff(rng.normal(0, 1, len(t) + 1)) * 0.5
    return level * e * (noise + 0.5 * np.sin(2 * np.pi * 190 * t))


def hat(rng, level=0.12):
    t, e = _env(0.06, 0.015)
    return level * e * np.diff(rng.normal(0, 1, len(t) + 3), 3) * 0.3


def track(bpm, seconds=40, kind="floor", seed=0, jitter_ms=0.0, start=0.0):
    """(sound, beat times). kinds: floor, rock, buried (syncopated weak kick under bass), muddy (kick smeared under a
    loud sub-bass, clearest higher up), half (hip-hop), break (drums out for 8 s), pads, noise, speech."""
    rng, n = np.random.default_rng(seed), int(seconds * HZ)
    out, t = np.zeros(n), np.arange(n) / HZ
    step = 60 / bpm
    beats = np.arange(start, seconds, step)
    move = lambda: rng.normal(0, jitter_ms / 1000)
    chord = lambda f, a: a * np.sin(2 * np.pi * f * t + 0.3 * np.sin(2 * np.pi * 0.2 * t))
    if kind == "noise":
        return rng.normal(0, 0.2, n).astype(np.float32), beats
    if kind == "speech":                      # syllables of no fixed spacing
        at = 0.0
        while at < seconds:
            tt, e = _env(rng.uniform(0.08, 0.3), 0.1)
            f = rng.uniform(110, 220)
            _put(out, at, rng.uniform(0.1, 0.4) * np.sin(np.pi * np.linspace(0, 1, len(tt))) * sum(np.sin(2 * np.pi * f * k * tt) / k for k in range(1, 12)))
            at += rng.gamma(4, 0.07)
        return out.astype(np.float32), beats
    for f, a in ((220, 0.05), (277, 0.04), (330, 0.04), (660, 0.02)):
        out += chord(f, a)
    if kind == "pads":
        return (out * (1 + 0.5 * np.sin(2 * np.pi * 0.13 * t))).astype(np.float32), beats
    for i, b in enumerate(beats):
        if kind == "break" and 16 < b < 24:
            continue
        at, bar = b + move(), i % 4
        if kind in ("floor", "break"):
            _put(out, at, kick())
        elif kind == "muddy":
            _put(out, at, kick(0.25))
            tt, e = _env(0.03, 0.006)
            _put(out, at, 0.3 * e * np.sin(2 * np.pi * 700 * tt))
        elif kind == "rock" and bar in (0, 2):
            _put(out, at, kick())
            if bar == 2 and i % 8 == 2:
                _put(out, at + step / 2, kick(0.5))
        elif kind == "half" and bar == 0:
            _put(out, at, kick())
            _put(out, at + step * 1.5, kick(0.6))
        if kind == "buried":
            _put(out, b + step * rng.choice([0, 0.25, 0.5, 0.75]), kick(0.12))
        if kind in ("floor", "rock", "buried", "break") and bar in (1, 3):
            _put(out, at, snare(rng))
        if kind == "half" and bar == 2:
            _put(out, at, snare(rng))
        for k in range(2):
            _put(out, b + step * k / 2 + move(), hat(rng))
    if kind in ("buried", "muddy", "rock"):
        # A bass line that moves off the beat.
        at = 0.0
        while at < seconds:
            long = step * rng.choice([0.75, 1.5, 2.25])
            tt = np.arange(int(long * HZ)) / HZ
            f = rng.choice([41, 49, 55, 65, 73])
            e = np.minimum(1, tt / 0.02) * np.minimum(1, (tt[-1] - tt) / 0.02) if len(tt) else tt
            _put(out, at, {"muddy": 0.45, "buried": 0.3, "rock": 0.12}[kind] * e * np.sin(2 * np.pi * f * tt))
            at += long
    return out.astype(np.float32), beats

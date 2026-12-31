"""
OpenZone: a speaker whose position reports are noisy is not chased
(open-zone.md §7.1).

The real `_stream_monitor` runs on a virtual clock against a simulated speaker:
its lag is a free-running clock less every deliberate move the loop made, and
each reading adds Gaussian report noise. The serve loop's slew drain is the
only part modelled here.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import tempfile
import time

from harness import Checker, REPO  # noqa: F401  (REPO sets sys.path)

from modules.media import cast_sync as cs
from modules.media.cast_sync import OpenZone, _Stream, RATE

SEEDS = range(6)
SETTLE_S = 300.0
RUN_S = 2400.0
READS_S = 0.6            # three status reads per poll
WIIM, QUIET = 0.030, 0.010


class _Clock:
    def __init__(self):
        self.now = 1000.0
        self.on_advance = None

    def monotonic(self) -> float:
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)

    async def sleep(self, s: float) -> None:
        if self.on_advance:
            self.on_advance(s)
        self.now += s
        await asyncio.sleep(0)


class _Aio:
    """asyncio with its sleep on the virtual clock."""

    def __init__(self, clock: _Clock):
        self.sleep = clock.sleep

    def __getattr__(self, name):
        return getattr(asyncio, name)


class _Source:
    delay_s = 4.0
    finished = False

    def __init__(self, clock: _Clock, epoch: float):
        self._clock, self._epoch = clock, epoch

    def latest_sample(self) -> int:
        return int((self._clock.now - self._epoch + self.delay_s) * RATE)

    def earliest_sample(self) -> int:
        return self.latest_sample() - 20 * RATE


async def _play(sigma: float, seed: int, *, start: float = 0.0,
                bump: float = 0.0, run_s: float = RUN_S,
                drift_ppm: float = 9.0):
    """``(corrections [(t, kind)], true offsets [(t, s)])`` of one session;
    ``bump`` is a real jump in the speaker's output at SETTLE_S."""
    clock, rnd = _Clock(), random.Random(seed)
    real_time, real_aio = cs.time, cs.asyncio
    cs.time, cs.asyncio = clock, _Aio(clock)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            z = OpenZone(None, {
                k: f"{tmp}/{k}.json" for k in (
                    "trims_file", "model_trims_file", "groups_file",
                    "model_file", "trim_graph_file")})
            t0 = clock.now
            z.running, z._epoch, z._target_lag = True, t0 - 100.0, 11.0
            z._session_id = "test"
            z._source = _Source(clock, z._epoch)
            st = _Stream("w", "cast:w", "Speaker")
            st.connected, st.latency_s = True, 0.7
            st.pos = (clock.now - z._epoch - 11.0) * RATE
            z._streams["w"] = st
            made, track = [], []

            def true_offset() -> float:
                t = clock.now - t0
                return (start + drift_ppm * 1e-6 * t
                        + (bump if t >= SETTLE_S else 0.0) - st.moved_s)

            def advance(dt: float) -> None:
                if st.acquired and not any(k == "acquired" for _, k in made):
                    made.append((clock.now - t0, "acquired"))
                lim = dt * (st.slew_ppm or cs.STREAM_SLEW_GENTLE_PPM) * 1e-6
                rm = max(-lim, min(lim, st.slew_s))
                st.slew_s -= rm
                moved = rm + dt * st.rate_ppm * 1e-6
                st.moved_s += moved
                st.shift += moved * RATE
                st.pos += (dt + moved) * RATE
                track.append((clock.now - t0, true_offset()))
                if clock.now - t0 > run_s:
                    z.running = False

            async def measure(_st):
                await clock.sleep(READS_S)
                return z._target_lag + true_offset() + rnd.gauss(0.0, sigma)

            async def record(rows):
                made.extend((clock.now - t0, r["kind"]) for r in rows
                            if r["kind"] in ("slew", "resync"))

            clock.on_advance = advance
            z._measure_lag, z._record_samples = measure, record
            for sweep in ("_sweep_parked", "_sweep_inputs",
                          "_sweep_interrupted", "_sweep_silent"):
                setattr(z, sweep, lambda: None)
            await z._stream_monitor()
            return made, track
    finally:
        cs.time, cs.asyncio = real_time, real_aio


@contextlib.contextmanager
def _three_readings():
    """The loop with averaging off: every decision on three readings."""
    was = getattr(cs, "STREAM_AVG_MAX_POLLS", None)
    cs.STREAM_AVG_MAX_POLLS = 3
    try:
        yield
    finally:
        if was is None:
            del cs.STREAM_AVG_MAX_POLLS
        else:
            cs.STREAM_AVG_MAX_POLLS = was


def _sessions(sigma: float, **kw):
    return [asyncio.run(_play(sigma, s, **kw)) for s in SEEDS]


def _slews_per_10min(runs) -> float:
    n = sum(1 for made, _ in runs for t, k in made
            if k == "slew" and t > SETTLE_S)
    return n / len(runs) / ((RUN_S - SETTLE_S) / 600.0)


def _on_target(runs) -> float:
    xs = [abs(o) <= 0.020 for _, tr in runs for t, o in tr if t > SETTLE_S]
    return sum(xs) / len(xs)


def _joins(sigma: float, start: float, seeds=range(60)) -> list:
    """``(seconds until the speaker counts as in place, its true offset then)``
    per join; it is held silent for that long (_join_gain)."""
    out = []
    for s in seeds:
        made, track = asyncio.run(_play(sigma, s, start=start, run_s=180.0))
        t = next((t for t, k in made if k == "acquired"), float("inf"))
        out.append((t, next((o for at, o in track if at >= t), None)))
    return out


def _recovery_s(run) -> float:
    """From the jump until the speaker is first back within 50 ms."""
    return next((t for t, o in run[1] if t > SETTLE_S + 1.0
                 and abs(o) <= 0.050), float("inf")) - SETTLE_S


def run() -> Checker:
    c = Checker("zone_noisy_sensor")

    c.section("three readings chase a noisy speaker, as heard live")
    with _three_readings():
        before = _sessions(WIIM, start=0.036)
    c.check("about nine corrections in ten minutes",
            6.0 <= _slews_per_10min(before) <= 12.0, _slews_per_10min(before))

    c.section("averaging leaves a speaker that is in place alone")
    after = _sessions(WIIM, start=0.036)
    c.check("at most two corrections in ten minutes",
            _slews_per_10min(after) <= 2.0, _slews_per_10min(after))
    c.check("within 20 ms of the target 90% of the time",
            _on_target(after) >= 0.90, (_on_target(before), _on_target(after)))

    c.section("a noisy speaker joining a zone is not stepped back and forth, muted")
    st = _Stream("w", "cast:w", "Speaker")
    st.last_step_error = -0.052
    c.check("-52 ms then +31 ms, as heard live, is in place",
            OpenZone._step_reversed(st, 0.031))
    c.check("the same way again is not", not OpenZone._step_reversed(st, -0.045))
    c.check("nor is a large error", not OpenZone._step_reversed(st, 0.150))
    st.last_step_error = -0.358
    c.check("nor one after a large step", not OpenZone._step_reversed(st, 0.031))
    joins = _joins(WIIM, start=-0.052)
    held = sorted(t for t, _ in joins)
    c.check("nine joins in ten are heard within 40 s",
            held[int(len(held) * 0.9)] <= 40.0, held[-8:])
    c.check("none takes much over a minute", held[-1] <= 70.0, held[-1])
    off = max(abs(o) for _, o in joins if o is not None)
    c.check("and none is heard more than 60 ms out", off <= 0.060, off)

    c.section("a real jump is corrected as fast as with three readings")
    for bump in (0.150, 0.400, -0.250):
        kw = {"bump": bump, "run_s": 600.0}
        with _three_readings():
            was = [_recovery_s(r) for r in _sessions(WIIM, **kw)]
        now = [_recovery_s(r) for r in _sessions(WIIM, **kw)]
        c.check(f"{bump * 1000:+.0f} ms",
                sum(now) <= sum(was) + 5.0 * len(now) and max(now) <= 60.0,
                (was, now))

    c.section("a quiet speaker is handled exactly as before")
    with _three_readings():
        was = _sessions(QUIET, start=0.036, run_s=1200.0)
    now = _sessions(QUIET, start=0.036, run_s=1200.0)
    c.check("same corrections, same positions", was == now)

    return c


if __name__ == "__main__":
    run()

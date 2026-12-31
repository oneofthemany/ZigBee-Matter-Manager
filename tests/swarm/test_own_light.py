"""
A rule's own light must not end it.

    python3 tests/swarm/test_own_light.py

A light turned on because it was dark raises the sensor's reading, so "motion
and light level below N" would stop matching and its ELSE turn the light off
with someone still there. Real engine, fake devices.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import Checker  # noqa: E402
from test_multi_source import Dev, _attr, _engine, _rule, _update  # noqa: E402

MOTION = _attr("pir_detection", "eq", True)
DARK = _attr("illuminance", "lt", 11)


async def _play(conditions, *updates, logic="and", then="on", lux=6.0, steps=None):
    """The commands a rule sends as the sensor reports each update in turn."""
    devices = {"0xpir": Dev("Kitchen Motion", pir_detection=False, illuminance=lux),
               "0xlight": Dev("Kitchen Light")}
    e = _engine(devices)
    rule = _rule("0xpir", conditions, logic=logic, then=then, else_="off")
    if steps:
        rule["then_sequence"] = steps
    res = e.add_rule(rule)
    assert res["success"], res
    for u in updates:
        await _update(e, devices, "0xpir", **u)
    return devices["0xlight"].sent, e


async def _run(c: Checker) -> None:
    on, off = {"pir_detection": True}, {"pir_detection": False}
    bright, dark = {"illuminance": 20.0}, {"illuminance": 6.0}

    c.section("motion and dark")
    sent, e = await _play([MOTION, DARK], on, bright, dark, bright)
    c.check("the light stays on while there is motion", sent == ["on"], sent)
    held = [x for t in e.get_trace_log() for x in t.get("conditions", []) if x.get("held")]
    c.check("the trace says the reading was held", held and held[0]["actual_raw"] == "20.0", held)
    sent, _ = await _play([MOTION, DARK], on, bright, off)
    c.check("and goes off when the motion ends", sent == ["on", "off"], sent)
    sent, _ = await _play([MOTION, DARK], on, bright, off, on, dark)
    c.check("back before the reading falls: on once it does", sent == ["on", "off", "on"], sent)
    sent, _ = await _play([MOTION, DARK], on, off, lux=40.0)
    c.check("a bright room is left alone", sent == [], sent)
    nested = [{"type": "parallel", "branches": [
        [{"type": "command", "target_ieee": "0xlight", "command": "on"}],
        [{"type": "delay", "seconds": 1}]]}]
    sent, _ = await _play([MOTION, DARK], on, bright, steps=nested)
    c.check("a light turned on inside Together counts", sent == ["on"], sent)
    sent, _ = await _play([MOTION, DARK], on, bright, then="brightness")
    c.check("so does one turned on by brightness", sent == ["brightness"], sent)
    sent, _ = await _play([MOTION, _attr("illuminance", "lte", 11)], on, bright)
    c.check("at most works like below", sent == ["on"], sent)

    c.section("rules the hold leaves alone")
    sent, _ = await _play([DARK], bright, dark, bright)
    c.check("only a light level: brightness ends it", sent == ["on", "off"], sent)
    sent, _ = await _play([MOTION, DARK], on, bright, off, logic="or")
    c.check("any of: ends when neither holds", sent == ["on", "off"], sent)
    sent, _ = await _play([MOTION, _attr("illuminance", "gt", 11)], on, dark, lux=20.0)
    c.check("above: falling light ends it", sent == ["on", "off"], sent)
    sent, _ = await _play([MOTION, DARK], on, bright, then="close")
    c.check("a THEN that turns nothing on: brightness ends it", sent == ["close", "off"], sent)


def run() -> Checker:
    c = Checker("test_own_light")
    asyncio.run(_run(c))
    return c


if __name__ == "__main__":
    result = run()
    print(f"\n{result.passed} passed, {len(result.failures)} failed")
    sys.exit(1 if result.failures else 0)

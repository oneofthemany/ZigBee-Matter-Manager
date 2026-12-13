"""
Cooldown deferral tests.

    python3 tests/swarm/test_cooldown_deferral.py

A motion sensor reports occupancy once and holds it, so a change the cooldown
blocks must be re-read when the cooldown ends rather than dropped. Real engine,
fake devices, real short timers (docs/automations.md, Cooldown).
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import Checker  # noqa: E402
from test_multi_source import _attr, _engine, _house, _rule, _update  # noqa: E402


def _motion_rule(cooldown=1):
    return {**_rule("0xpir", [_attr("occupancy", "eq", True)], else_="off"),
            "cooldown": cooldown}


def _results(e, rid, phase):
    return [t["result"] for t in e.get_trace_log(rid) if t.get("phase") == phase]


async def _cleared_in_cooldown(c, e, devices, rid):
    """On, wait out the cooldown, then clear: ELSE fires and starts a cooldown."""
    await _update(e, devices, "0xpir", occupancy=True)
    await asyncio.sleep(1.1)
    await _update(e, devices, "0xpir", occupancy=False)
    c.check("the clear runs ELSE", devices["0xlight"].sent == ["on", "off"],
            devices["0xlight"].sent)


async def _run(c: Checker) -> None:
    c.section("motion inside the cooldown fires when it ends")
    devices = _house()
    e = _engine(devices)
    rid = e.add_rule(_motion_rule())["rule"]["id"]
    light = devices["0xlight"]
    await _cleared_in_cooldown(c, e, devices, rid)
    await asyncio.sleep(0.3)
    await _update(e, devices, "0xpir", occupancy=True)
    c.check("walking back in does not fire inside the cooldown",
            light.sent == ["on", "off"], light.sent)
    c.check("the rule is not recorded as matched", e._rule_states.get(rid) == "unmatched",
            e._rule_states.get(rid))
    c.check("the trace says deferred", "DEFERRED" in _results(e, rid, "cooldown"),
            _results(e, rid, "cooldown"))
    c.check("a re-check is scheduled", rid in e._cooldown_timers, e._cooldown_timers)
    await asyncio.sleep(1.1)
    c.check("with no further update THEN fires once the cooldown ends",
            light.sent == ["on", "off", "on"], light.sent)
    c.check("and the rule is matched", e._rule_states.get(rid) == "matched")
    c.check("and no timer is left", rid not in e._cooldown_timers, e._cooldown_timers)
    await asyncio.sleep(1.2)
    c.check("it does not fire twice", light.sent == ["on", "off", "on"], light.sent)

    c.section("a held value repeated during the deferral changes nothing")
    devices = _house()
    e = _engine(devices)
    rid = e.add_rule(_motion_rule())["rule"]["id"]
    light = devices["0xlight"]
    await _cleared_in_cooldown(c, e, devices, rid)
    await asyncio.sleep(0.2)
    await _update(e, devices, "0xpir", occupancy=True)
    await asyncio.sleep(0.2)
    await _update(e, devices, "0xpir", occupancy=True, illuminance=3)
    await asyncio.sleep(1.0)
    c.check("THEN fires once", light.sent == ["on", "off", "on"], light.sent)

    c.section("gone again before the cooldown ends: nothing fires")
    devices = _house()
    e = _engine(devices)
    rid = e.add_rule(_motion_rule())["rule"]["id"]
    light = devices["0xlight"]
    await _cleared_in_cooldown(c, e, devices, rid)
    await asyncio.sleep(0.2)
    await _update(e, devices, "0xpir", occupancy=True)
    await asyncio.sleep(0.2)
    await _update(e, devices, "0xpir", occupancy=False)
    await asyncio.sleep(1.0)
    c.check("no THEN and no second ELSE", light.sent == ["on", "off"], light.sent)
    c.check("the rule stays unmatched", e._rule_states.get(rid) == "unmatched")

    c.section("a cooldown of 0 never defers")
    devices = _house()
    e = _engine(devices)
    rid = e.add_rule(_motion_rule(cooldown=0))["rule"]["id"]
    light = devices["0xlight"]
    await _update(e, devices, "0xpir", occupancy=True)
    await _update(e, devices, "0xpir", occupancy=False)
    await _update(e, devices, "0xpir", occupancy=True)
    c.check("every change fires at once", light.sent == ["on", "off", "on"], light.sent)
    c.check("no timer", rid not in e._cooldown_timers)

    c.section("a momentary trigger keeps the plain block")
    devices = _house()
    e = _engine(devices)
    rid = e.add_rule({**_rule("0xbtn", [_attr("action", "eq", "single")]),
                      "cooldown": 1})["rule"]["id"]
    light = devices["0xlight"]
    await _update(e, devices, "0xbtn", action="single")
    await _update(e, devices, "0xbtn", action="single")
    c.check("the second press is blocked, not deferred",
            light.sent == ["on"] and "BLOCKED" in _results(e, rid, "cooldown")
            and rid not in e._cooldown_timers,
            (light.sent, _results(e, rid, "cooldown")))
    await asyncio.sleep(1.2)
    c.check("and does not fire later", light.sent == ["on"], light.sent)

    c.section("disabling or deleting a rule drops its pending re-check")
    for how in ("disable", "delete"):
        devices = _house()
        e = _engine(devices)
        rid = e.add_rule(_motion_rule())["rule"]["id"]
        await _cleared_in_cooldown(c, e, devices, rid)
        await _update(e, devices, "0xpir", occupancy=True)
        task = e._cooldown_timers.get(rid)
        if how == "disable":
            e.update_rule(rid, {"enabled": False})
        else:
            e.delete_rule(rid)
        await asyncio.sleep(0)
        c.check(f"{how}: the timer is cancelled",
                task is not None and task.cancelled() and rid not in e._cooldown_timers,
                (task, e._cooldown_timers))
        await asyncio.sleep(1.1)
        c.check(f"{how}: nothing fires", devices["0xlight"].sent == ["on", "off"],
                devices["0xlight"].sent)


def run() -> Checker:
    c = Checker("test_cooldown_deferral")
    asyncio.run(_run(c))
    return c


if __name__ == "__main__":
    result = run()
    print(f"\n{result.passed} passed, {len(result.failures)} failed")
    sys.exit(1 if result.failures else 0)

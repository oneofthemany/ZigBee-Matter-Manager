"""
Light suggestions name lights only, and brightness reaches each target on its own scale.

    python3 tests/swarm/test_light_targets.py

docs/swarm-intelligence.md, "Which devices are lights".
"""

from __future__ import annotations

import sys
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import (  # noqa: E402
    DIMMER_COMMANDS, ONOFF_COMMANDS, Checker, FakeCapabilities, FakeDevice,
)

from modules.nl_automations import NLAutomationParser  # noqa: E402
from modules.swarm import suggestions as sg  # noqa: E402
from modules.swarm.dedupe import _walk_steps  # noqa: E402
from modules.swarm.network import describe_network  # noqa: E402
from modules.swarm.stigmergy import get_stigmergy_store  # noqa: E402

ROOMS = {"kitchen": "Kitchen"}
PATTERNS = get_stigmergy_store().all()


def _dev(ieee, name, state, commands, caps):
    return FakeDevice(ieee, name, state, commands=commands, capabilities=FakeCapabilities(caps))


DEVICES = {d.ieee: d for d in (
    _dev("motion", "Motion", {"occupancy": False, "illuminance_lux": 4}, None,
         ["motion_sensor", "occupancy_sensing", "illuminance_sensor"]),
    _dev("leak", "Leak", {"water_leak": False}, None, ["water_leak"]),
    _dev("button", "Button", {"action": "single"}, None, ["button"]),
    _dev("lamp1", "Lamp 1", {"state": "OFF", "brightness": 100}, DIMMER_COMMANDS,
         ["light", "on_off", "level_control"]),
    _dev("lamp2", "Lamp 2", {"state": "OFF", "brightness": 100}, DIMMER_COMMANDS,
         ["light", "on_off", "level_control"]),
    # A bulb that meters its energy, and one that only switches.
    _dev("meterbulb", "Metering Bulb", {"state": "OFF", "brightness": 100, "energy": 1.5},
         DIMMER_COMMANDS, ["light", "on_off", "level_control", "color_control", "metering"]),
    _dev("plainbulb", "Plain Bulb", {"state": "OFF"}, ONOFF_COMMANDS, ["light", "on_off"]),
    _dev("relay", "Socket Plain", {"state": "OFF"}, ONOFF_COMMANDS, ["switch", "on_off"]),
    _dev("plug", "Socket Metered", {"state": "OFF", "power": 3.0, "brightness": 254},
         DIMMER_COMMANDS, ["switch", "on_off", "level_control", "power_monitoring"]),
    _dev("ledsocket", "Socket LED", {"state": "OFF", "brightness": 254},
         DIMMER_COMMANDS, ["switch", "on_off", "level_control"]),
)}
LIGHTS = {"lamp1", "lamp2", "meterbulb", "plainbulb"}
SOCKETS = {"relay", "plug", "ledsocket"}
GROUPS = {"group:1": {"id": "group:1", "name": "Lamps", "members": ["lamp1", "lamp2"]}}


class _Engine:
    """What the typed-rule parser reads off the automation engine."""

    def get_all_devices_summary(self):
        return [{"ieee": "lamp1", "friendly_name": "Desk Lamp", "state_keys": ["state", "brightness"]},
                {"ieee": "motion", "friendly_name": "Hall Motion", "state_keys": ["occupancy"]},
                {"ieee": "group:1", "friendly_name": "Lounge Lights", "state_keys": [], "_is_group": True}]

    def get_actuator_devices(self):
        return [{"ieee": "lamp1", "commands": DIMMER_COMMANDS},
                {"ieee": "group:1", "commands": [{"command": "brightness", "endpoint_id": None}]}]

    def get_device_state(self, ieee):
        return {"attributes": [{"attribute": "occupancy", "type": "boolean"}] if ieee == "motion" else
                [{"attribute": "state", "type": "string"}]}


def _typed(text):
    rule = NLAutomationParser(_Engine()).parse(text).get("rule") or {}
    return [(s["target_ieee"], s.get("value")) for s in rule.get("then_sequence") or []
            if s.get("command") == "brightness"]


def run() -> Checker:
    c = Checker("test_light_targets")
    names = {i: d.friendly_name for i, d in DEVICES.items()}
    described = describe_network(DEVICES, names, {i: {"chamber": "kitchen"} for i in DEVICES},
                                 ROOMS)["devices"]
    kind = {d["ieee"]: d["device_class"] for d in described}
    built = sg.build(described, rules=[], rooms=ROOMS, names=names, patterns=PATTERNS,
                     groups=GROUPS)["suggestions"]

    c.section("what each device is comes from its own stack")
    for ieee, want in (("lamp1", "light"), ("meterbulb", "color_light"), ("plainbulb", "light"),
                       ("relay", "switch"), ("plug", "plug"), ("ledsocket", "switch")):
        c.check(f"{names[ieee]} is a {want}", kind[ieee] == want, kind[ieee])

    c.section("suggestions about lights")
    about = [s for s in built if "light" in s["title"].lower() or s["category"] == "lighting"]
    c.check("there are some", bool(about), len(about))
    wrong = [(s["title"], d["name"]) for s in about for d in s["devices"] if d["ieee"] in SOCKETS]
    c.check("none names a socket", not wrong, wrong)
    shown = {d["ieee"] for s in about if s["pattern_id"] == "presence_light_when_dark" for d in s["devices"]}
    c.check("occupied after dark offers every light", LIGHTS <= shown, LIGHTS - shown)
    loose = [p["id"] for p in PATTERNS if "light" in p["title"].lower()
             for slot in p["slots"].values()
             if slot.get("role") == "action" and {"plug", "switch"} & set(slot.get("device_class") or [])]
    c.check("no shipped light pattern accepts a plug or switch", not loose, loose)

    c.section("suggestions meant for sockets keep them")
    cut = {d["ieee"] for s in built if s["pattern_id"] == "leak_cut_power" for d in s["devices"]}
    c.check("cutting power on a leak offers every socket", SOCKETS <= cut, SOCKETS - cut)
    c.check("and no light", not (LIGHTS & cut), LIGHTS & cut)

    c.section("brightness, on each target's own scale")
    cards = [s for s in built if s["pattern_id"] == "night_path_light" and any(s["groups"].values())]
    c.check("the night path light offers the group", bool(cards),
            [(s["pattern_id"], s["groups"]) for s in built if s["pattern_id"] == "night_path_light"])
    if cards:
        pattern = next(p for p in PATTERNS if p["id"] == "night_path_light")
        slot = next(k for k, v in cards[0]["groups"].items() if v)
        rule = sg.recompile(pattern, cards[0], described, rooms=ROOMS, groups=GROUPS,
                            chosen_groups={slot: "group:1"})
        sent = {s["target_ieee"]: s["value"] for s in _walk_steps(rule["then_sequence"])
                if s.get("command") == "brightness"}
        c.check("a suggested 15% sends a group 38 of 254", sent.get("group:1") == 38, sent)
        rule = sg.recompile(pattern, cards[0], described, rooms=ROOMS, groups=GROUPS)
        each = {s["target_ieee"]: s["value"] for s in _walk_steps(rule["then_sequence"])
                if s.get("command") == "brightness"}
        c.check("and each light on its own 15", each == {"lamp1": 15, "lamp2": 15}, each)
    when = " when hall motion detects motion"
    for text, want in (("set the desk lamp to 50%", ("lamp1", 50)),
                       ("set the lounge lights to 50%", ("group:1", 127)),
                       ("set the desk lamp to 40", ("lamp1", 40)),
                       ("set the desk lamp to 200", ("lamp1", 100)),
                       ("set the lounge lights to 200", ("group:1", 200))):
        got = _typed(text + when)
        c.check(f"typed: {text}", got == [want], got)
    return c


if __name__ == "__main__":
    sys.exit(1 if run().failures else 0)

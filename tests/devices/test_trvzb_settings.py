"""
The shipped Sonoff TRVZB entry: its published attributes show by name, its
temporary mode is shown but never written, and the rest stay unnamed
(device-profiles.md, "Every writable attribute").
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

from harness import REPO, Checker

import modules.zigbee_cache as zigbee_cache
from device.discovery import DeviceDiscoveryProviderMixin
from modules import device_profiles, zmm_settings
from modules.device_profiles import normalise_profile

# As the valve lists them: attribute, type, value.
LISTED = [(0x0021, "uint8", 0), (0x6001, "int16", 1500), (0x6008, "uint8", 127), (0x600A, "int16", 1900),
          (0x600F, "uint32", 300), (0x6010, "uint16", 5), (0x6012, "int16", 0), (0x6013, "enum8", 1),
          (0x6014, "uint8", 0), (0x6015, "uint32", 1800), (0x6016, "int16", 2150), (0x6017, "uint8", 0)]
UNNAMED = {0x6001, 0x6008, 0x600A, 0x600F, 0x6010, 0x6012, 0x6013}
VALUES_ONLY = {"temporary_mode", "temporary_mode_duration", "timer_target_temperature"}


class _Cluster:
    def __init__(self):
        self.held = {}

    async def write_attributes_raw(self, attrs, mfr=None):
        self.held.update({a.attrid: int(a.value.value) for a in attrs})
        return [[NS(status=0)]]

    async def read_attributes_raw(self, attrs, manufacturer=None):
        return NS(status_records=[NS(attrid=a, status=0, value=NS(value=self.held.get(a))) for a in attrs])


def run() -> Checker:
    c = Checker("trvzb_settings")
    entry = normalise_profile(json.loads((REPO / "zmm_quirks" / "TRVZB.json").read_text()))
    facts = [{"endpoint_id": 1, "subject": f"attr:0xFC11/0x{a:04X}", "source": "answered",
              "value": json.dumps({"type": t, "acl": "RW", "value": v})} for a, t, v in LISTED]
    cluster = _Cluster()
    dev = NS(ieee="aa:bb:cc:00:00:00:40:01", state={}, handlers={}, _is_battery_powered=lambda: True,
             zigpy_dev=NS(endpoints={1: NS(in_clusters={0xFC11: cluster})}))
    saved = zigbee_cache.get_facts, zigbee_cache._db, device_profiles.profile_for_device
    zigbee_cache.get_facts, zigbee_cache._db = (lambda ieee: facts), object()
    device_profiles.profile_for_device = lambda d: entry
    try:
        schema = DeviceDiscoveryProviderMixin.get_device_config_schema(dev)
        named = {o["name"]: o for o in schema if o.get("group") != "unnamed"}
        c.section("n1, n2: five are named, seven stay unnamed")
        c.check("the published ones show by name", set(named) == VALUES_ONLY | {
            "smart_temperature_control", "screen_orientation"}, sorted(named))
        c.check("the rest stay unnamed", {o["attribute_id"] for o in schema if o.get("group") == "unnamed"} == UNNAMED)
        c.check("values read as a person reads them", (named["temporary_mode_duration"]["current_value"],
                named["timer_target_temperature"]["current_value"]) == (30, 21.5), named)
        labels = {o["value"]: o["label"] for o in named["smart_temperature_control"]["options"]}
        c.check("smart temperature control is Off at 0 and On at 2", labels == {0: "Off", 2: "On"}, labels)
        c.check("and says which settings stop applying", "opening limit" in named["smart_temperature_control"]["description"]
                and "accuracy" in named["smart_temperature_control"]["description"])

        c.section("n4: temporary mode is never written; smart temperature control is")
        c.check("only temporary mode is marked as values only",
                {n for n, o in named.items() if o.get("read_only")} == VALUES_ONLY)
        c.check("it is not offered as a command", zmm_settings.names(dev) == set(named) - VALUES_ONLY,
                zmm_settings.names(dev))
        got = asyncio.run(zmm_settings.apply_checked(dev, {"temporary_mode": 1, "temporary_mode_duration": 30}))
        got |= asyncio.run(zmm_settings.apply_raw_checked(dev, {"raw_1_fc11_6014": 1}))
        c.check("a write is refused by name and by raw id, and nothing is sent",
                set(got.values()) == {"failed"} and len(got) == 3 and not cluster.held, (got, cluster.held))
        got = asyncio.run(zmm_settings.apply_checked(dev, {"smart_temperature_control": 2, "screen_orientation": 2}))
        c.check("the other two are written", set(got.values()) == {"set"} and cluster.held == {0x6017: 2, 0x0021: 2},
                (got, cluster.held))
    finally:
        zigbee_cache.get_facts, zigbee_cache._db, device_profiles.profile_for_device = saved
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

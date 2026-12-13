"""
The Aqara handler uses only the 0xFCC0 attributes an endpoint lists.

Each Aqara EP carries its own attribute set (the aeu002 probe: ~45 on EP1,
none of 0x0200/0x0201), and zigpy's generic 0xFCC0 knows none of them, so the
poll raised KeyError(513) before sending anything. The 0xF7 struct's tag
layout also differs per model: aeu002 puts a float where the global map
expects the indicator mode.
"""

from __future__ import annotations

import asyncio
import struct
from types import SimpleNamespace as NS

from harness import Checker

from pathlib import Path

import modules.device_profiles as device_profiles
from handlers.aqara import AqaraManufacturerCluster, MultistateInputHandler
from modules.device_profiles import ProfileStore

REPO = Path(__file__).resolve().parents[2]
# The 0xF7 blob lumi.plug.aeu002 reported (observed in the live zigbee cache)
AEU002_F7 = bytes.fromhex(
    "032800052101000921000b0a2100000d23060000006410006510016610006820006920006a20006b20"
    "0095394c37093d9839000000009739f56a6a43")
# The same outlet idle (socket 2 and USB on, 0.2 W), from debug/packets_2026-12-13_54ef4410015a14eb.json
AEU002_F7_IDLE = bytes.fromhex(
    "0328000521b500092106110a2100000d23060000006410006510016610016820006920006a20006b20"
    "00953998d386419839000000009739e02e4a41")

# The 0xF7 and 0xDF blobs lumi.sensor_occupy.agl8 (FP300) reported (zigpy's attribute cache)
AGL8_F7 = bytes.fromhex("052101000a21529c0c200a0d232a4100001320001721960c1820641c1000642000652002672000")
AGL8_DF = bytes.fromhex("0323a40800000421cb00052108002923000000002a23000000002b21529c2c29beff"
                        "2d23000000002e23010600002f210100")

# EP1 of lumi.plug.aeu002, from data/probes/54ef4410015a14eb_20260927_131518.json
AEU002_EP1 = {0x0001, 0x0002, 0x0003, 0x0005, 0x0006, 0x0007, 0x0008, 0x0009, 0x000B,
              0x000C, 0x000E, 0x0012, 0x0013, 0x0014, 0x0016, 0x0020, 0x0021, 0x0080,
              0x0081, 0x00DA, 0x00DD, 0x00DE, 0x00DF, 0x00E5, 0x00E6, 0x00E8, 0x00EE,
              0x00F3, 0x00F5, 0x00F6, 0x00F7, 0x00FA, 0x00FC, 0x00FE, 0x00FF, 0x0700,
              0x0701, 0x0800, 0x0801, 0x0802, 0xFFF2}


class _Cluster:
    cluster_id = 0xFCC0

    def __init__(self, listed, values=None, answers_discovery=True):
        self.endpoint = NS(endpoint_id=1, in_clusters={})
        self.listed = sorted(listed)
        self.values = values or {}
        self.answers_discovery = answers_discovery
        self.sent: list = []

    def add_listener(self, _l):
        pass

    async def discover_attributes(self, start, count, manufacturer=None):
        self.sent.append(("discover", start, manufacturer))
        if not self.answers_discovery:
            raise asyncio.TimeoutError
        page = [a for a in self.listed if a >= start][:count]
        done = len([a for a in self.listed if a >= start]) <= count
        return NS(attribute_info=[NS(attrid=a, datatype=0x20) for a in page], discovery_complete=done)

    async def read_attributes_raw(self, attrs, manufacturer=None):
        self.sent.append(("read", list(attrs), manufacturer))
        return NS(status_records=[
            NS(attrid=a, status=0, value=NS(value=self.values[a])) if a in self.values
            else NS(attrid=a, status=0x86, value=None) for a in attrs])

    async def write_attributes_raw(self, attrs, manufacturer=None):
        self.sent.append(("write", [a.attrid for a in attrs], manufacturer))
        return [[NS(status=0)]]


class _Device:
    ieee = "54:ef:44:10:01:5a:14:eb"
    model = "lumi.plug.aeu002"

    def __init__(self, sleepy=False):
        # logical_type 2 + rx-off-when-idle = sleepy end device
        nd = NS(logical_type=2 if sleepy else 1, mac_capability_flags=0 if sleepy else 0x08)
        self.zigpy_dev = NS(node_desc=nd, model=self.model)
        self.state: dict = {}
        self.on_off = True     # the handler keys switch attributes off this

    def update_state(self, d, **_):
        self.state.update(d)


def _handler(listed=AEU002_EP1, values=None, sleepy=False, answers=True):
    dev = _Device(sleepy)
    cl = _Cluster(listed, values, answers)
    return AqaraManufacturerCluster(dev, cl), cl, dev


def _f7(*items) -> bytes:
    out = b""
    for tag, kind, val in items:
        out += bytes([tag]) + (b"\x39" + struct.pack("<f", val) if kind == "f"
                               else b"\x20" + bytes([val]))
    return out


def run() -> Checker:
    c = Checker("aqara_attributes")

    c.section("an EP that does not list a setting is never asked for it")
    h, cl, dev = _handler()
    asyncio.run(h.poll())
    c.check("discovery runs with the Aqara manufacturer code",
            any(s[0] == "discover" and s[2] == 0x115F for s in cl.sent), cl.sent)
    c.check("no read is sent for unlisted attributes (0x0201, 0x0200, ...)",
            not any(s[0] == "read" for s in cl.sent), cl.sent)
    names = [o["name"] for o in h.get_configuration_options()]
    c.check("power outage memory is not offered", "power_outage_memory" not in names, names)
    c.check("nothing unlisted is polled", h.get_pollable_attributes() == {},
            h.get_pollable_attributes())
    ok = asyncio.run(h.write_attribute(0x0201, 1))
    c.check("a write to an unlisted attribute is refused without traffic",
            ok is False and not any(s[0] == "write" for s in cl.sent), cl.sent)

    c.section("a listed setting is read by id, past zigpy's schema")
    h, cl, dev = _handler(listed=AEU002_EP1 | {0x0201}, values={0x0201: 1})
    asyncio.run(h.poll())
    reads = [s for s in cl.sent if s[0] == "read"]
    c.check("only the listed attribute is read, with the manufacturer code",
            reads == [("read", [0x0201], 0x115F)], cl.sent)
    c.check("and its value lands in state", dev.state.get("power_outage_memory") is True,
            dev.state)
    c.check("and it is offered", "power_outage_memory" in
            [o["name"] for o in h.get_configuration_options()])

    c.section("devices whose list we cannot learn keep the old behaviour")
    for label, kw in (("a sleepy device is not asked", {"sleepy": True}),
                      ("a device that ignores discovery", {"answers": False})):
        h, cl, dev = _handler(**kw)
        asyncio.run(h._learn_supported())
        c.check(f"{label}: every setting is still offered",
                "power_outage_memory" in [o["name"] for o in h.get_configuration_options()])
    h, cl, _ = _handler(sleepy=True)
    asyncio.run(h._learn_supported())
    c.check("a sleepy device gets no discovery traffic",
            not any(s[0] == "discover" for s in cl.sent), cl.sent)

    c.section("the 0xF7 tag map does not mislabel another model's floats")
    h, _, dev = _handler()
    h.attribute_updated(0x00F7, _f7((0x9A, "f", 0.0), (0x9B, "f", 9.398), (0x64, "i", 1)))
    c.check("a float in the indicator-mode slot is not stored as indicator_mode",
            "indicator_mode" not in dev.state, dev.state)
    c.check("an integer state tag still decodes", dev.state.get("switch_state") is True,
            dev.state)
    h, _, dev = _handler()
    h.attribute_updated(0x00F7, _f7((0x9B, "i", 1)))
    c.check("an integer indicator mode still decodes", dev.state.get("indicator_mode") == 1,
            dev.state)
    c.section("a 0xFFF2 frame is a message, never a state key")
    h, _, dev = _handler()
    dev.state["opple_0xfff2"] = "aa"
    dev.service = NS(state_cache={dev.ieee: {"opple_0xfff2": "aa"}}, _cache_dirty=False)
    h.attribute_updated(0xFFF2, bytes.fromhex(
        "aa751384b5950741000f0c230101030e0a2308000c640b2005"))
    c.check("the frame lands in neither state nor the cache, and an old key is cleared",
            "opple_0xfff2" not in dev.state and not dev.service.state_cache[dev.ieee], dev.state)

    c.section("a button's value is never re-reported on a timer")
    c.check("no periodic reports (max interval 0): a re-report would read as a press",
            MultistateInputHandler.REPORT_CONFIG == [("present_value", 0, 0, 1)])

    c.section("the blob, as lumi.plug.aeu002 sends it")
    import tempfile
    d = tempfile.mkdtemp()
    device_profiles._store = ProfileStore(user_dir=d + "/u", bundled_dir=d + "/b",
                                          ieee_overrides_file=d + "/i.json",
                                          zmm_dir=str(REPO / "zmm_quirks"))
    try:
        h, _, dev = _handler()
        dev.zigpy_dev.manufacturer = "Aqara"
        em = NS(_measured=lambda: [0x050B])             # power only, like its 0x0B04
        dev.handlers = {(1, 0x0B04): em, (1, 0x0702): object(), (1, 0xFCC0): h}
        h.attribute_updated(0x00F7, AEU002_F7)
        # The model reports no voltage (z2m WP-P09D); 0x97 is current in mA, as on other mains Lumi.
        c.check("tag 0x97 is the current, mA scaled to A without losing the milliamps",
                dev.state.get("current") == 0.23442 and "voltage" not in dev.state, dev.state)
        sensors = {x["object_id"]: x["config"] for x in h.get_discovery_configs()}
        c.check("Home Assistant gets a current sensor in amps, and no voltage sensor",
                sensors.get("current", {}).get("unit_of_measurement") == "A"
                and sensors["current"]["value_template"] == "{{ value_json.current }}"
                and "voltage" not in sensors, sensors)
        h.attribute_updated(0x00F7, AEU002_F7_IDLE)
        c.check("idle, it reads 12.64 mA, not a 12.64 V voltage",
                dev.state.get("current") == 0.01264 and "voltage" not in dev.state, dev.state)
        c.check("but none for energy, which the metering cluster already supplies",
                "energy" not in sensors, sensors)
        h3 = _handler()[0]
        h3.device, h3.endpoint = dev, NS(endpoint_id=3)
        dev.handlers[(3, 0xFCC0)] = h3
        c.check("the same cluster on another endpoint does not publish it again",
                h3.get_discovery_configs() == [], h3.get_discovery_configs())
        del dev.handlers[(3, 0xFCC0)]
        c.check("tags the entry drops write nothing (no 281.6 Hz, no 0.1 V)",
                "frequency" not in dev.state and "device_temperature" not in dev.state, dev.state)
        c.check("energy is left to the metering cluster", "energy" not in dev.state
                and "power_consumption" not in dev.state, dev.state)
        c.check("tags the map has right still decode",
                dev.state.get("switch_state") is False and dev.state.get("switch_state_ep2") is True)

        stale = {"frequency": 281.6, "voltage": 0.1, "current_97": 234.4,
                 "power_consumption": 0.0335, "device_temperature": 0, "energy": 0.034}
        dev.state = dict(stale)
        dev.service = NS(state_cache={dev.ieee: dict(stale)}, _cache_dirty=False)
        h.attribute_updated(0x00F7, AEU002_F7)
        gone = {"frequency", "voltage", "current_97", "power_consumption", "device_temperature"}
        c.check("values the old map filed under wrong names are cleared",
                not gone & set(dev.state) and not gone & set(dev.service.state_cache[dev.ieee]),
                dev.state)
        c.check("a key a standard cluster supplies stays (energy from 0x0702)",
                dev.state.get("energy") == 0.034, dev.state)

        c.section("a presence sensor known only by its entry (lumi.sensor_occupy.agl8)")
        import modules.device_class as device_class
        h, cl, dev = _handler(sleepy=True)
        dev.zigpy_dev.model, dev.zigpy_dev.manufacturer = "lumi.sensor_occupy.agl8", "Aqara"
        dev.zigpy_dev.node_desc.is_mains_powered = False
        dev.zigpy_dev.endpoints = {0: None, 1: NS(in_clusters={0xFCC0: cl}, out_clusters={},
                                                  profile_id=0x0104, device_type=0x0107)}
        dev.handlers, dev.on_off = {(1, 0xFCC0): h}, None
        del dev.on_off
        c.check("its entry makes it a motion sensor", device_class.device_class(dev).kind == "motion_sensor")
        names = [o["name"] for o in h.get_configuration_options()]
        c.check("before it has reported its sensitivity, that setting is not offered",
                "motion_sensitivity" not in names, names)
        h.attribute_updated(0x010C, 3)
        names = [o["name"] for o in h.get_configuration_options()]
        c.check("its entry owns sensitivity: the report is kept raw for the entry to name",
                dev.state.get("opple_0x010c") == 3 and "motion_sensitivity" not in dev.state, dev.state)
        c.check("and the handler offers no second sensitivity control", "motion_sensitivity" not in names, names)
        c.check("nor polls or writes it", 0x010C not in h.get_pollable_attributes(),
                h.get_pollable_attributes())
        asyncio.run(h.apply_configuration({"motion_sensitivity": 3}))
        c.check("a config update leaves the write to the entry", not any(s[0] == "write" for s in cl.sent), cl.sent)
        from modules import zmm_settings
        from modules.device_profiles_apply import transform_state_with_profile
        st = next(s for s in device_profiles.profile_for_device(dev)["zmm"]["settings"]
                  if s["id"] == "motion_sensitivity")
        c.check("the entry numbers it as the device does: 1 low, 2 medium, 3 high",
                [zmm_settings._to_raw(st, w) for w in ("low", "medium", "high")] == [1, 2, 3], st)
        c.check("and names the reported 3 as high",
                transform_state_with_profile(dev, dict(dev.state)).get("motion_sensitivity") == 3
                and st["values"]["3"] == "high", dev.state)
        c.check("settings of other motion sensors it never reported are not offered",
                "detection_interval" not in names and "trigger_indicator" not in names, names)

        c.section("the blobs, as lumi.sensor_occupy.agl8 sends them")
        h, cl, dev = _handler(sleepy=True)
        dev.zigpy_dev.model, dev.zigpy_dev.manufacturer = "lumi.sensor_occupy.agl8", "Aqara"
        dev.zigpy_dev.node_desc.is_mains_powered = False
        dev.handlers = {(1, 0xFCC0): h}
        h.attribute_updated(0x00F7, AGL8_F7)
        h.attribute_updated(0x00DF, AGL8_DF)
        c.check("the tags its entry names are the battery: 100 % at 3.222 V",
                (dev.state.get("battery"), dev.state.get("battery_voltage")) == (100, 3.222), dev.state)
        c.check("its power-outage count is 0x00F7's tag 0x05, not 0x00DF's, which counts something else",
                dev.state.get("power_outage_count") == 1, dev.state.get("power_outage_count"))
        from modules.device_profiles import normalise_profile
        kept = normalise_profile({"id": "x", "match": {"model": "x"}, "zmm": {"struct_tags": {
            "0xf7/5": {"name": "a"}, "0x00DF/0x05": None, "0x05": {"name": "b"}, "zz/0x05": {"name": "c"}}}})
        c.check("an entry may name a tag in one blob only; a malformed blob is dropped",
                kept["zmm"]["struct_tags"] == {"0x00F7/0x05": {"name": "a", "scale": 1},
                                               "0x00DF/0x05": None, "0x05": {"name": "b", "scale": 1}},
                kept["zmm"]["struct_tags"])
        c.check("its other tags are not filed as a plug's voltage, power or switches",
                not {"voltage", "power", "device_temperature", "switch_state",
                     "switch_state_ep2"} & set(dev.state), dev.state)

        device_profiles._store = ProfileStore(user_dir=d + "/u2", bundled_dir=d + "/b2",
                                              ieee_overrides_file=d + "/i2.json", zmm_dir=d + "/z2")
        h, _, dev = _handler()
        dev.handlers = {}
        h.attribute_updated(0x00F7, AEU002_F7)
        c.check("with no entry and no standard clusters, the global map still applies",
                "power_consumption" in dev.state and "current_97" in dev.state, dev.state)
    finally:
        device_profiles._store = None
    return c


if __name__ == "__main__":
    run()

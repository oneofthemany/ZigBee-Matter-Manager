"""
What a command leaves behind: the state shown is what the device accepted, on
the endpoint it was for. The shipped executor, handlers, state store, MQTT
router and publisher, over clusters that answer or fail.
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace as NS

from harness import Checker

from core.command_router import CommandRouterMixin
from core.lifecycle import DeviceLifecycleMixin
from device.commands import DeviceCommandExecutorMixin
from device.state import DeviceStateManagerMixin
from handlers.general import LevelControlHandler, OnOffHandler
from handlers.lighting import ColorClusterHandler
from modules.endpoint_kind import primary_onoff_endpoint

IEEE = "00:11:22:33:44:55:66:77"
OK, REFUSED = [0, 0], [0, 1]


class _Cluster:
    """Answers every command with `reply`, or raises it."""

    def __init__(self, ep, cid):
        self.endpoint, self.cluster_id, self.reply, self.sent = ep, cid, OK, []

    def add_listener(self, _l):
        pass

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)

        async def command(*args, **_kw):
            self.sent.append((name, *args))
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply
        return command


class _Caps:
    def __init__(self, *names):
        self.names = set(names)

    def has_capability(self, name):
        return name in self.names


class _Cover:
    def __init__(self):
        self.asked = []

    async def set_position(self, v):
        self.asked.append(v)


class _Dev(DeviceCommandExecutorMixin, DeviceStateManagerMixin):
    def __init__(self, service, layout, *caps):
        self.ieee, self.service, self.state = IEEE, service, {}
        self.manufacturer = self.model = None
        self.last_seen, self._available = 0, True
        self._attribute_sources, self._preferred_endpoints = {}, {}
        self._pending_configure = False
        self._awake_proof_received = True
        self.capabilities = _Caps(*caps)
        self.zigpy_dev = NS(endpoints={0: NS()}, lqi=200, rssi=-50, manufacturer=None, model=None)
        self.handlers = {}
        for ep_id, cids in layout.items():
            ep = NS(endpoint_id=ep_id, out_clusters={}, profile_id=0x0104, device_type=None)
            ep.in_clusters = {cid: _Cluster(ep, cid) for cid in cids}
            self.zigpy_dev.endpoints[ep_id] = ep
            for cid, cls in ((6, OnOffHandler), (8, LevelControlHandler), (0x0300, ColorClusterHandler)):
                if cid in cids:
                    h = cls(self, ep.in_clusters[cid])
                    self.handlers[(ep_id, cid)] = h
                    self.handlers.setdefault(cid, h)

    def cluster(self, ep, cid):
        return self.zigpy_dev.endpoints[ep].in_clusters[cid]

    def is_available(self):
        return True

    def _publish_json_state(self, *a):
        pass


class _Mqtt:
    def __init__(self):
        self.sent = []

    async def publish(self, _topic, payload, **_kw):
        self.sent.append(json.loads(payload))


class _Svc(CommandRouterMixin, DeviceLifecycleMixin):
    def __init__(self):
        self.devices, self.state_cache, self.pushed = {}, {}, []
        self.mqtt = _Mqtt()

    def _emit_sync(self, kind, payload):
        if kind == "device_updated":
            self.pushed.append(payload["data"])

    def _schedule_save(self):
        pass

    def get_safe_name(self, ieee):
        return "dev"

    def _resolve_device_identifier(self, name):
        return IEEE


def _setup(layout, *caps):
    svc = _Svc()
    dev = svc.devices[IEEE] = _Dev(svc, layout, *caps)
    return svc, dev


async def _pushed(svc):
    """Everything pushed to the page since last asked, as it would merge it."""
    await asyncio.sleep(0.08)
    merged = {}
    for p in svc.pushed:
        merged.update(p)
    svc.pushed.clear()
    return merged


async def _run(c: Checker) -> None:
    socket, gangs = {1: (6, 0x0B04)}, {1: (6,), 2: (6,)}

    c.section("a command the device did not take")
    for label, reply in (("refused", REFUSED), ("unanswered", asyncio.TimeoutError())):
        svc, dev = _setup({1: (6, 8)}, "light", "switch")
        dev.state.update(on=False, state="OFF", on_1=False, state_1="OFF", brightness=40, brightness_1=40)
        before = dict(dev.state)
        dev.cluster(1, 6).reply = dev.cluster(1, 8).reply = reply
        for cmd, value in (("on", None), ("off", None), ("toggle", None), ("brightness", 80)):
            res = await svc.send_command(IEEE, cmd, value, 1)
            c.check(f"{cmd} {label}: reported as failed", res["success"] is False, res)
        c.check(f"{label}: the state is untouched",
                {k: dev.state.get(k) for k in before} == before, dev.state)
        c.check(f"{label}: nothing is pushed", await _pushed(svc) == {})

    c.section("one it took")
    svc, dev = _setup(socket, "switch")
    res = await svc.send_command(IEEE, "on", None, 1)
    got = await _pushed(svc)
    c.check("succeeds and shows on", res["success"] and got.get("on_1") is True and got.get("on") is True, got)
    seen = []
    update, dev.update_state = dev.update_state, lambda d, **k: (seen.append(dict(d)), update(d, **k))
    await svc.send_command(IEEE, "toggle", None, 1)
    c.check("a toggle leaves both keys agreeing", dev.state["on"] is dev.state["on_1"] is False, dev.state)
    c.check("and never says the opposite on the way", all(d.get("on") in (None, False) for d in seen), seen)

    c.section("brightness is not a switch")
    svc, dev = _setup({1: (6, 8)}, "light")
    dev.state.update(on=False, state="OFF", on_1=False, state_1="OFF")
    await svc.send_command(IEEE, "brightness", 50, 1)
    c.check("an off light stays shown off", dev.state["on"] is False and dev.state["on_1"] is False, dev.state)
    c.check("both brightness keys are in percent", dev.state["brightness"] == dev.state["brightness_1"] == 50, dev.state)
    c.check("it was sent without on/off", dev.cluster(1, 8).sent[0][0] == "move_to_level", dev.cluster(1, 8).sent)
    await svc.handle_mqtt_command("dev", {"brightness": 254})
    got = await _pushed(svc)
    c.check("nor does Home Assistant's brightness say on", got.get("on") is not True and got.get("on_1") is not True, got)

    c.section("gang 2 is not the device")
    svc, dev = _setup(gangs, "switch")
    await svc.send_command(IEEE, "on", None, 1)
    await _pushed(svc)
    svc.mqtt.sent.clear()
    await svc.send_command(IEEE, "off", None, 2)
    got = await _pushed(svc)
    c.check("its command is pushed as its own", got.get("on_2") is False and "on" not in got and "state" not in got, got)
    c.check("and stored as its own", dev.state["on"] is True and dev.state["on_2"] is False, dev.state)
    c.check("over MQTT too", all("on" not in m and "state" not in m for m in svc.mqtt.sent) and svc.mqtt.sent, svc.mqtt.sent)
    dev.handlers[(2, 6)]._update_state(True)
    got = await _pushed(svc)
    c.check("a press on it likewise", got.get("on_2") is True and "on" not in got, got)
    dev.handlers[(1, 6)]._update_state(False)
    got = await _pushed(svc)
    c.check("gang 1 turning off is not dropped as a stray zero", got.get("on") is False and got.get("on_1") is False, got)

    svc, dev = _setup(gangs, "light")
    await svc.send_command(IEEE, "on", None, 1)
    await _pushed(svc)
    svc.mqtt.sent.clear()
    dev.handlers[(2, 6)]._update_state(False)
    got = await _pushed(svc)
    c.check("two lights: the page keeps light 1's state", got.get("state", "ON") == "ON" and got.get("on", True) is True, got)
    c.check("and Home Assistant still hears light 2", svc.mqtt.sent[-1].get("state") == "OFF", svc.mqtt.sent)

    svc, dev = _setup({11: (6, 8, 0x0300), 242: ()}, "light")
    dev.handlers[(11, 6)]._update_state(True)
    dev.handlers[(11, 6)]._update_state(False)
    dev.handlers[(11, 8)]._update_level(127)
    c.check("a light on endpoint 11 alone sets the overall state",
            dev.state["on"] is False and dev.state["brightness"] == 50, dev.state)
    await dev.handlers[(11, 0x0300)].set_color_temp_kelvin(4000)
    c.check("and its colour temperature is its own", dev.state.get("color_temp_11") == 250, dev.state)
    dev.handlers[(11, 0x0300)].attribute_updated(0x0007, 370)
    c.check("and follows a report", dev.state.get("color_temp_11") == dev.state["color_temp"] == 370, dev.state)

    c.section("commands in the form our Home Assistant discovery asks for")
    svc, dev = _setup(gangs, "switch")
    await svc.handle_mqtt_command("dev", {"command": "ON", "endpoint": 2})
    got = await _pushed(svc)
    c.check("a switch: the right gang, shown at once", got.get("on_2") is True and "on" not in got, got)
    dev.cluster(2, 6).reply = REFUSED
    await svc.handle_mqtt_command("dev", {"command": "OFF", "endpoint": 2})
    c.check("refused: still on", dev.state["on_2"] is True and await _pushed(svc) == {}, dev.state)
    svc, dev = _setup({1: (0x0102,)}, "cover")
    cover = dev.handlers[0x0102] = _Cover()
    await svc.handle_mqtt_command("dev", {"command": "position", "value": 30})
    c.check("a cover's position", cover.asked == [30] and (await _pushed(svc)).get("position") == 30, cover.asked)
    res = await svc.send_command(IEEE, "brightness", 10)
    c.check("a command a cover has no use for is not a success", res["success"] is False, res)
    svc, dev = _setup(gangs, "switch")
    await svc.handle_mqtt_command("dev", {"state": "ON"}, object_id="switch_2")
    got = await _pushed(svc)
    c.check("the plain form still works, per gang", got.get("on_2") is True and "on" not in got, got)

    c.section("which endpoint is the device's own")
    for label, layout, want in (("gang 1 of two", gangs, 1), ("the only one, 11", {11: (6,), 242: ()}, 11),
                                ("not a thermostat's power", {1: (6, 0x0201), 2: (6,)}, 2), ("none", {1: (0x0402,)}, None)):
        c.check(label, primary_onoff_endpoint(_setup(layout)[1]) == want)
    c.check("a device without zigbee endpoints has none", primary_onoff_endpoint(NS()) is None)


def run() -> Checker:
    c = Checker("command_state")
    asyncio.run(_run(c))
    return c


if __name__ == "__main__":
    started = time.monotonic()
    checker = run()
    print(f"\n{checker.passed} passed, {len(checker.failures)} failed ({time.monotonic() - started:.1f}s)")
    raise SystemExit(bool(checker.failures))

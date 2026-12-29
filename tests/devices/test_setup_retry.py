"""
docs/device-ops.md, "A set-up cut short by sleep": what a sleeping device did
not answer is sent again at its next wake, at most SETUP_TRIES times; a refusal
is not. The sleep interval goes out last, and a poll survives an attribute
zigpy cannot name.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from harness import Checker

from core.service import ZigbeeService
from device.handlers import DeviceHandlerManagerMixin
from handlers.base import ClusterHandler
from handlers.hvac import ThermostatHandler
from handlers.poll_control import PollControlHandler
from handlers.security import IASZoneHandler
from modules import device_ops, zmm_settings
from modules.device_profiles import normalise_profile


class _Radio:
    """A device that answers `budget` requests, then sleeps until woken."""

    def __init__(self, budget=99):
        self.budget, self.sent, self.refuse = budget, [], set()

    def ask(self, what):
        if self.budget <= 0:
            raise asyncio.TimeoutError()
        self.budget -= 1
        self.sent.append(what)
        return [0x84 if what in self.refuse else 0]


class _Cluster:
    def __init__(self, radio, cid):
        self.radio, self.cluster_id = radio, cid
        self.endpoint = NS(endpoint_id=1, in_clusters={cid: self})

    async def bind(self):
        return self.radio.ask(f"bind {self.cluster_id:04x}")

    async def set_long_poll_interval(self, _):
        return self.radio.ask("long poll")

    async def write_attributes(self, attrs, **_):
        return self.radio.ask("write")

    async def read_attributes(self, attrs, **_):
        self.radio.ask("read")
        return {}, {}


def _handler(cls, dev, cid):
    h = object.__new__(cls)
    h.cluster = _Cluster(dev.radio, cid)
    h.device, h.endpoint, h.cluster_id = dev, h.cluster.endpoint, cid
    h.ALWAYS_CONFIGURE, h.REPORT_CONFIG = True, []
    return h


def _device(n, radio, sleepy=True):
    """Poll Control is first, as on the valve that was cut short."""
    dev = NS(ieee=f"aa:bb:cc:00:00:00:30:{n:02x}", radio=radio, state={}, _is_battery_powered=lambda: sleepy,
             zigpy_dev=NS(endpoints={}), emitted=[])
    dev.handlers = {(1, 0x20): _handler(PollControlHandler, dev, 0x20),
                    (1, 6): _handler(ClusterHandler, dev, 6),
                    (1, 0x201): _handler(ClusterHandler, dev, 0x201)}

    async def configure(config=None):
        return await DeviceHandlerManagerMixin.configure(dev, config)
    dev.configure = configure
    svc = NS(devices={dev.ieee: dev}, device_settings={}, _emit_sync=lambda *a: None,
             interview_status=NS(emit_for=dev.emitted.append))
    svc.configure_device = lambda ieee, config=None: ZigbeeService.configure_device(svc, ieee, config)
    svc.reconfigure_device = lambda ieee, **k: ZigbeeService.reconfigure_device(svc, ieee, **k)
    dev.service = svc
    return dev


def _setup(dev):
    """As the join runs it."""
    return asyncio.run(device_ops.run(dev.ieee, "join", dev.configure, lambda *a: None))


def _wake(dev, budget=99, later=True):
    """A frame heard from the device, a retry interval after the last."""
    dev.radio.budget, dev.radio.sent = budget, []
    if later:
        zmm_settings._RECONF_TRIED.pop(dev.ieee, None)

    async def go():
        zmm_settings.on_heard(dev)
        while dev.ieee in zmm_settings._FLUSHING:
            await asyncio.sleep(0)
    asyncio.run(go())
    return list(dev.radio.sent)


WHOLE = ["bind 0020", "bind 0006", "bind 0201", "long poll", "write"]


def _fresh(path):
    for t in (zmm_settings._RECONFIGURE, zmm_settings._UNFINISHED, zmm_settings._RECONF_TRIED):
        t.clear()
    zmm_settings.QUEUE_PATH, zmm_settings._LOADED = str(path), False


def _retry(c: Checker, path: Path) -> None:
    c.section("p1: a set-up cut short is finished at the next wake")
    _fresh(path)
    dev = _device(1, _Radio(budget=2))
    rep = _setup(dev)
    left = zmm_settings.setup_left(dev.ieee)
    c.check("some steps taken, the rest queued", rep["verdict"] == "partial" and left and left["retrying"]
            and len(left["missing"]) == 1, (rep["verdict"], left))
    c.check("the report says it finishes by itself, and does not ask for a re-run",
            "by itself" in rep["advice"][0]["text"] and all(a["reason"] != "timeout" for a in rep["advice"]),
            rep["advice"])
    c.check("the queue is on disk", json.loads(path.read_text())["unfinished"][dev.ieee]["missing"] == left["missing"])
    c.check("p4: the sleep interval is held back while a retry is due", "long poll" not in dev.radio.sent, dev.radio.sent)
    sent = _wake(dev)
    c.check("p1, p4: at the next wake the whole set-up runs, the sleep interval last", sent == WHOLE, sent)
    c.check("nothing is left, and the open window was told", zmm_settings.setup_left(dev.ieee) is None
            and not zmm_settings.reconfigure_waiting(dev) and len(dev.emitted) == 2, dev.emitted)
    c.check("a later frame sends nothing", _wake(dev) == [])

    dev = _device(2, _Radio(budget=1))
    asyncio.run(dev.service.reconfigure_device(dev.ieee))
    c.check("a Reconfigure cut short is finished the same way", zmm_settings.reconfigure_waiting(dev)
            and _wake(dev) == WHOLE and zmm_settings.setup_left(dev.ieee) is None)

    dev = _device(3, _Radio(budget=4))
    _setup(dev)
    c.check("a missed sleep interval counts as missed too",
            (zmm_settings.setup_left(dev.ieee) or {}).get("missing") == ["Set check-in interval"],
            zmm_settings.setup_left(dev.ieee))

    dev = _device(4, _Radio(budget=1))
    dev.handlers = {(1, 0x500): _handler(IASZoneHandler, dev, 0x500)}
    dev.service.app = NS(state=NS(node_info=NS(ieee="c")), get_device=lambda ieee: NS(ieee="c"))
    _setup(dev)
    c.check("an alarm sensor that slept through its enrolment is retried",
            "Enrol IAS Zone" in (zmm_settings.setup_left(dev.ieee) or {}).get("missing", []),
            zmm_settings.setup_left(dev.ieee))


def _not_retried(c: Checker, path: Path) -> None:
    c.section("p2: a refusal, or a mains device, is not retried")
    _fresh(path)
    radio = _Radio()
    radio.refuse = {"bind 0006"}
    dev = _device(5, radio)
    rep = _setup(dev)
    c.check("a refused step fails and is not queued", rep["verdict"] == "partial"
            and zmm_settings.setup_left(dev.ieee) is None and _wake(dev) == [], rep["verdict"])
    dev = _device(6, _Radio(budget=1), sleepy=False)
    rep = _setup(dev)
    c.check("a mains device that stops answering is not queued", rep["verdict"] == "partial"
            and zmm_settings.setup_left(dev.ieee) is None and _wake(dev) == [], rep["verdict"])


def _stops(c: Checker, path: Path) -> None:
    c.section("p3: five retries, a minute apart, then it stops and says what is missing")
    _fresh(path)
    dev = _device(7, _Radio(budget=1))
    _setup(dev)
    _wake(dev, budget=1)
    c.check("a second frame within the minute does not retry", _wake(dev, budget=1, later=False) == [])
    _wake(dev, budget=1)
    _fresh(path)        # a restart
    c.check("a restart keeps the count", zmm_settings.setup_left(dev.ieee)["tries"] == 2, zmm_settings.setup_left(dev.ieee))
    more = [_wake(dev, budget=1) for _ in range(5)]
    left = zmm_settings.setup_left(dev.ieee)
    c.check("it retried five times in all, then stopped", [len(m) for m in more] == [1, 1, 1, 0, 0]
            and left["tries"] == 5 and not left["retrying"], (more, left))
    c.check("what is missing is still known", len(left["missing"]) >= 2, left)
    asyncio.run(dev.service.reconfigure_device(dev.ieee))
    left = zmm_settings.setup_left(dev.ieee)
    c.check("a person's Reconfigure starts the count afresh", left["retrying"] and left["tries"] == 0, left)


def _poll(c: Checker) -> None:
    c.section("p5: one attribute zigpy cannot name does not lose the poll")
    from zigpy.zcl.clusters.hvac import Thermostat

    class Real:
        """zigpy's own lookup, raising before anything is sent."""
        cluster_id = 0x0201
        find_attribute = Thermostat.find_attribute

        def __init__(self):
            self.asked = []

        def is_attribute_unsupported(self, _):
            return False

        async def read_attributes(self, attrs, **_):
            for a in attrs:
                self.find_attribute(a)
            self.asked = list(attrs)
            return {a: 2000 for a in attrs}, {}

    try:
        Thermostat.find_attribute(0x4000)
        known = True
    except KeyError:
        known = False
    c.check("zigpy's thermostat has no 0x4000", not known)
    cl = Real()
    dev = NS(ieee="aa:bb:cc:00:00:00:30:20", state={}, model="TRVZB")
    h = object.__new__(ClusterHandler)
    h.device, h.cluster, h.endpoint, h.cluster_id = dev, cl, NS(endpoint_id=1), 0x0201
    h.get_pollable_attributes = lambda: {0x0012: "occupied_heating_setpoint", 0x4000: "internal_temperature",
                                         0x0029: "running_state"}
    got = asyncio.run(h.poll())
    c.check("the others are read", cl.asked == [0x0012, 0x0029] and got.get("occupied_heating_setpoint") == 2000, got)

    asked = []

    class Hive(Real):
        endpoint = NS(endpoint_id=1, in_clusters={})

        async def bind(self):
            return [0]

        async def configure_reporting_multiple(self, records):
            return []

        async def read_attributes_raw(self, attrs, **_):
            asked.extend(attrs)
            return [[]]
    receiver = type("Receiver", (ThermostatHandler,), {"is_receiver": True, "_is_aqara_trv": lambda self: False,
                                                       "_is_heat_only": lambda self: True,
                                                       "attribute_updated": lambda self, *a, **k: None})
    r = object.__new__(receiver)
    r.device, r.cluster, r.endpoint, r.cluster_id = NS(ieee="x", state={}, update_state=lambda d: None), Hive(), \
        NS(endpoint_id=1), 0x0201
    asyncio.run(r.configure())
    c.check("a Hive receiver is still asked for 0x4000", asked == [0x4000], asked)


def _rounding(c: Checker) -> None:
    c.section("a room temperature the valve rounds counts as set")
    from modules import device_profiles
    entry = normalise_profile({"id": "V", "match": {"model": "V"}, "zmm": {"settings": [
        {"id": n, "type": "int16", "ep": 1, "cluster": "0xFC99", "attr": a, "scale": 100}
        for n, a in (("external_temp", "0x0003"), ("floor_temperature", "0x0002"))]}})

    class Valve:
        cluster_id, off = 0xFC99, 4

        async def write_attributes_raw(self, attrs, _):
            self.held = int(attrs[0].value.value) - self.off
            return [[NS(status=0)]]

        async def read_attributes_raw(self, attrs, manufacturer=None):
            return NS(status_records=[NS(attrid=attrs[0], status=0, value=NS(value=self.held))])
    cl = Valve()
    cl.endpoint = NS(endpoint_id=1, in_clusters={0xFC99: cl})
    dev = NS(ieee="aa:bb:cc:00:00:00:30:30", state={}, _is_battery_powered=lambda: True,
             zigpy_dev=NS(endpoints={1: cl.endpoint}))
    real = zmm_settings._instances
    zmm_settings._instances = lambda d: [(s["id"], 1, s) for s in entry["zmm"]["settings"]]
    try:
        def write(name, value, off):
            cl.off = off
            return asyncio.run(zmm_settings.apply_checked(dev, {name: value}))[name]
        c.check("21.64 held as 21.60 is set", write("external_temp", 21.64, 4) == "set")
        c.check("0.1 °C out is set, 0.11 is not", (write("external_temp", 21.64, 10), write("external_temp", 21.64, 11))
                == ("set", "failed"))
        c.check("any other setting must still match exactly", write("floor_temperature", 21.64, 4) == "failed")
    finally:
        zmm_settings._instances = real


def run() -> Checker:
    c = Checker("setup retry")
    saved = zmm_settings.QUEUE_PATH
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "queue.json"
        try:
            _retry(c, path)
            _not_retried(c, path)
            _stops(c, path)
            _poll(c)
            _rounding(c)
        finally:
            _fresh(saved)
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

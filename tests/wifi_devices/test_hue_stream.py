"""
The Hue strip speed test: message bytes against published ones, the run against a
pretend radio 20 times faster than life, the strip put back, and its routes.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

from harness import Checker

from modules import hue_stream as H
from modules.device_overrides import get_manufacturer_profile

SCALE = 0.05
PATH = "/api/huesync/strip-test"


class Pretend:
    def __init__(self, delay=0.0, fail=False):
        self.delay, self.fail, self.restored, self.now, self.most = delay, fail, 0, 0, 0

    async def capture(self):
        return {"on_off": 1}

    async def zones(self):
        return list(range(0x9001, 0x9008))

    async def send(self, command, data):
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            await asyncio.sleep(self.delay * SCALE)
            if self.fail:
                raise RuntimeError("not delivered")
        finally:
            self.now -= 1

    async def restore(self, before, end):
        await asyncio.sleep(0.01)
        self.restored += 1


async def _ping():
    await asyncio.sleep(0.002)
    return 0.04


async def _run(delay=0.0, fail=False, stop_after=None):
    radio = Pretend(delay, fail)
    test = H.StripTest(radio, _ping, scale=SCALE)
    test.start()
    if stop_after is None:
        await test._task
    else:
        await asyncio.sleep(stop_after)
        await asyncio.gather(test.cancel(), test.cancel())
    return radio, test


def _messages(c: Checker) -> None:
    c.section("message bytes, against bifrost's published ones")
    c.check("zones", H.zone_map([0xA0A1, 0xB0B1]).hex() == "0002a1a0b1b0")
    c.check("stop", H.stop(0x1122).hex() == "000122110000")
    c.check("an empty frame", H.frame(0x1122, []).hex() == "221100000004")
    c.check("a zone at full brightness", H.frame(0, [(0x1122, 1.0, H.MAX_X, H.MAX_Y)])[6:].hex() == "2211e0ffffffff")
    c.check("seven zones fit one message", len(H.zcl(1, 1, H.frame(1, H.moving_colours(0, list(range(7)))))) == 60)
    c.check("Hue's cluster isn't called Schneider's", get_manufacturer_profile(0xFC01, "Signify Netherlands B.V.")["manufacturer_code"] == 0x100B
            and get_manufacturer_profile(0xFC01, "Legrand")["manufacturer_code"] == 0x105E)


async def _runs(c: Checker) -> None:
    c.section("a run")
    (r, t), (r2, t2), (r3, t3), (r4, t4) = await asyncio.gather(
        _run(0.02), _run(0.12), _run(0.02, True), _run(0.02, stop_after=2.5))
    c.check("a quick radio: every speed, a minute each", t.state == "done" and [x["rate"] for x in t.results] == [5, 10, 15, 25]
            and all(59 < x["seconds"] < 63 for x in t.results), t.status())
    c.check("never two on the air", max(r.most, r2.most) == 1)
    c.check("ordinary messages timed before and during", t.quiet["commands"]["count"] > 5
            and all(x["commands"]["count"] > 10 for x in t.results), t.quiet)
    c.check("a slow radio: colours dropped, and it stops itself", t2.state == "stopped" and "keep up" in t2.reason
            and t2.results[-1]["dropped"] > 0, t2.status())
    c.check("failing messages: it stops within seconds", "in a row" in (t3.reason or "") and t3.results[0]["seconds"] < 5, t3.status())
    c.check("Stop, even pressed twice", t4.state == "stopped" and t4.reason == "Stopped by you", t4.status())
    c.check("the strip is put back once each time", [x.restored for x in (r, r2, r3, r4)] == [1, 1, 1, 1])


class _Cluster:
    def __init__(self, log, name, values=None):
        self.log, self.name, self.values = log, name, values or {}

    async def read_attributes(self, names, **kw):
        return {n: self.values[n] for n in names if n in self.values}, {}

    def __getattr__(self, command):
        async def run(*args):
            self.log.append((self.name, command, args))
        return run


def _service(log, on=0, mode=1):
    light = {"on_off": _Cluster(log, "on_off", {"on_off": on}), "level": _Cluster(log, "level", {"current_level": 77}),
             "light_color": _Cluster(log, "colour", {"color_mode": mode, "current_x": 100, "current_y": 200, "color_temperature": 300})}
    ep = SimpleNamespace(endpoint_id=11, profile_id=0x0104, in_clusters={0xFC01: None}, **light)
    strip = SimpleNamespace(model="LCX002", nwk=0xE001, endpoints={0: None, 11: ep}, get_sequence=lambda: 9, last_seen=time.time())
    plug = SimpleNamespace(model="plug", nwk=2, last_seen=time.time(), endpoints={
        0: None, 1: SimpleNamespace(in_clusters={0: _Cluster(log, "basic", {"zcl_version": 3})})})

    async def request(dev, profile, cluster, src, dst, tsn, data, **kw):
        log.append(("radio", data[4], data[5:], kw["ask_for_ack"], int(kw["priority"])))
    app = SimpleNamespace(devices={1: strip, 2: plug}, request=request)
    wrap = lambda d: SimpleNamespace(zigpy_dev=d, get_role=lambda: "Router")
    return SimpleNamespace(app=app, devices={"aa": wrap(strip), "bb": wrap(plug)}, friendly_names={"aa": "TV strip"})


async def _strip(c: Checker) -> None:
    c.section("the strip itself")
    log = []
    svc = _service(log)
    radio = H.StripRadio(svc, "aa")
    before = await radio.capture()
    zones = await radio.zones()
    c.check("seven zone addresses no device has", len(set(zones)) == 7 and 0xE001 not in zones, zones)
    c.check("switched on, told its zones, then a clean start", [e[:2] for e in log] == [("on_off", "on"), ("radio", 7), ("radio", 3)], log)
    log.clear()
    await radio.send(H.CMD_FRAME, b"x")
    c.check("colours: unacknowledged and at low priority", log == [("radio", 1, b"x", False, -1)], log)
    log.clear()
    await radio.restore(before, H.stop(5))
    c.check("put back: streaming ended, then colour, level and off", [e[:2] for e in log] == [
        ("radio", 3), ("colour", "move_to_color"), ("level", "move_to_level"), ("on_off", "off")], log)
    log.clear()
    warm = H.StripRadio(_service(log, on=1, mode=2), "aa")
    await warm.restore(await warm.capture(), H.stop(5))
    c.check("a white strip gets its white back, and stays on", [e[1] for e in log] == [3, "move_to_color_temp", "move_to_level"], log)
    c.check("another device answers the timing", 0 <= await H.ordinary_ping(svc, "aa")() < 1)
    for ieee in ("bb", "zz"):
        try:
            H.StripRadio(svc, ieee)
            c.check("anything but a strip is refused", False)
        except ValueError:
            c.check("anything but a strip is refused", True)


def _routes(c: Checker) -> None:
    try:
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
    except ImportError:
        print("\n  routes skipped (fastapi not installed)")
        return
    from modules.auth import User
    from modules.auth_middleware import Principal
    from routes.hue_stream_routes import register_hue_stream_routes
    from routes.lan_device_routes import register_lan_device_routes
    c.section("routes")
    app = FastAPI()

    @app.middleware("http")
    async def sign_in(request: Request, call_next):
        admin = "X-User" not in request.headers
        request.state.principal = Principal(User(username="u"), {"admin"} if admin else {"device:read", "device:write"}, auth_method="cookie")
        return await call_next(request)
    register_hue_stream_routes(app, lambda: _service([]))
    register_lan_device_routes(app, "huesync", lambda: None, switchable=True)
    with TestClient(app) as api:
        alex = {"X-User": "alex"}
        c.check("admins only", all(r.status_code == 403 for r in (api.get(PATH, headers=alex), api.post(PATH, headers=alex, json={}), api.delete(PATH, headers=alex))))
        r = api.get(PATH).json()
        c.check("idle, with the strip offered", r["state"] == "idle" and r["strips"] == [{"ieee": "aa", "name": "TV strip"}], r)
        c.check("not a strip: refused", api.post(PATH, json={"ieee": "bb"}).status_code == 400)
        r = api.post(PATH, json={"ieee": "aa"}).json()
        c.check("started", r["running"] and r["state"] == "quiet", r)
        c.check("not twice at once", api.post(PATH, json={"ieee": "aa"}).status_code == 400)
        r = api.delete(PATH).json()
        c.check("stopped", not r["running"] and r["reason"] == "Stopped by you", r)


def run() -> Checker:
    c = Checker("hue_stream")
    _messages(c)
    asyncio.run(_runs(c))
    asyncio.run(_strip(c))
    _routes(c)
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

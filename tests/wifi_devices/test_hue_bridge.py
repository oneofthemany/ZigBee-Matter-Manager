"""
ZMM in the Hue bridge's place (modules/hue_bridge.py, zmm_huesync/src/bridge.rs): a
stand-in box moves to ZMM and back, streams real encrypted colours, and a stand-in
strip shows them. Without the wheel only the sending half is tested.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import ssl
import struct
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from types import SimpleNamespace

from harness import Checker

from modules import hue_bridge as B
from modules import hue_stream as S

STRIP = "00:17:88:01:00:00:00:01"
OLD_ID = "001788fffe000001"
SCALE = 0.05


async def until(test, seconds=8.0):
    for _ in range(int(seconds / 0.05)):
        if test():
            return True
        await asyncio.sleep(0.05)
    return bool(test())


class Radio:
    """The strip. ``dead``: every message fails."""
    def __init__(self):
        self.log, self.frames, self.dead, self.slow = [], [], False, 0.0

    async def capture(self):
        self.log.append("capture")
        return {"on_off": 1}

    async def zones(self):
        if self.dead:
            raise RuntimeError("no answer")
        self.log.append("zones")
        return list(range(0xE001, 0xE008))

    async def check(self):
        if self.dead:
            raise RuntimeError("no answer")

    async def send(self, command, data, ack=False):
        await asyncio.sleep(self.slow)
        if self.dead:
            raise RuntimeError("not delivered")
        if command == S.CMD_FRAME:
            self.frames.append(data)
        else:
            self.log.append("map")

    async def restore(self, before, end):
        self.log.append("restore")


class Colours:
    """The receiving half: a new colour at every look, or many between looks."""
    def __init__(self, step=1):
        self.n, self.step = 0, step

    def latest(self, after):
        self.n += self.step
        return self.n, [(i, 1.0, 0.3, 0.3) for i in range(7)]


async def _ping():
    return 0.05


async def _sending(c: Checker) -> None:
    c.section("sending to the strip")
    radio = Radio()
    s = B.Sender(Colours(4), lambda: radio, lambda: _ping, scale=SCALE)
    await asyncio.sleep(0.2)
    c.check("quiet until the box streams", not radio.log)
    s.streaming.set()
    await asyncio.sleep(1.5)
    rate = len(radio.frames) * SCALE / 1.5
    c.check("at the comfortable speed", 11 < rate <= 15.5, rate)
    counters = [struct.unpack_from("<IH", f) for f in radio.frames]
    c.check("each colour fades for as long as the next takes", all(f == 1706 for _, f in counters), counters[:3])
    c.check("counted up, never repeated", [n for n, _ in counters] == sorted({n for n, _ in counters}))
    c.check("colours that came too fast are counted as skipped", s.skipped >= 3 * (len(radio.frames) - 2), s.status())
    radio.dead = True
    await until(lambda: s.problem)
    c.check("a strip that stops answering is reported", "isn't answering" in (s.problem or ""), s.problem)
    n, radio.dead = len(radio.frames), False
    c.check("and picked up again when it is back, with its zones", await until(lambda: len(radio.frames) > n + 3)
            and radio.log.count("zones") >= 2 and not s.problem, radio.log)
    c.check("the strip was read once, before all of it", radio.log.count("capture") == 1 and "restore" not in radio.log, radio.log)
    s.streaming.clear()
    c.check("put back when the box stops", await until(lambda: radio.log[-1] == "restore"), radio.log)
    await asyncio.sleep(0.2)
    others = s.status()["others"]
    c.check("other devices timed syncing and not", others["syncing"]["count"] > 1 and others["not_syncing"]["count"] >= 1, others)
    s.streaming.set()
    await until(lambda: len(radio.frames) > n + 8)
    await s.close()
    c.check("put back when ZMM stops mid-stream", radio.log[-1] == "restore", radio.log)


class OldBridge:
    """The Hue bridge: gives a key once its button is pressed."""
    def __init__(self):
        self.button, self.id = False, OLD_ID

    async def open(self, pem: str) -> int:
        from aiohttp import web

        async def config(_):
            return web.json_response({"bridgeid": self.id.upper()})

        async def register(r):
            asked = await r.json()
            if not self.button:
                return web.json_response([{"error": {"type": 101}}])
            return web.json_response([{"success": {"username": "old-user", "clientkey": "AB" * 16 if asked["generateclientkey"] else None}}])

        async def auth(r):
            ok = r.headers.get("hue-application-key") == "old-user"
            return web.json_response({}, status=200 if ok else 403, headers={"hue-application-id": "x"} if ok else {})
        app = web.Application()
        app.add_routes([web.get("/api/config", config), web.post("/api", register), web.get("/auth/v1", auth)])
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(pem)
        site = web.TCPSite(self.runner, "127.0.0.1", 0, ssl_context=ctx)
        await site.start()
        return site._server.sockets[0].getsockname()[1]


class Box:
    """The sync box: calls on its new bridge as a real one was seen to."""
    def __init__(self):
        self.hue = {"bridgeUniqueId": OLD_ID.upper(), "bridgeIpAddress": "127.0.0.1", "connectionState": "disconnected", "groups": {}}
        self.moves, self.ports, self.refuses, self.gone = [], None, False, False

    def bridge(self):
        h = self.hue
        return json.dumps({"id": h["bridgeUniqueId"], "ip": h["bridgeIpAddress"], "state": h["connectionState"],
                           "area": h.get("groupId"), "areas": [{"id": i, "name": "TV"} for i in h["groups"]]})

    def ask(self, path, method="GET", body=None):
        ctx = ssl._create_unverified_context()
        r = urllib.request.Request(f"https://127.0.0.1:{self.ports[0]}{path}", method=method, data=body and json.dumps(body).encode(),
                                   headers={"hue-application-key": self.user})
        with urllib.request.urlopen(r, timeout=4, context=ctx) as got:
            return got.headers, json.loads(got.read())

    def use_bridge(self, bridge_id, user, key):
        if self.gone and self.moves and self.moves[-1] != OLD_ID:
            raise ValueError("No answer from the box")
        self.moves.append(bridge_id)
        self.user, self.key = user, key
        self.hue.update(bridgeUniqueId=bridge_id.upper(), connectionState="connecting")
        if bridge_id == OLD_ID or self.refuses:
            return
        assert self.ask("/api/config")[1]["bridgeid"] == bridge_id.upper()
        self.app = self.ask("/auth/v1")[0]["hue-application-id"]
        self.area = self.ask("/clip/v2/resource/entertainment_configuration")[1]["data"][0]
        self.hue.update(connectionState="invalidgroup", groups={self.area["id"]: {}})

    def use_area(self, area):
        self.hue.update(groupId=area, connectionState="connected")

    def sync(self):
        self.ask(f"/clip/v2/resource/entertainment_configuration/{self.area['id']}", "PUT", {"action": "start"})
        return subprocess.Popen(
            ["openssl", "s_client", "-dtls1_2", "-quiet", "-connect", f"127.0.0.1:{self.ports[1]}", "-psk_identity", self.app,
             "-psk", self.key, "-cipher", "PSK-AES128-CBC-SHA:@SECLEVEL=0"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, bufsize=0)

    def colours(self, x):
        head = b"HueStream" + bytes((2, 0, 1, 0, 0, 1, 0)) + self.area["id"].encode()
        return head + b"".join(struct.pack(">BHHH", i, int(x * 65535), 32768, 65535) for i in range(7))


class Logs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.text = ""

    def emit(self, record):
        self.text += record.getMessage() + "\n"


async def _whole(c: Checker, tmp: Path) -> None:
    logs = Logs()
    logging.getLogger().addHandler(logs)
    logging.getLogger().setLevel(logging.DEBUG)
    box, radio, old = Box(), Radio(), OldBridge()
    strip = SimpleNamespace(zigpy_dev=SimpleNamespace(model="LCX002", endpoints={}, nwk=1), get_role=lambda: "Router")
    svc = SimpleNamespace(devices={STRIP: strip}, friendly_names={STRIP: "TV strip"}, app=SimpleNamespace(devices={}))
    pem = tmp / "old.pem"
    pem.write_text("".join(B.zmm_huesync.bridge_identity(OLD_ID)))
    made = lambda: B.HueBridge(lambda: svc, str(tmp), str(tmp / "secrets.yaml"), ports=(0, 0), announce=False, ip=lambda: "127.0.0.1")  # noqa: E731
    dev = SimpleNamespace(cfg={"id": "box", "host": "127.0.0.1", "port": 443})
    real, B.hue_stream.StripRadio = S.StripRadio, lambda *_: radio
    B.WATCH_S, saved = 0.05, (B.WATCH_S, B.SWITCH_S)
    hub = made()
    hub._box = lambda: (dev, box)
    hub.old_port = await old.open(str(pem))

    async def moved(to):
        hub.move(to)
        await hub._move
    try:
        c.section("the way back")
        try:
            hub.move("zmm")
            c.check("no move without a way back", False)
        except ValueError as e:
            c.check("no move without a way back", "way back" in str(e), str(e))
        c.check("waits for the Hue bridge's button", (await hub.save_way_back())["waiting"] is True)
        old.button, old.id = True, "001788fffe999999"
        try:
            await hub.save_way_back()
            c.check("another bridge at that address is refused", False)
        except ValueError as e:
            c.check("another bridge at that address is refused", "isn't the one" in str(e), str(e))
        old.id = OLD_ID
        c.check("then saved, tried out first", (await hub.save_way_back())["waiting"] is False and hub.cfg["old"]["id"] == OLD_ID)

        c.section("moving to ZMM")
        box.refuses, B.SWITCH_S = True, 0.6
        await moved("zmm")
        c.check("a box that won't come is put back, with the likely reason", box.moves[-1] == OLD_ID and "firewall" in (hub.error or "")
                and hub.bridge is None and not hub.cfg.get("on"), (hub.error, box.moves))
        box.gone = True
        await moved("zmm")
        c.check("a box lost halfway is said so, and ZMM's ports are closed", "couldn't be put back" in (hub.error or "") and hub.bridge is None, hub.error)
        box.refuses, box.gone, B.SWITCH_S = False, False, 8
        kept = hub._own_keys()
        B.secrets_file.write_section(B.SECTION, {k: v for k, v in kept.items() if k != "cert_form"}, hub._secrets)
        fresh, bid = hub._own_keys(), hub.cfg["bridge_id"]
        c.check("a certificate saved in the old shape is made again, once, and nothing else", fresh["cert"] != kept["cert"]
                and all(fresh[k] == kept[k] for k in ("username", "client_key", "old_client_key"))
                and hub._own_keys() == fresh and hub.cfg["bridge_id"] == bid)
        from cryptography import x509
        names = x509.load_pem_x509_certificate(fresh["cert"].encode()).subject.rfc4514_string()
        c.check("its name is the id in capitals, as a real bridge's", f"CN={bid.upper()}" in names and bid != bid.upper(), names)
        opened = hub._open

        async def opening():
            await opened()
            box.ports = hub.ports
        hub._open = opening
        await moved("zmm")
        st = await hub.status()
        c.check("moved, and its TV area chosen", hub.error is None and st["on"] and st["box"]["uses"] == "zmm" and st["box"]["area"] == box.area["id"], (hub.error, st))
        c.check("one area with the strip's seven zones in order", [(ch["channel_id"], ch["members"][0]["index"]) for ch in box.area["channels"]]
                == [(i, i) for i in range(7)], box.area)

        if shutil.which("openssl"):
            c.section("syncing")
            p = await asyncio.to_thread(box.sync)
            c.check("the box's stream starts", await until(hub.sender.streaming.is_set), await hub.status())
            for i in range(40):
                p.stdin.write(box.colours(0.25 if i < 39 else 0.5))
                await asyncio.sleep(0.02)
            await until(lambda: radio.frames and radio.frames[-1][10:13] == S.pack_xy(0.5, 0.5))
            last = radio.frames[-1]
            c.check("the strip shows the newest colour in every zone", len(last) == 55 and all(
                last[6 + 7 * i:8 + 7 * i] == struct.pack("<H", 0xE001 + i) and last[10 + 7 * i:13 + 7 * i] == S.pack_xy(0.5, 0.5) for i in range(7)), last.hex())
            c.check("at most fifteen a second, not all forty", 5 <= len(radio.frames) <= 18, len(radio.frames))
            p.terminate()
            c.check("the strip is put back when it ends", await until(lambda: radio.log[-1] == "restore", 14), radio.log)

        c.section("keys")
        keys = {k: v for k, v in hub._keys().items() if k != "cert_form"}
        shown = json.dumps(await hub.status()) + (tmp / "hue_bridge.json").read_text() + logs.text
        c.check("never shown, logged or stored outside the secrets file", len(keys) == 6 and not any(v in shown for v in keys.values()))

        c.section("restarting and going back")
        await hub.close()
        again = made()
        again._box, again.old_port = (lambda: (dev, box)), hub.old_port
        await again.start()
        c.check("after a restart ZMM is the same bridge again", await until(lambda: again.bridge is not None)
                and again._keys() == hub._keys() and again.cfg["bridge_id"] == hub.cfg["bridge_id"])
        again.move("hue")
        await again._move
        c.check("back on the Hue bridge, and ZMM's ports closed", box.moves[-1] == OLD_ID and box.user == "old-user"
                and again.bridge is None and again.cfg["on"] is False, box.moves)
        await again.close()
    finally:
        B.hue_stream.StripRadio = real
        B.WATCH_S, B.SWITCH_S = saved
        logging.getLogger().removeHandler(logs)
        logging.getLogger().setLevel(logging.WARNING)
        await hub.close()
        await old.runner.cleanup()


def run() -> Checker:
    c = Checker("hue_bridge")
    asyncio.run(_sending(c))
    if B.zmm_huesync is None or not hasattr(B.zmm_huesync, "HueBridge"):
        print("\n  the bridge itself skipped (zmm_huesync not installed)")
        return c
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(_whole(c, Path(tmp)))
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

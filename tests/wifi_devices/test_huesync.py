"""
Hue Sync (modules/huesync.py and the zmm_huesync crate) against a stand-in box
on real TLS: trust, pairing, following the box, commands and refusals, silence,
and where its key goes. Without the wheel these are skipped.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import logging
import re
import ssl
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from harness import Checker

from modules import huesync as H
from modules import lan_devices as L

BOX_ID = "C42996ABCDEF"
TOKEN = "stand-in-token"
POLL = 0.25


def make_certs(folder: Path, box_id: str = BOX_ID):
    """Shaped like a real box's: P-256, no alternative names, the id as common name."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    def name(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    def cert(subject, issuer, key, signer, ca):
        b = (x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name(issuer))
             .public_key(key.public_key()).serial_number(x509.random_serial_number())
             .not_valid_before(datetime.datetime(2020, 1, 1)).not_valid_after(datetime.datetime(9999, 12, 31))
             .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
        if not ca:
            b = b.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        return b.sign(signer, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)

    root_key, key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
    root = cert("root-test", "root-test", root_key, root_key, True).decode()
    pem = folder / f"{box_id}.pem"
    pem.write_bytes(cert(box_id, "root-test", key, root_key, False) + key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return root, str(pem)


class StandIn:
    def __init__(self, pem: str):
        self.button = False         # held
        self.paired = True          # still accepts ZMM's token
        self.silent = False         # accepts, never answers
        self.streaming = None       # another app's name
        self.puts, self.requests, self.connections, self.unregistered = [], 0, 0, []
        self.bridges = []
        self.execution = {"mode": "passthrough", "lastSyncMode": "video", "syncActive": False, "hdmiSource": "input1",
                          "brightness": 100, "video": {"intensity": "moderate"}, "game": {"intensity": "high"},
                          "music": {"intensity": "subtle"}}
        self.device = {"name": "Sync Box", "deviceType": "HSB1", "uniqueId": BOX_ID, "apiLevel": 15,
                       "firmwareVersion": "3.6.0"}
        box = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            wbufsize = -1           # one packet per answer, as a real box sends

            def setup(self):
                super().setup()
                box.connections += 1

            def log_message(self, *a):
                pass

            def answer(self, status, body):
                raw = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                self.wfile.flush()

            def handle_any(self):
                box.requests += 1
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
                while box.silent:
                    time.sleep(0.05)
                path = self.path.removeprefix("/api/v1")
                if path == "/device":
                    return self.answer(200, box.device)
                if path == "/registrations" and self.command == "POST":
                    if not box.button:
                        return self.answer(400, {"code": 16, "message": "Invalid State"})
                    box.paired = True
                    return self.answer(200, {"registrationId": "7", "accessToken": TOKEN})
                if self.headers.get("Authorization") != f"Bearer {TOKEN}" or not box.paired:
                    return self.answer(401, {"code": 2, "message": "Unauthorized"})
                if self.command == "DELETE":
                    box.unregistered.append(path)
                    return self.answer(200, None)
                if self.command == "PUT" and path == "/hue":
                    box.bridges.append(body)
                    ok = (re.fullmatch("[0-9A-F]{16}", body.get("bridgeUniqueId", ""))
                          and re.fullmatch("[0-9A-F]{32}", body.get("clientKey", "")))
                    return self.answer(200, None) if ok else self.answer(400, {"code": 15, "message": "Invalid Value"})
                if self.command == "PUT" and path == "/execution":
                    box.puts.append(body)
                    if box.streaming and (body.get("syncActive") or body.get("mode") in H.zmm_huesync.MODES):
                        return self.answer(400, {"code": 16, "message": "Invalid State"})
                    box.apply(body)
                    return self.answer(200, None)
                return self.answer(200, box.everything())

            do_GET = do_PUT = do_POST = do_DELETE = handle_any

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *a):         # refused handshakes and dropped polls
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pem)
        self.server.socket = ctx.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def apply(self, body):
        e = self.execution
        for k, v in body.items():
            e[k] = {**e[k], **v} if isinstance(v, dict) else v
        if body.get("mode") in H.zmm_huesync.MODES:
            e["lastSyncMode"], e["syncActive"] = body["mode"], True
        elif "mode" in body:
            e["syncActive"] = False
        if "syncActive" in body:
            e["mode"] = e["lastSyncMode"] if body["syncActive"] else "passthrough"

    def everything(self):
        return {"device": self.device, "execution": self.execution,
                "hdmi": {"input1": {"name": "Player"}, "input2": {"name": "Console"}, "input3": {"name": "HDMI 3"},
                         "input4": {"name": ""}},
                "hue": {"username": "BRIDGE-KEY", "clientKey": "BRIDGE-KEY", "groups": {
                    "a": {"name": "Lounge TV", "active": bool(self.streaming), "owner": self.streaming or ""}}}}

    def close(self):
        self.silent = False
        self.server.shutdown()
        self.server.server_close()


async def until(test, seconds=5.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if test():
            return True
        await asyncio.sleep(0.02)
    return bool(test())


class Logs(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.text = ""

    def emit(self, record):
        self.text += record.getMessage() + "\n"


async def _box_tests(c: Checker, tmp: Path) -> None:
    root, pem = make_certs(tmp)
    _, other_pem = make_certs(tmp, "C42996000000")
    box, stranger = StandIn(pem), StandIn(other_pem)
    logs, level = Logs(), logging.getLogger().level
    logging.getLogger().addHandler(logs)
    logging.getLogger().setLevel(logging.DEBUG)
    seen, engine = [], []

    async def broadcast(kind, payload):
        seen.append(payload)

    async def evaluate(ieee, changed):
        engine.append(changed)

    hub = H.HueSyncHub(path=tmp / "h.json", broadcast=broadcast, evaluate=evaluate, root_pem=root, poll_s=POLL)

    async def refusal(*a):
        try:
            await asyncio.to_thread(H.zmm_huesync.SyncBox(*a).probe)
            return ""
        except ValueError as e:
            return str(e)

    try:
        c.section("trust")
        c.check("a box whose certificate isn't from the right root is refused",
                "isn't a Philips" in await refusal("127.0.0.1", stranger.port, None, None, root))
        c.check("so is the stand-in under Philips' own root", "isn't a Philips" in await refusal("127.0.0.1", box.port))
        c.check("so is a genuine box with another id",
                BOX_ID in await refusal("127.0.0.1", box.port, "C42996000000", TOKEN, root))
        c.check("and none of them was sent a request", box.requests == 0 and stranger.requests == 0,
                (box.requests, stranger.requests))
        try:
            await asyncio.to_thread(H.zmm_huesync.SyncBox("127.0.0.1", box.port, BOX_ID, TOKEN, root).use_bridge,
                                    "001788fffe00abcd", "Some-user", "ab" * 16)
            why = None
        except ValueError as e:
            why = str(e)
        c.check("a bridge's id and key go out in capitals", why is None and box.bridges
                == [{"bridgeUniqueId": "001788FFFE00ABCD", "username": "Some-user", "clientKey": "AB" * 16}], (why, box.bridges))
        await asyncio.sleep(0.2)
        box.connections = 0

        c.section("switching on and pairing")
        await hub.start()
        at = {"host": "127.0.0.1", "port": box.port}
        try:
            await hub.add(at)
            c.check("nothing pairs while it is off", False)
        except ValueError:
            c.check("nothing pairs while it is off", not hub.enabled and box.connections == 0)
        await hub.set_enabled(True)
        r = await hub.add(at)
        c.check("it waits for the button", r == {"waiting": True, "name": "Sync Box"} and not hub.devices, r)
        await hub.add(at)
        c.check("asking again keeps the one connection", box.connections == 1, box.connections)
        box.button = True
        r = await hub.add(at)
        dev = hub.devices.get(BOX_ID.lower())
        c.check("held, it pairs", dev is not None and r.get("has_credentials") is True, r)
        c.check("the key goes in the secrets file only", hub.creds(BOX_ID.lower()) == {"token": TOKEN}
                and TOKEN not in (tmp / "h.json").read_text() and TOKEN not in json.dumps([r, hub.list()]))

        c.section("following the box")
        c.check("it comes online", await until(lambda: dev.online), dev.error)
        s = dev.state
        c.check("power, sync, mode, intensity, brightness and input",
                [s.get(k) for k in ("state", "light_sync", "mode", "intensity", "level", "input", "input_name")]
                == ["ON", "OFF", "video", "moderate", 50, "input1", "Player"], s)
        names = next(x for x in dev.controls if x["command"] == "input")["options"]
        c.check("inputs are offered by name", [o["label"] for o in names] == ["Player", "Console", "HDMI 3", "HDMI 4"], names)
        c.check("the bridge's keys stay in the controller",
                "BRIDGE-KEY" not in json.dumps([seen, dev.to_device_list_entry()]))
        box.apply({"mode": "game"})
        box.execution["hdmiSource"] = "input2"
        t = time.monotonic()
        c.check("a change made on the box shows on the next poll",
                await until(lambda: s.get("mode") == "game" and s["input_name"] == "Console", 2), s)
        took = time.monotonic() - t
        c.check("which at 3 s is inside 5 s", took - POLL + H.POLL_S < 5, took)
        c.check("and reaches the rule engine",
                any(e.get("mode") == "game" and e.get("light_sync") == "ON" for e in engine), engine[-2:])
        n = len(engine)
        await asyncio.sleep(POLL * 4)
        c.check("polls that find nothing new trigger nothing", len(engine) == n, engine[n:])

        c.section("commands")
        for cmd, value, sent, key, want in (
                ("brightness", 80, {"brightness": 160}, "level", 80), ("mode", "music", {"mode": "music"}, "mode", "music"),
                ("intensity", "intense", {"music": {"intensity": "intense"}}, "intensity", "intense"),
                ("input", "input3", {"hdmiSource": "input3"}, "input", "input3"),
                ("light_sync", "OFF", {"syncActive": False}, "light_sync", "OFF"),
                ("off", None, {"mode": "powersave"}, "state", "OFF"), ("light_sync", "ON", {"mode": "music"}, "state", "ON"),
                ("toggle", None, {"mode": "powersave"}, "on", False), ("on", None, {"mode": "passthrough"}, "on", True)):
            r = await dev.send_command(cmd, value, endpoint_id=1)
            c.check(f"{cmd} {'' if value is None else value}".strip(), r == {"success": True} and box.puts[-1] == sent
                    and dev.state[key] == want, (r, box.puts[-1:], dev.state.get(key)))

        c.section("refusals")
        box.streaming = "Hue Sync PC"
        r = await dev.send_command("mode", "video")
        c.check("another app streaming: it says which, and where", r["success"] is False
                and "Hue Sync PC" in r["error"] and "Lounge TV" in r["error"], r)
        c.check("the real mode still shows", dev.state["mode"] == "music" and dev.state["light_sync"] == "OFF", dev.state)
        box.streaming = None
        n = len(box.puts)
        for bad in (("mode", "powersave"), ("input", "Console"), ("brightness", "lots"), ("reboot", None)):
            r = await dev.send_command(*bad)
            c.check(f"{bad[0]} {bad[1] or ''}".strip() + " is refused before it is sent",
                    r["success"] is False and len(box.puts) == n, r)
        c.check("all on one connection after pairing", box.connections <= 2, box.connections)

        c.section("silence")
        box.silent = True
        worst, last = 0.0, time.monotonic()
        t = last
        slow = asyncio.create_task(dev.send_command("brightness", 10))
        while (dev.online is not False or not slow.done()) and time.monotonic() - t < 35:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            worst, last = max(worst, now - last), now
        c.check("a silent box is reported gone", dev.online is False and "127.0.0.1" in (dev.error or ""), dev.error)
        r = await slow
        c.check("its command fails with the controller's own reason", r["success"] is False and "127.0.0.1" in r["error"], r)
        c.check("and the rest of ZMM never waited", worst < 0.1, worst)
        print(f"         settled after {last - t:.1f} s, longest pause {worst * 1000:.0f} ms")
        box.silent = False
        t = time.monotonic()
        c.check("back, it is online again", await until(lambda: dev.online, 20), dev.error)
        print(f"         back after {time.monotonic() - t:.1f} s")

        c.section("unpaired and removed")
        box.paired = False
        c.check("a box that dropped ZMM says to pair again",
                await until(lambda: dev.online is False and "Pair it again" in (dev.error or ""), 5), dev.error)
        await hub.add(at)
        again = hub.devices[BOX_ID.lower()]
        c.check("pairing again renews it in place", len(hub.devices) == 1 and await until(lambda: again.online))
        await hub.set_enabled(False)
        c.check("switched off: gone from the list and the engine, still paired",
                hub.device_entries() == [] and hub.automation_devices() == {} and len(hub.list()) == 1)
        n = box.requests
        await asyncio.sleep(POLL * 4)
        c.check("and the box is left alone", box.requests - n <= 1, box.requests - n)
        back = H.HueSyncHub(path=tmp / "h.json", root_pem=root, poll_s=POLL)
        c.check("off survives a restart", back.enabled is False and len(back.devices) == 1)
        await hub.set_enabled(True)
        c.check("on again, it reconnects", await until(lambda: hub.devices[BOX_ID.lower()].online))
        await hub.delete(BOX_ID.lower())
        c.check("removed: the box forgets ZMM, and ZMM the key", box.unregistered == ["/registrations/7"]
                and hub.creds(BOX_ID.lower()) == {}, box.unregistered)
        c.check("the key was never logged", logs.text and TOKEN not in logs.text, logs.text[:300])
    finally:
        logging.getLogger().removeHandler(logs)
        logging.getLogger().setLevel(level)
        await hub.stop()
        box.close()
        stranger.close()


def run() -> Checker:
    c = Checker("huesync")
    with tempfile.TemporaryDirectory() as tmp:
        saved, L.SECRETS_FILE = L.SECRETS_FILE, str(Path(tmp) / "secrets.yaml")
        try:
            if H.zmm_huesync is None:
                print("\n  box tests skipped (zmm_huesync wheel not installed)")
            else:
                asyncio.run(_box_tests(c, Path(tmp)))
        finally:
            L.SECRETS_FILE = saved
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

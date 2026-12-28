"""
ZMM in the Hue bridge's place: the sync box streams to ZMM, and ZMM streams to the
TV strip over Zigbee (docs/hue-sync.md, "Without the Hue bridge").

The receiving half is Rust (zmm_huesync/src/bridge.rs). This half sends the newest
colours to the strip, and moves the box between ZMM and the Hue bridge.
"""

import asyncio
import fcntl
import json
import logging
import os
import secrets
import socket
import struct
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from modules import hue_presets, hue_stream, secrets_file
from modules.discovery import _primary_ipv4
from modules.huesync import NOT_BUILT, get_huesync_hub, zmm_huesync

logger = logging.getLogger("hue_bridge")

SECTION = "hue_bridge"
SIOCGIFADDR = 0x8915
MDNS_TYPE = "_hue._tcp.local."
HTTPS_PORT, STREAM_PORT = 443, 2100        # fixed: the box knows no others
RATE = 15                                  # colours a second; the strip test's comfortable speed
FADE = int(65536 / RATE / 2.56)            # one colour's time: each ends as the next arrives
FAILS_BEFORE_REST = 5
REST_S = 2.0
CHECK_EVERY_S = 10.0
ZONES_EVERY_S = 60.0                       # a strip that lost power forgets its zones, and may not say so
PING_SYNCING_S, PING_IDLE_S = 10.0, 60.0
CERT_FORM = 2           # raised when bridge_identity's certificate changes shape
SWITCH_S = 60.0
WATCH_S = 2.0
# Seven zones on the 55-inch strip, as the Hue app placed them: (x, z), up, across and down.
PLACES = ((-0.4, -0.4), (-0.4, 0.0), (-0.4, 0.4), (0.0, 0.4), (0.4, 0.4), (0.4, 0.0), (0.4, -0.4))
SEGMENTS = ((0, 2), (2, 2), (4, 4), (8, 4), (12, 4), (16, 2), (18, 2))


def own_bridge_id(ip: Optional[str]) -> str:
    """A bridge id made as Hue makes them, from this machine's network card."""
    mac = ""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for _, name in socket.if_nameindex():
            try:
                got = fcntl.ioctl(s, SIOCGIFADDR, struct.pack("256s", name.encode()[:15]))
                if socket.inet_ntoa(got[20:24]) == ip:
                    mac = Path(f"/sys/class/net/{name}/address").read_text().strip().replace(":", "")
            except OSError:         # no address of its own
                continue
    if len(mac) != 12 or int(mac, 16) == 0:
        mac = f"{uuid.getnode():012x}"
    return f"{mac[:6]}fffe{mac[6:]}".lower()


def resources(bridge_id: str, name: str, strip: Dict[str, str]) -> Dict[str, Any]:
    """What a real bridge says about one strip in one TV area. Ids never change for a bridge id."""
    rid = lambda what: str(uuid.uuid5(uuid.NAMESPACE_URL, f"zmm:{bridge_id}:{what}"))     # noqa: E731
    ref = lambda what, kind: {"rid": rid(what), "rtype": kind}                             # noqa: E731
    ent = ref("strip-ent", "entertainment")
    maker = {"manufacturer_name": "Signify Netherlands B.V.", "certified": True}
    centre = {"x": 0.0, "y": 0.8, "z": 0.0}
    area = {
        "id": rid("area"), "type": "entertainment_configuration", "id_v1": "/groups/200", "name": name, "status": "inactive",
        "configuration_type": "screen", "metadata": {"name": name},
        "stream_proxy": {"mode": "auto", "node": ref("bridge-ent", "entertainment")},
        "channels": [{"channel_id": i, "position": {"x": x, "y": 0.8, "z": z}, "members": [{"service": ent, "index": i}]}
                     for i, (x, z) in enumerate(PLACES)],
        "locations": {"service_locations": [{"service": ent, "positions": [centre], "equalization_factor": 1.0, "position": centre}]},
        "light_services": [ref("light", "light")]}
    items = [
        area,
        {"id": rid("bridge"), "type": "bridge", "owner": ref("bridge-dev", "device"), "bridge_id": bridge_id,
         "time_zone": {"time_zone": "Etc/UTC"}},
        {"id": rid("bridge-dev"), "type": "device", "identify": {}, "metadata": {"name": "ZMM", "archetype": "bridge_v2"},
         "product_data": {**maker, "model_id": "BSB002", "product_name": "Hue Bridge", "product_archetype": "bridge_v2",
                          "software_version": "6.7.1978827000"},
         "services": [ref("bridge", "bridge"), ref("bridge-ent", "entertainment")]},
        {"id": rid("bridge-ent"), "type": "entertainment", "owner": ref("bridge-dev", "device"), "renderer": False,
         "proxy": True, "equalizer": False, "max_streams": 1},
        {"id": rid("strip-dev"), "type": "device", "id_v1": "/lights/1", "identify": {},
         "metadata": {"name": strip["name"], "archetype": "hue_lightstrip_tv"},
         "product_data": {**maker, "model_id": strip["model"], "product_name": "Hue play gradient lightstrip",
                          "product_archetype": "hue_lightstrip_tv", "software_version": "1.163.6"},
         "services": [ref("light", "light"), ent, ref("strip-zb", "zigbee_connectivity")]},
        {"id": ent["rid"], "type": "entertainment", "id_v1": "/lights/1", "owner": ref("strip-dev", "device"), "renderer": True,
         "renderer_reference": ref("light", "light"), "proxy": True, "equalizer": True,
         "segments": {"configurable": False, "max_segments": 10, "segments": [{"start": s, "length": n} for s, n in SEGMENTS]}},
        {"id": rid("strip-zb"), "type": "zigbee_connectivity", "id_v1": "/lights/1", "owner": ref("strip-dev", "device"),
         "status": "connected", "mac_address": strip["ieee"]},
        {"id": rid("light"), "type": "light", "id_v1": "/lights/1", "owner": ref("strip-dev", "device"), "mode": "normal",
         "metadata": {"name": strip["name"], "archetype": "hue_lightstrip_tv", "function": "mixed"}, "identify": {},
         "on": {"on": True}, "dimming": {"brightness": 100.0, "min_dim_level": 0.01},
         "color": {"xy": {"x": 0.3127, "y": 0.329}, "gamut_type": "C",
                   "gamut": {"red": {"x": 0.6915, "y": 0.3083}, "green": {"x": 0.17, "y": 0.7}, "blue": {"x": 0.1532, "y": 0.0475}}},
         "gradient": {"points": [], "mode": "interpolated_palette", "points_capable": 5,
                      "mode_values": ["interpolated_palette"], "pixel_count": 20}}]
    config = {"name": "ZMM", "datastoreversion": "172", "swversion": "1978827000", "apiversion": "1.78.0",
              "mac": ":".join((bridge_id[:6] + bridge_id[10:])[i:i + 2] for i in range(0, 12, 2)),
              "bridgeid": bridge_id.upper(), "factorynew": False, "replacesbridgeid": None, "modelid": "BSB002",
              "starterkitid": ""}
    return {"area": area["id"], "resources": items, "config": config}


class Sender:
    """The newest colours to the strip while the box streams, and the strip put back after."""

    def __init__(self, bridge, radio: Callable[[], Any], ping: Callable[[], Any], clock=time.monotonic, scale: float = 1.0,
                 turn: Callable[[], Any] = lambda: hue_presets.tv_turn("")):
        self.bridge, self._radio, self._ping, self.clock, self.scale, self._turn = bridge, radio, ping, clock, scale, turn
        self.streaming = asyncio.Event()
        self.sent = self.failed = self.skipped = 0
        self.problem: Optional[str] = None
        self.times: deque = deque(maxlen=600)
        self.pings = {True: deque(maxlen=200), False: deque(maxlen=200)}
        self._counter = 0
        self._tasks = [asyncio.create_task(self._run()), asyncio.create_task(self._measure())]

    async def close(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def status(self) -> Dict[str, Any]:
        return {"sent": self.sent, "failed": self.failed, "skipped": self.skipped, "rate": RATE, "problem": self.problem,
                "send": hue_stream.spread(list(self.times)),
                "others": {"syncing": hue_stream.spread(list(self.pings[True])), "not_syncing": hue_stream.spread(list(self.pings[False]))}}

    async def _sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds * self.scale)

    async def _measure(self) -> None:
        """How long other devices take to answer, syncing and not."""
        ping, idle = None, 0.0
        while True:
            syncing = self.streaming.is_set()
            idle = 0.0 if syncing else idle - PING_SYNCING_S
            if idle > 0:
                await self._sleep(PING_SYNCING_S)
                continue
            if not syncing:
                idle = PING_IDLE_S
            try:
                ping = ping or self._ping()
                took = await ping() * 1000
                if syncing == self.streaming.is_set():
                    self.pings[syncing].append(took)
            except Exception:           # nothing to ask yet, or no answer: neither is a time
                pass
            await self._sleep(PING_SYNCING_S)

    async def _run(self) -> None:
        while True:
            await self.streaming.wait()
            try:
                await self._stream()
                self.problem = None
            except Exception as e:
                self.problem = str(e) or type(e).__name__
                logger.warning("[hue_bridge] strip: %s", self.problem)
                await self._sleep(REST_S)

    async def _stream(self) -> None:
        async with self._turn() as turn:
            radio = self._radio()
            before = turn.before or await radio.capture()
            try:
                while self.streaming.is_set():
                    try:
                        addresses = await radio.zones()
                        self.problem = None
                        await self._colours(radio, addresses)
                    except Exception as e:
                        # The strip may be back at any time, so keep trying while the box streams.
                        self.problem = f"The strip isn't answering: {e or type(e).__name__}"
                        await self._sleep(REST_S)
            finally:
                self._counter += 1
                end = hue_stream.stop(self._counter)
                await asyncio.shield(radio.send(hue_stream.CMD_STOP, end, ack=True) if turn.returns() else radio.restore(before, end))

    async def _colours(self, radio, addresses: List[int]) -> None:
        """Until the stream ends; raises when the strip stops taking them."""
        period, last, row = self.scale / RATE, 0, 0
        checked = mapped = self.clock()
        while self.streaming.is_set():
            start = self.clock()
            got = self.bridge.latest(last)
            if got is not None:
                if last:
                    self.skipped += got[0] - last - 1
                last = got[0]
                zones = [(addresses[c], level, x, y) for c, level, x, y in got[1] if c < len(addresses)]
                self._counter += 1
                try:
                    async with asyncio.timeout(hue_stream.SEND_TIMEOUT_S):
                        await radio.send(hue_stream.CMD_FRAME, hue_stream.frame(self._counter, zones, FADE))
                    self.times.append((self.clock() - start) * 1000)
                    self.sent, row = self.sent + 1, 0
                except Exception:
                    self.failed, row = self.failed + 1, row + 1
                    if row >= FAILS_BEFORE_REST:
                        raise
            if start - checked >= CHECK_EVERY_S * self.scale:
                await radio.check()
                checked = self.clock()
            if start - mapped >= ZONES_EVERY_S * self.scale:
                await radio.send(hue_stream.CMD_ZONES, hue_stream.zone_map(addresses), ack=True)
                mapped = self.clock()
            await asyncio.sleep(max(period / 8, start + period - self.clock()))


class HueBridge:
    """One sync box, one strip. Off until an admin moves the box here."""

    old_port = 443

    def __init__(self, service: Callable[[], Any], data_dir: Optional[str] = None, secrets_path: Optional[str] = None,
                 ports=(HTTPS_PORT, STREAM_PORT), announce: bool = True, ip: Callable[[], Optional[str]] = _primary_ipv4):
        self._service, self._secrets, self._ports, self._announce, self._ip = service, secrets_path, ports, announce, ip
        self._file = Path(data_dir or os.environ.get("ZMM_DATA_DIR", "./data")) / "hue_bridge.json"
        try:
            self.cfg: Dict[str, Any] = json.loads(self._file.read_text())
        except (OSError, ValueError):
            self.cfg = {}
        self.bridge = None
        self.sender: Optional[Sender] = None
        self.error: Optional[str] = None
        self.moving: Optional[str] = None
        self._zc = None
        self._move: Optional[asyncio.Task] = None
        self._start: Optional[asyncio.Task] = None

    # Stored
    def _save(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.cfg, indent=2))
        os.replace(tmp, self._file)

    def _keys(self) -> Dict[str, str]:
        return secrets_file.read_section(SECTION, self._secrets)

    def _identity(self):
        # In capitals, as a real bridge's certificate and as the box is told it.
        return zmm_huesync.bridge_identity(self.cfg["bridge_id"].upper())

    def _own_keys(self) -> Dict[str, str]:
        keys = self._keys()
        if not keys.get("username"):
            self.cfg["bridge_id"] = own_bridge_id(self._ip())
            self.cfg["app_id"] = str(uuid.uuid4())
            cert, key = self._identity()
            keys = {**keys, "username": secrets.token_urlsafe(30), "client_key": secrets.token_hex(16), "cert": cert, "key": key,
                    "cert_form": CERT_FORM}
            secrets_file.write_section(SECTION, keys, self._secrets)
            self._save()
        elif keys.get("cert_form") != CERT_FORM:        # saved in a shape the box refuses
            cert, key = self._identity()
            keys = {**keys, "cert": cert, "key": key, "cert_form": CERT_FORM}
            secrets_file.write_section(SECTION, keys, self._secrets)
        return keys

    # The box
    def _box(self):
        hub = get_huesync_hub()
        if zmm_huesync is None:
            raise ValueError(NOT_BUILT)
        if hub is None or not hub.enabled or not hub.devices:
            raise ValueError("Pair the sync box first")
        dev = hub.devices.get(self.cfg.get("box", "")) or next(iter(hub.devices.values()))
        return dev, hub._box(dev.cfg["host"], dev.cfg["port"], dev.cfg["id"], hub.creds(dev.cfg["id"]).get("token"))

    async def _box_bridge(self, box=None) -> Dict[str, Any]:
        box = box or self._box()[1]
        return json.loads(await asyncio.to_thread(box.bridge))

    # What the page shows
    async def status(self) -> Dict[str, Any]:
        out = {"built": zmm_huesync is not None, "on": self.bridge is not None, "moving": self.moving, "error": self.error,
               "strips": hue_stream.strips(self._service()), "strip": self.cfg.get("strip"),
               "way_back": {k: self.cfg["old"][k] for k in ("id", "host")} if self.cfg.get("old") else None,
               "stream": json.loads(self.bridge.status() or "null") if self.bridge else None,
               "sender": self.sender.status() if self.sender else None, "box": None}
        try:
            box = await self._box_bridge()
            out["box"] = {**box, "uses": "zmm" if self._ours(box) else "hue" if box.get("id") else None}
        except ValueError as e:
            out["box_error"] = str(e)
        return out

    def _ours(self, box: Dict[str, Any]) -> bool:
        return bool(self.cfg.get("bridge_id")) and str(box.get("id") or "").lower() == self.cfg["bridge_id"]

    # The way back
    async def save_way_back(self) -> Dict[str, Any]:
        """One try at a key of ZMM's own from the box's Hue bridge; waits for its button."""
        box = await self._box_bridge()
        if self._ours(box):
            raise ValueError("The box already uses ZMM")
        host, wanted = box.get("ip"), str(box.get("id") or "").lower()
        if not host or not wanted:
            raise ValueError("The box doesn't say which Hue bridge it uses")
        got = await self._ask_bridge(host, wanted)
        if got is None:
            return {"waiting": True}
        secrets_file.write_section(SECTION, {**self._keys(), "old_username": got[0], "old_client_key": got[1]}, self._secrets)
        self.cfg["old"] = {"id": wanted, "host": host}
        self._save()
        return {"waiting": False}

    async def _ask_bridge(self, host: str, wanted: str):
        import aiohttp
        base = f"https://{host}:{self.old_port}"
        try:
            # Its certificate names no address and has a private root; the id below is what is checked.
            async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=False),
                                             timeout=aiohttp.ClientTimeout(total=8)) as http:
                async with http.get(f"{base}/api/config") as r:
                    if str((await r.json(content_type=None)).get("bridgeid", "")).lower() != wanted:
                        raise ValueError(f"The bridge at {host} isn't the one the box uses")
                async with http.post(f"{base}/api", json={"devicetype": "zmm#hub", "generateclientkey": True}) as r:
                    answer = (await r.json(content_type=None))[0]
                if answer.get("error", {}).get("type") == 101:
                    return None
                made = answer.get("success") or {}
                user, key = made.get("username"), made.get("clientkey")
                if not user or len(key or "") != 32:
                    raise ValueError("The Hue bridge didn't give ZMM a key")
                async with http.get(f"{base}/auth/v1", headers={"hue-application-key": user}) as r:
                    if r.status != 200 or not r.headers.get("hue-application-id"):
                        raise ValueError("The Hue bridge didn't accept the key it gave")
                return user, key
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            raise ValueError(f"The Hue bridge at {host} doesn't answer. Plug it in, wait a minute and try again") from None

    # On and off
    async def start(self) -> None:
        """At ZMM's start: carries on if the box was left on ZMM."""
        if self.cfg.get("on"):
            self._start = asyncio.create_task(self._keep_opening())

    async def _keep_opening(self) -> None:
        while self.bridge is None:
            try:
                await self._open()
            except ValueError as e:
                self.error = str(e)
                logger.warning("[hue_bridge] %s", e)
                await asyncio.sleep(30)

    async def close(self) -> None:
        for t in (self._move, self._start):
            if t and not t.done():
                t.cancel()
                await asyncio.gather(t, return_exceptions=True)
        await self._shut()

    def _strip(self) -> Dict[str, str]:
        found = hue_stream.strips(self._service())
        strip = next((s for s in found if s["ieee"] == self.cfg.get("strip")), None) or (found[0] if found else None)
        if strip is None:
            raise ValueError("No Hue gradient strip has joined ZMM")
        return strip

    async def _open(self) -> None:
        if self.bridge is not None:
            return
        dev, _ = self._box()
        ip, strip = self._ip(), self._strip()
        if not ip:
            raise ValueError("ZMM has no network address")
        keys = self._own_keys()
        self.cfg.update(box=dev.cfg["id"], strip=strip["ieee"])
        model = hue_stream.strip_model(self._service().devices[strip["ieee"]].zigpy_dev)
        try:
            box_ip = await asyncio.to_thread(socket.gethostbyname, dev.cfg["host"])
        except OSError:
            raise ValueError(f"{dev.cfg['host']} can't be found on the network") from None
        made = resources(self.cfg["bridge_id"], "TV", {**strip, "model": model})
        self.cfg["area"] = made["area"]
        bridge = zmm_huesync.HueBridge(json.dumps({
            "ip": ip, "https_port": self._ports[0], "stream_port": self._ports[1], "box_ip": box_ip,
            "username": keys["username"], "client_key": keys["client_key"], "app_id": self.cfg["app_id"],
            "cert_pem": keys["cert"], "key_pem": keys["key"], **made}))
        loop = asyncio.get_running_loop()
        # Called on the bridge's own threads.
        self.ports = await asyncio.to_thread(bridge.start, lambda e: loop.call_soon_threadsafe(self._on_event, json.loads(e)))
        self.bridge = bridge
        self.sender = Sender(bridge, lambda: hue_stream.StripRadio(self._service(), self.cfg["strip"]),
                             lambda: hue_stream.ordinary_ping(self._service(), self.cfg["strip"]),
                              turn=lambda: hue_presets.tv_turn(self.cfg["strip"]))
        self.error = None
        if self._announce:
            await self._advertise(ip)
        self._save()

    def _on_event(self, event: Dict[str, Any]) -> None:
        if event["event"] == "problem":
            logger.warning("[hue_bridge] %s", event["error"])
        elif self.sender is not None:
            logger.info("[hue_bridge] colour stream %s", "started" if event["on"] else "ended")
            (self.sender.streaming.set if event["on"] else self.sender.streaming.clear)()

    async def _advertise(self, ip: str) -> None:
        """The box looks for its bridge by id; it is never told an address."""
        from zeroconf import ServiceInfo
        from zeroconf.asyncio import AsyncZeroconf
        bid = self.cfg["bridge_id"]
        name = f"Hue Bridge - {bid[-6:].upper()}"
        self._zc = AsyncZeroconf()
        await self._zc.async_register_service(ServiceInfo(
            MDNS_TYPE, f"{name}.{MDNS_TYPE}", addresses=[socket.inet_aton(ip)], port=self._ports[0],
            properties={"bridgeid": bid, "modelid": "BSB002"}, server=f"{bid}.local."), allow_name_change=True)

    async def _shut(self) -> None:
        bridge, sender, zc = self.bridge, self.sender, self._zc
        self.bridge = self.sender = self._zc = None
        if zc is not None:
            await zc.async_unregister_all_services()
            await zc.async_close()
        if bridge is not None:
            await asyncio.to_thread(bridge.stop)
        if sender is not None:
            sender.streaming.clear()
            await sender.close()

    # Moving the box
    def move(self, to: str) -> None:
        if to not in ("zmm", "hue"):
            raise ValueError("Move the box to zmm or hue")
        if self._move and not self._move.done():
            raise ValueError("The box is already being moved")
        self._box()
        if not self.cfg.get("old") or not self._keys().get("old_client_key"):
            raise ValueError("Save the way back to the Hue bridge first")
        if to == "zmm":
            self._strip()
        self.moving, self.error = to, None
        self._move = asyncio.create_task(self._moving(to))

    async def _moving(self, to: str) -> None:
        try:
            await (self._to_zmm() if to == "zmm" else self._to_hue())
        except Exception as e:
            self.error = str(e) or type(e).__name__
            logger.warning("[hue_bridge] move to %s: %s", to, self.error)
        finally:
            self.moving = None

    async def _use_old(self, box) -> None:
        keys = self._keys()
        await asyncio.to_thread(box.use_bridge, self.cfg["old"]["id"], keys["old_username"], keys["old_client_key"])

    async def _to_zmm(self) -> None:
        await self._open()
        box = self._box()[1]
        keys = self._keys()
        try:
            await asyncio.to_thread(box.use_bridge, self.cfg["bridge_id"], keys["username"], keys["client_key"])
            until, now, chosen = time.monotonic() + SWITCH_S, {}, False
            while time.monotonic() < until:
                await asyncio.sleep(WATCH_S)
                try:
                    now = await self._box_bridge(box)
                except ValueError:
                    continue
                if not self._ours(now):
                    continue
                if now.get("state") in ("connected", "streaming", "busy"):
                    self.cfg["on"] = True
                    self._save()
                    return
                if now.get("state") == "invalidgroup" and now.get("areas") and not chosen:
                    chosen = True
                    await asyncio.to_thread(box.use_area, now["areas"][0]["id"])
            stream = json.loads(self.bridge.status() or "{}")
            why = stream.get("problem") or ("it never reached ZMM; is a firewall on the hub blocking ports 443 and 2100?"
                                            if not stream.get("requests") else f"it stayed \"{now.get('state')}\"")
            raise ValueError(f"The box didn't accept ZMM: {why}")
        except (Exception, asyncio.CancelledError) as e:
            # The box must never be left pointing at a bridge that isn't there.
            try:
                await self._use_old(box)
                after = "It was put back on the Hue bridge"
            except ValueError as why:
                after = f"It couldn't be put back on the Hue bridge either: {why}"
            finally:
                await self._shut()
            if isinstance(e, asyncio.CancelledError):
                raise
            raise ValueError(f"{e}. {after}") from None

    async def _to_hue(self) -> None:
        await self._use_old(self._box()[1])
        self.cfg["on"] = False
        self._save()
        await self._shut()


_bridge: Optional[HueBridge] = None


def get_hue_bridge() -> Optional[HueBridge]:
    return _bridge


def set_hue_bridge(b: Optional[HueBridge]) -> None:
    global _bridge
    _bridge = b

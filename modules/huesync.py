"""
Philips Hue Play HDMI Sync Box: the thin side of the Rust controller
(zmm_huesync), which does all the talking to the box. See docs/hue-sync.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

from modules.lan_devices import LanDevice, LanDeviceHub, check_host, slug

try:
    import zmm_huesync
    zmm_huesync.SyncBox     # without the wheel, the crate's source folder imports as an empty package
except (ImportError, AttributeError):
    zmm_huesync = None

logger = logging.getLogger("huesync")

POLL_S = 3.0                # the box pushes nothing
COMMAND_TIMEOUT_S = 40.0    # above the controller's own limits, so its reason wins
PAIRING_TTL_S = 120.0
MIN_API_LEVEL = 7
NOT_BUILT = "Hue Sync isn't in this build of ZMM"

_LABELS = {"video": "Video", "music": "Music", "game": "Game", "subtle": "Subtle",
           "moderate": "Moderate", "high": "High", "intense": "Intense"}


def _select(command: str, label: str, options: Dict[str, str]) -> Dict[str, Any]:
    return {"command": command, "label": label, "type": "select", "endpoint_id": 1,
            "options": [{"value": v, "label": text} for v, text in options.items()]}


def controls_for(inputs: Dict[str, str]) -> List[Dict[str, Any]]:
    """Inputs go by the box's own ids; their names, which can change, are only labels."""
    named = lambda values: {v: _LABELS.get(v, v) for v in values}      # noqa: E731
    out = [{"command": c, "label": c.title(), "endpoint_id": 1} for c in ("on", "off", "toggle")]
    out += [_select("light_sync", "Light sync", {"ON": "On", "OFF": "Off"}),
            _select("mode", "Mode", named(zmm_huesync.MODES)),
            _select("intensity", "Intensity", named(zmm_huesync.INTENSITIES)),
            {"command": "brightness", "label": "Brightness", "type": "slider", "min": 0, "max": 100,
             "endpoint_id": 1}]
    if inputs:
        out.append(_select("input", "HDMI input", inputs))
    return out


class HueSyncSession:
    def __init__(self, hub: "HueSyncHub", dev: LanDevice, box):
        self.hub, self.dev, self.box = hub, dev, box
        self._events: asyncio.Queue = asyncio.Queue()
        self._waiting: Dict[int, asyncio.Future] = {}
        self._last_id = 0

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        # Called on the box's own thread.
        self.box.start(lambda e: loop.call_soon_threadsafe(self._events.put_nowait, e), self.hub.poll_s)
        while True:
            event = json.loads(await self._events.get())
            if event["event"] == "state":
                info = event["info"]
                self.dev.model = info.get("model") or self.dev.model
                await self.hub.publish(self.dev, event["state"], controls_for(info["inputs"]), ["switch"])
            elif event["event"] == "offline":
                logger.info("[huesync] %s: %s", self.dev.cfg["id"], event["error"])
                await self.hub.offline(self.dev, event["error"])
            else:
                reply = self._waiting.pop(event["id"], None)
                if reply is not None and not reply.done():
                    reply.set_result(event["error"])

    async def command(self, command: str, value: Any, endpoint: Optional[int]) -> None:
        self._last_id += 1
        request = self._last_id
        self._waiting[request] = reply = asyncio.get_running_loop().create_future()
        try:
            self.box.command(request, command, json.dumps(value))
            error = await asyncio.wait_for(reply, COMMAND_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise ValueError("The box didn't answer") from None
        finally:
            self._waiting.pop(request, None)
        if error:
            raise ValueError(error)

    async def close(self) -> None:
        self.box.stop()
        for reply in self._waiting.values():
            if not reply.done():
                reply.set_result("The box was disconnected")


class HueSyncHub(LanDeviceHub):
    kind = "huesync"
    manufacturer = "Philips Hue"
    default_port = 443
    secret_fields = ("token",)
    mdns_types = ("_huesync._tcp.local.",)
    enabled = False

    def __init__(self, *a, root_pem: Optional[str] = None, poll_s: float = POLL_S, **kw):
        self._root_pem = root_pem           # tests only: their stand-in box's root
        self.poll_s = poll_s
        self._pairing: Optional[Dict[str, Any]] = None
        self._pair_lock = asyncio.Lock()
        super().__init__(*a, **kw)

    def _box(self, host: str, port: int, box_id: Optional[str] = None, token: Optional[str] = None):
        return zmm_huesync.SyncBox(host, port, box_id, token, self._root_pem)

    def device_type(self, dev: LanDevice) -> str:
        return "HueSync"

    # On and off
    def _load_extra(self, raw: Dict[str, Any]) -> None:
        self.enabled = raw.get("enabled") is True

    def _doc(self) -> Dict[str, Any]:
        return {"enabled": self.enabled, **super()._doc()}

    def status(self) -> Dict[str, Any]:
        return {"enabled": self.enabled, "built": zmm_huesync is not None,
                "error": None if zmm_huesync else NOT_BUILT}

    async def set_enabled(self, on: bool) -> Dict[str, Any]:
        if on and zmm_huesync is None:
            raise ValueError(NOT_BUILT)
        if on != self.enabled:
            self.enabled = on
            self._save()
            for dev in list(self.devices.values()):
                if on:
                    self._start(dev)
                else:
                    await self._stop(dev)
                    dev.online = None
        return self.status()

    def _start(self, dev: LanDevice) -> None:
        if self.enabled and self._started and zmm_huesync is not None:
            super()._start(dev)

    def make_session(self, dev: LanDevice):
        box_id = dev.cfg["id"]
        return HueSyncSession(self, dev, self._box(dev.cfg["host"], dev.cfg["port"], box_id,
                                                   self.creds(box_id).get("token")))

    # Switched off, a paired box stays paired but is nowhere to be used.
    def automation_devices(self) -> Dict[str, LanDevice]:
        return super().automation_devices() if self.enabled else {}

    def device_entries(self) -> List[Dict[str, Any]]:
        return super().device_entries() if self.enabled else []

    # Pairing
    async def add(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """One try at pairing. ``{"waiting": True}`` until the box's button has been
        held; the page keeps asking. Pairing a known box again renews its key."""
        if zmm_huesync is None:
            raise ValueError(NOT_BUILT)
        if not self.enabled:
            raise ValueError("Switch Hue Sync on first")
        host = check_host(str(data.get("host") or ""))
        port = int(data.get("port") or self.default_port)
        if not 1 <= port <= 65535:
            raise ValueError("Port must be 1-65535")
        async with self._pair_lock:
            p = self._pairing
            if not p or p["at"] != (host, port) or time.monotonic() - p["since"] > PAIRING_TTL_S:
                box = self._box(host, port)
                info = json.loads(await asyncio.to_thread(box.probe))
                if (info.get("api_level") or 0) < MIN_API_LEVEL:
                    raise ValueError("The box's firmware is too old. Update it in the Hue Sync app first")
                p = self._pairing = {"at": (host, port), "since": time.monotonic(), "box": box, "info": info}
            try:
                got = await asyncio.to_thread(p["box"].register, "ZMM", "hub")
            except ValueError:
                self._pairing = None
                raise
            if got is None:
                return {"waiting": True, "name": p["info"].get("name")}
            self._pairing = None
        return await self._paired(host, port, p["info"], json.loads(got), str(data.get("name") or "").strip())

    async def _paired(self, host: str, port: int, info: Dict[str, Any], got: Dict[str, str],
                      name: str) -> Dict[str, Any]:
        dev_id = slug(info["id"])
        known = self.devices.get(dev_id)
        name = (name or (known.friendly_name if known else "") or info.get("name") or "Sync Box")[:60]
        cfg = {"id": dev_id, "name": name, "host": host, "port": port,
               "model": str(info.get("model") or "")[:60], "registration": got["registration_id"]}
        self._set_creds(dev_id, {"token": got["token"]})
        if known:
            await self._stop(known)
        dev = self.devices[dev_id] = LanDevice(self, cfg)
        self._save()
        self._start(dev)
        return self.public(dev)

    async def update(self, dev_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        # The key only ever comes from the box.
        return await super().update(dev_id, {k: v for k, v in data.items() if k in ("name", "host", "port")})

    async def delete(self, dev_id: str) -> bool:
        dev = self.devices.get(dev_id)
        if dev is not None and zmm_huesync is not None and dev.cfg.get("registration"):
            box = self._box(dev.cfg["host"], dev.cfg["port"], dev_id, self.creds(dev_id).get("token"))
            try:
                await asyncio.to_thread(box.unregister, dev.cfg["registration"])
            except ValueError as e:
                # Off or gone: it can still be removed here.
                logger.info("[huesync] %s kept ZMM's registration: %s", dev_id, e)
        return await super().delete(dev_id)

    def mdns_entry(self, name: str, host: str, port: int, props: Dict[str, str]):
        return {"name": props.get("name") or name, "host": host, "port": port}


_hub: Optional[HueSyncHub] = None


def get_huesync_hub() -> Optional[HueSyncHub]:
    return _hub


def set_huesync_hub(h: Optional[HueSyncHub]) -> None:
    global _hub
    _hub = h

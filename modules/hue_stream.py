"""
How fast this hub's radio can stream colours to a Hue gradient strip (docs/hue-sync.md).

The message format follows bifrost (GPL-3.0): one frame on cluster 0xFC01 carries every
zone, each under an address of its own that the strip is told about first.

Frames go straight to the radio library: the normal command path retries, and would
replay old colours. One frame is on the air at a time; a frame due while it is, is dropped.
"""

import asyncio
import colorsys
import itertools
import logging
import struct
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger("hue_stream")

CLUSTER, MANUFACTURER = 0xFC01, 0x100B
LIGHT_CLUSTER = 0xFC03                 # all of a Hue light at once, gradients included
CMD_FRAME, CMD_STOP, CMD_ZONES = 1, 3, 7
SMOOTHING = 0x0400
MAX_X, MAX_Y = 0.7347, 0.8264          # the 12-bit colour scale's ends

ZONES = {"LCX001": 7, "LCX002": 7, "LCX003": 7}     # Play gradient strips; the zones are fixed

RATES = (5, 10, 15, 25)                # frames a second
STEP_S = 60.0
QUIET_S = 30.0                         # ordinary traffic measured before any frame
PING_EVERY_S = 2.0
PING_SEEN_S = 3600.0
SEND_TIMEOUT_S = 2.0
MAX_FAILS_IN_A_ROW = 5
BEHIND_WINDOW_S = 5.0
BEHIND_SHARE = 0.5                     # of a window's frames dropped: the radio can't keep up


def pack_xy(x: float, y: float) -> bytes:
    a, b = (min(0xFFF, max(0, int(v * 0xFFF / top))) for v, top in ((x, MAX_X), (y, MAX_Y)))
    return bytes((a & 0xFF, (a >> 8) | ((b & 0x0F) << 4), b >> 4))


def frame(counter: int, zones: List[tuple], smoothing: int = SMOOTHING) -> bytes:
    """zones: (address, brightness 0-1, x, y). smoothing: the fade, 65536 for 2.56 s."""
    out = struct.pack("<IH", counter & 0xFFFFFFFF, smoothing)
    for address, level, x, y in zones:
        bright = min(0x7FF, max(1, int(level * 0x7FF)))
        out += struct.pack("<HH", address, bright << 5) + pack_xy(x, y)
    return out


def zone_map(addresses: List[int]) -> bytes:
    return struct.pack(">H", len(addresses)) + b"".join(struct.pack("<H", a) for a in addresses)


def stop(counter: int) -> bytes:
    return struct.pack("<BBI", 0, 1, counter & 0xFFFFFFFF)


def gradient(colours: List[tuple], level: float) -> bytes:
    """A layout the strip keeps by itself: on, brightness, a short fade, up to nine (x, y) along it."""
    packed = b"".join(pack_xy(x, y) for x, y in colours)
    return (struct.pack("<HBBH", 0x0153, 1, min(254, max(1, round(level * 254))), 4)
            + bytes((4 + len(packed), len(colours) << 4, 0, 0, 0)) + packed
            + bytes((len(colours) << 3, 0)))        # how many of the colours fit the strip, in eighths; from its start


def zcl(tsn: int, command: int, payload: bytes) -> bytes:
    """Cluster command, manufacturer specific, no default response."""
    return struct.pack("<BHBB", 0x15, MANUFACTURER, tsn, command) + payload


def rgb_xy(r: float, g: float, b: float) -> tuple:
    r, g, b = ((c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4) for c in (r, g, b))
    x = 0.4124 * r + 0.3576 * g + 0.1805 * b
    y = 0.2126 * r + 0.7152 * g + 0.0722 * b
    z = 0.0193 * r + 0.1192 * g + 0.9505 * b
    t = x + y + z
    return (x / t, y / t) if t else (0.3127, 0.329)


def xy_rgb(x: float, y: float) -> tuple:
    """The colour as a screen shows it, at full brightness."""
    a, b = x / max(y, 1e-6), (1 - x - y) / max(y, 1e-6)
    rgb = (max(0.0, 3.2406 * a - 1.5372 - 0.4986 * b), max(0.0, -0.9689 * a + 1.8758 + 0.0415 * b),
           max(0.0, 0.0557 * a - 0.2040 + 1.0570 * b))
    top = max(rgb) or 1.0
    return tuple(12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055 for c in (v / top for v in rgb))


def moving_colours(t: float, addresses: List[int]) -> List[tuple]:
    """A rainbow going round the TV once in four seconds: a stutter is easy to see."""
    n = len(addresses)
    return [(a, 1.0, *rgb_xy(*colorsys.hsv_to_rgb((t / 4 + i / n) % 1, 1, 1))) for i, a in enumerate(addresses)]


def spread(ms: List[float]) -> Dict[str, Optional[float]]:
    s = sorted(ms)
    pick = lambda q: round(s[min(len(s) - 1, int(q * len(s)))], 1) if s else None
    return {"typical_ms": pick(0.5), "slow_ms": pick(0.95), "worst_ms": round(s[-1], 1) if s else None, "count": len(s)}


class StripTest:
    """One run at a time. `radio` sends; `ping` times one ordinary round trip in seconds, or raises."""

    def __init__(self, radio, ping, clock=time.monotonic, scale: float = 1.0):
        self.radio, self.ping, self.clock, self.scale = radio, ping, clock, scale
        self.state = "idle"            # idle, quiet, streaming, done, stopped, failed
        self.reason: Optional[str] = None
        self.rate: Optional[int] = None
        self.results: List[Dict[str, Any]] = []
        self.quiet: Optional[Dict[str, Any]] = None
        self._task: Optional[asyncio.Task] = None
        self._counter = 0

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> Dict[str, Any]:
        return {"state": self.state, "reason": self.reason, "rate": self.rate, "rates": list(RATES),
                "step_s": STEP_S, "quiet": self.quiet, "results": list(self.results), "running": self.running}

    def start(self) -> None:
        if self.running:
            raise ValueError("The test is already running")
        self.state, self.reason, self.rate, self.results, self.quiet = "quiet", None, None, [], None
        self._task = asyncio.create_task(self._run())

    async def cancel(self) -> None:
        if self.running:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _pings(self, out: List[float], lost: List[int]) -> None:
        while True:
            try:
                out.append(await self.ping() * 1000)
            except Exception:
                lost[0] += 1
            await asyncio.sleep(PING_EVERY_S * self.scale)

    async def _run(self) -> None:
        before = None
        try:
            before = await self.radio.capture()
            self.quiet = await self._measure(QUIET_S, None)
            addresses = await self.radio.zones()
            self.state = "streaming"
            for rate in RATES:
                self.rate = rate
                result = await self._measure(STEP_S, rate, addresses)
                self.results.append({"rate": rate, **result})
                if result["stopped"]:
                    self.state, self.reason = "stopped", result["stopped"]
                    return
            self.state = "done"
        except asyncio.CancelledError:
            self.state, self.reason = "stopped", "Stopped by you"
            raise
        except Exception as e:
            logger.warning("strip test: %s", e)
            self.state, self.reason = "failed", str(e) or type(e).__name__
        finally:
            self.rate = None
            if before is not None:
                # Shielded: a second Stop must not leave the strip in streaming mode.
                await asyncio.shield(self.radio.restore(before, stop(self._counter)))

    async def _measure(self, seconds: float, rate: Optional[int], addresses: List[int] = ()) -> Dict[str, Any]:
        pings: List[float] = []
        lost = [0]
        pinger = asyncio.create_task(self._pings(pings, lost))
        try:
            if rate is None:
                await asyncio.sleep(seconds * self.scale)
                return {"commands": spread(pings), "commands_lost": lost[0]}
            out = await self._stream(seconds, rate, addresses)
            return {**out, "commands": spread(pings), "commands_lost": lost[0]}
        finally:
            pinger.cancel()

    async def _stream(self, seconds: float, rate: int, addresses: List[int]) -> Dict[str, Any]:
        sent, failed, dropped, times, row = 0, 0, 0, [], 0
        period, start = self.scale / rate, self.clock()
        window, due, late = start, 0, 0
        flight: Optional[asyncio.Task] = None
        stopped = None
        tick = 0

        async def send(data: bytes) -> float:
            t0 = self.clock()
            async with asyncio.timeout(SEND_TIMEOUT_S):
                await self.radio.send(CMD_FRAME, data)
            return (self.clock() - t0) * 1000

        def land() -> None:
            nonlocal sent, failed, row
            try:
                times.append(flight.result())
                sent, row = sent + 1, 0
            except Exception:
                failed, row = failed + 1, row + 1

        try:
            while (now := self.clock()) - start < seconds * self.scale and not stopped:
                if flight and flight.done():
                    land()
                    flight = None
                due += 1
                if flight:
                    dropped, late = dropped + 1, late + 1
                else:
                    self._counter += 1
                    flight = asyncio.create_task(send(frame(self._counter, moving_colours((now - start) / self.scale, addresses))))
                if row >= MAX_FAILS_IN_A_ROW:
                    stopped = f"{row} messages in a row failed"
                if now - window >= BEHIND_WINDOW_S * self.scale:
                    if late / due > BEHIND_SHARE:
                        stopped = f"The radio couldn't keep up with {rate} a second"
                    window, due, late = now, 0, 0
                tick += 1
                await asyncio.sleep(max(0, start + tick * period - self.clock()))
            if flight:
                await asyncio.wait([flight])
                land()
                flight = None
        finally:
            if flight:
                flight.cancel()
        took = (self.clock() - start) / self.scale
        return {"sent": sent, "failed": failed, "dropped": dropped, "reached": round(sent / took, 1) if took else 0,
                "send": spread(times), "seconds": round(took, 1), "stopped": stopped}


class StripRadio:
    """The strip, through the radio library."""

    def __init__(self, service, ieee: str):
        wrapper = service.devices.get(ieee)
        self.app, self.dev = service.app, getattr(wrapper, "zigpy_dev", None)
        if self.dev is None or strip_model(self.dev) is None:
            raise ValueError("That isn't a Hue gradient strip joined to ZMM")
        self.ep = next((e for n, e in self.dev.endpoints.items() if n and CLUSTER in e.in_clusters), None)
        if self.ep is None:
            raise ValueError("The strip doesn't offer Hue's fast colour messages")
        self.count = ZONES[strip_model(self.dev)]

    async def send(self, command: int, payload: bytes, ack: bool = False, cluster: int = CLUSTER) -> None:
        from zigpy.types import PacketPriority
        tsn = self.dev.get_sequence()
        await self.app.request(self.dev, self.ep.profile_id, cluster, self.ep.endpoint_id, self.ep.endpoint_id, tsn,
                               zcl(tsn, command, payload), ask_for_ack=ack, priority=PacketPriority.LOW)

    async def capture(self) -> Dict[str, Any]:
        on, _ = await self.ep.on_off.read_attributes(["on_off"])
        level, _ = await self.ep.level.read_attributes(["current_level"])
        colour, _ = await self.ep.light_color.read_attributes(["color_mode", "current_x", "current_y", "color_temperature"])
        if "on_off" not in on:
            raise RuntimeError("The strip didn't say how it is set now, so it couldn't be put back")
        return {**on, **level, **colour}

    async def gradient(self, colours: List[tuple], level: float) -> None:
        await self.send(0, gradient(colours, level), ack=True, cluster=LIGHT_CLUSTER)

    async def is_on(self) -> bool:
        """Raises when the strip doesn't answer."""
        ok, _ = await self.ep.on_off.read_attributes(["on_off"])
        if "on_off" not in ok:
            raise RuntimeError("no answer")
        return bool(ok["on_off"])

    async def check(self) -> None:
        """Raises when the strip doesn't answer."""
        if not (await self.ep.on_off.read_attributes(["on_off"]))[0]:
            raise RuntimeError("no answer")

    async def zones(self) -> List[int]:
        """Addresses no device has, given to the zones in order; then a clean start."""
        taken = {int(d.nwk) for d in self.app.devices.values()}
        addresses = list(itertools.islice((a for a in range(0xE001, 0xF000) if a not in taken), self.count))
        await self.ep.on_off.on()
        await self.send(CMD_ZONES, zone_map(addresses), ack=True)
        await self.send(CMD_STOP, stop(0), ack=True)
        return addresses

    async def restore(self, before: Dict[str, Any], end: bytes) -> None:
        steps = [lambda: self.send(CMD_STOP, end, ack=True)]
        if before.get("color_mode") == 2 and before.get("color_temperature"):
            steps.append(lambda: self.ep.light_color.move_to_color_temp(before["color_temperature"], 0))
        elif "current_x" in before and "current_y" in before:
            steps.append(lambda: self.ep.light_color.move_to_color(before["current_x"], before["current_y"], 0))
        if "current_level" in before:
            steps.append(lambda: self.ep.level.move_to_level(before["current_level"], 0))
        if not before["on_off"]:
            steps.append(lambda: self.ep.on_off.off())
        for step in steps:
            try:
                await step()
            except Exception as e:      # the later steps still matter
                logger.warning("strip test: putting the strip back: %s", e)


def strip_model(dev) -> Optional[str]:
    model = str(getattr(dev, "model", "") or "")
    return model if model in ZONES else None


def strips(service) -> List[Dict[str, str]]:
    out = []
    for ieee, wrapper in (getattr(service, "devices", None) or {}).items():
        dev = getattr(wrapper, "zigpy_dev", None)
        if dev is not None and strip_model(dev):
            out.append({"ieee": ieee, "name": service.friendly_names.get(ieee) or strip_model(dev)})
    return out


def ordinary_ping(service, skip: str):
    """Times one small read from each mains-powered device heard lately, in turn."""
    recent = time.time() - PING_SEEN_S
    devs = [w.zigpy_dev for i, w in service.devices.items() if i != skip and getattr(w, "zigpy_dev", None) is not None
            and w.get_role() == "Router" and (w.zigpy_dev.last_seen or 0) > recent]
    basics = [c for c in (next((e.in_clusters[0] for n, e in d.endpoints.items() if n and 0 in e.in_clusters), None) for d in devs) if c]
    if not basics:
        raise ValueError("No other mains-powered Zigbee device answers, so there is nothing to compare with")
    turn = itertools.cycle(basics)

    async def ping() -> float:
        t0 = time.monotonic()
        ok, _ = await next(turn).read_attributes(["zcl_version"], allow_cache=False)
        if not ok:
            raise RuntimeError("no answer")
        return time.monotonic() - t0
    return ping


_test: Optional[StripTest] = None


def start_test(service, ieee: str) -> StripTest:
    global _test
    if _test and _test.running:
        raise ValueError("The test is already running")
    if service is None or getattr(service, "app", None) is None:
        raise ValueError("The Zigbee network isn't running")
    test = StripTest(StripRadio(service, ieee), ordinary_ping(service, ieee))
    test.start()
    _test = test
    return test


def test_status() -> Dict[str, Any]:
    return _test.status() if _test else {"state": "idle", "rates": list(RATES), "step_s": STEP_S, "results": [], "running": False}


async def stop_test() -> None:
    if _test:
        await _test.cancel()

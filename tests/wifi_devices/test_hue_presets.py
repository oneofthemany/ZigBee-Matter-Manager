"""
Colour presets on a stand-in strip (modules/hue_presets.py): moving, still, giving way to
ordinary commands and to TV sync, and coming back after a restart.
"""

from __future__ import annotations

import asyncio
import struct
import tempfile
from types import SimpleNamespace

from harness import Checker

from modules import hue_bridge as B
from modules import hue_presets as P
from modules import hue_stream as S

STRIP = "00:17:88:01:00:00:00:01"
SCALE = 0.05
BEFORE = {"on_off": 1, "current_level": 127, "color_mode": 2, "color_temperature": 300}


async def until(test, seconds=5.0):
    for _ in range(int(seconds / 0.02)):
        if test():
            return True
        await asyncio.sleep(0.02)
    return bool(test())


class Strip:
    count = 7

    def __init__(self):
        self.log, self.frames, self.stills, self.dead, self.on, self.restored = [], [], [], False, True, []

    def _alive(self):
        if self.dead:
            raise RuntimeError("no answer")

    async def capture(self):
        self._alive()
        self.log.append("capture")
        return {**BEFORE, "on_off": int(self.on)}

    async def zones(self):
        self._alive()
        self.log.append("zones")
        return list(range(0xE001, 0xE008))

    async def is_on(self):
        self._alive()
        return self.on

    async def check(self):
        self._alive()

    async def gradient(self, colours, brightness):
        self._alive()
        self.log.append("still")
        self.stills.append((colours, brightness))

    async def send(self, command, data, ack=False):
        await asyncio.sleep(0)
        self._alive()
        if command == S.CMD_FRAME:
            self.frames.append(data)
        else:
            self.log.append({S.CMD_STOP: "stop", S.CMD_ZONES: "map"}[command])

    async def restore(self, before, end):
        self.log.append("restore")
        self.restored.append(before)


async def _ping():
    return 0.05


def _levels(frame):
    return [struct.unpack_from("<H", frame, 6 + 7 * i + 2)[0] >> 5 for i in range(7)]


def _hub(tmp, strip):
    sent = []

    async def send_command(command, value=None, **_):
        sent.append(command)
        strip.on = command == "on" or strip.on and command != "off"
        return True
    dev = SimpleNamespace(state={"on": True}, send_command=send_command, sent=sent)
    hub = P.HuePresets(lambda: SimpleNamespace(devices={STRIP: dev}), tmp, SCALE, radio=lambda i: strip, ping=lambda i: _ping)
    P.set_hue_presets(hub)
    return hub, dev


def _shapes(c: Checker) -> None:
    c.section("presets")
    c.check("the nine asked for", [p["name"] for p in P.PRESETS.values()]
            == ["Rainbow", "Halloween", "New Year", "Sparkle", "Christmas", "Fire", "Ocean", "Sunset", "Party"])
    every = [(z, k) for k in P.PRESETS for v in P.LAP_S for t in range(0, 600, 7) for z in P.colours(k, t / 10, 7, v, 1.0)]
    c.check("always a real colour and level", all(0 < l <= 1 and 0 < x < 0.74 and 0 < y < 0.83 for (l, x, y), _ in every))
    a, b = P.colours("rainbow", 0, 7, "fast", 1), P.colours("rainbow", 1, 7, "fast", 1)
    c.check("the colours move on by one zone in a seventh of a lap", all(abs(p - q) < 1e-6 for x, y in zip(a, b[1:] + b[:1]) for p, q in zip(x, y)))
    dim = P.colours("rainbow", 0, 7, "slow", 0.4)
    c.check("brightness applies to all", all(abs(z[0] - 0.4) < 1e-9 for z in dim))
    # Flashes over 3 a second can trigger seizures.
    c.check("no preset flashes or flickers faster than three times a second",
            all(p.get("burst", 9) > 1 / 3 and (not p.get("twinkle") or p["beat"] * 2 > 1 / 3) for p in P.PRESETS.values()))
    g = S.gradient([(0.3, 0.3)] * 5, 0xC0 / 254)
    c.check("a still layout, as bifrost documents it", g[:11].hex() == "530101c004001350000000" and g[-2:].hex() == "2800" and len(g) == 28, g.hex())


async def _playing(c: Checker) -> None:
    c.section("playing")
    with tempfile.TemporaryDirectory() as tmp:
        strip = Strip()
        hub, dev = _hub(tmp, strip)
        await hub.start(STRIP, "halloween", True, "fast")
        c.check("moving frames arrive", await until(lambda: len(strip.frames) > 10))
        c.check("every frame differs", len({f[6:] for f in strip.frames}) == len(strip.frames))
        c.check("each fades for as long as the next takes", {struct.unpack_from("<H", f, 4)[0] for f in strip.frames} == {P.FADE})
        c.check("starts at the brightness the strip had", max(_levels(strip.frames[0])) <= 0x7FF * 0.51)
        c.check("others timed before and while playing", await until(lambda: hub.status(STRIP)["others"]["playing"]["count"] > 1)
                and hub.status(STRIP)["others"]["before"]["count"] == 5)

        c.check("brightness goes to the preset, not past it", await P.before_command(STRIP, "brightness", 100))
        n = len(strip.frames)
        await until(lambda: len(strip.frames) > n + 3)
        c.check("and shows", max(_levels(strip.frames[-1])) > 0x7FF * 0.51, _levels(strip.frames[-1]))

        await hub.start(STRIP, "rainbow", False, "slow")
        c.check("motion off: out of streaming, one still layout", await until(lambda: strip.stills) and strip.log.count("stop") == 1, strip.log)
        n = len(strip.frames)
        await asyncio.sleep(0.3)
        c.check("and no more frames", len(strip.frames) == n and len(strip.stills[-1][0]) == 7)

        strip.on = False
        c.check("a strip switched off elsewhere ends it", await until(lambda: hub.status(STRIP)["playing"] is None))

        dev.sent.clear()
        await hub.start(STRIP, "fire", True, "slow")
        c.check("a strip that was off is switched on the ordinary way", dev.sent == ["on"])
        await until(lambda: len(strip.frames) > n + 2)
        await hub.stop(STRIP)
        c.check("Stop puts it back as it was, off included", strip.log[-1] == "restore" and strip.restored[-1]["on_off"] == 0)
        n = len(strip.frames)
        await asyncio.sleep(0.2)
        c.check("and nothing follows", len(strip.frames) == n)

        strip.on = True
        for command, value in (("off", None), ("toggle", None), ("color_temp", 2700), ("hs_color", [1, 1]), ("xy_color", [0.3, 0.3]), ("brightness", 0)):
            await hub.start(STRIP, "ocean", True, "slow")
            n = len(strip.frames)
            await until(lambda: len(strip.frames) > n)
            took, restores = await P.before_command(STRIP, command, value), strip.log.count("restore")
            n = len(strip.frames)
            await asyncio.sleep(0.1)
            c.check(f"{command} ends it, before it is sent", not took and hub.status(STRIP)["playing"] is None and strip.log[-1] == "stop"
                    and len(strip.frames) == n and strip.log.count("restore") == restores, strip.log[-3:])

        await hub.start(STRIP, "party", True, "slow")
        c.check("on leaves it playing", not await P.before_command(STRIP, "on") and hub.status(STRIP)["playing"] == "party")
        c.check("a group's brightness goes to the preset", await P.before_group(STRIP, {"brightness": 127}) and abs(hub.players[STRIP].cfg["brightness"] - 0.5) < 0.01)
        c.check("a group's off ends it", not await P.before_group(STRIP, {"state": "OFF"}) and hub.status(STRIP)["playing"] is None)
        for args in (("disco", "slow"), ("fire", "warp")):
            try:
                await hub.start(STRIP, args[0], True, args[1])
                c.check(f"{args} refused", False)
            except ValueError:
                c.check(f"{args} refused", True)


async def _interrupted(c: Checker) -> None:
    c.section("interruptions")
    with tempfile.TemporaryDirectory() as tmp:
        strip = Strip()
        hub, _ = _hub(tmp, strip)
        await hub.start(STRIP, "halloween", True, "medium")
        await until(lambda: len(strip.frames) > 2)
        strip.dead = True
        c.check("a silent strip is reported", await until(lambda: "isn't answering" in (hub.status(STRIP)["problem"] or "")))
        strip.dead, n = False, len(strip.frames)
        c.check("and picked up again", await until(lambda: len(strip.frames) > n + 2) and hub.status(STRIP)["problem"] is None)

        await hub.close()
        c.check("ZMM closing leaves the strip its layout", strip.log[-1] == "still" and "restore" not in strip.log, strip.log[-3:])
        hub, _ = _hub(tmp, strip)
        n = len(strip.frames)
        await hub.open()
        c.check("the preset comes back with ZMM", await until(lambda: len(strip.frames) > n + 2) and hub.status(STRIP)["playing"] == "halloween")
        await hub.close()
        strip.on = False
        hub, _ = _hub(tmp, strip)
        await hub.open()
        c.check("but not over a strip switched off meanwhile", await until(lambda: hub.status(STRIP)["playing"] is None) and not strip.on)
        strip.on = True

        class Tv:
            n = 0

            def latest(self, after):
                self.n += 1
                return self.n, [(i, 1.0, 0.3, 0.3) for i in range(7)]
        tv = B.Sender(Tv(), lambda: strip, lambda: _ping, scale=SCALE, turn=lambda: P.turn(STRIP, "TV"))
        fades = lambda: [struct.unpack_from("<H", f, 4)[0] for f in strip.frames]
        await hub.start(STRIP, "christmas", True, "slow")
        await until(lambda: hub.players[STRIP].sent > 2)
        captures = strip.log.count("capture")
        tv.streaming.set()
        c.check("the TV takes over", await until(lambda: fades()[-1] == B.FADE) and hub.status(STRIP)["waiting"])
        n = len(strip.frames)
        await asyncio.sleep(0.3)
        c.check("alone", set(fades()[n:]) == {B.FADE})
        tv.streaming.clear()
        c.check("the preset comes back after", await until(lambda: fades()[-1] == P.FADE) and not hub.status(STRIP)["waiting"])
        c.check("without the old colours in between", strip.log.count("restore") == 0 and strip.log.count("capture") == captures)

        tv.streaming.set()
        await until(lambda: fades()[-1] == B.FADE)
        await hub.stop(STRIP)
        n = len(strip.frames)
        await asyncio.sleep(0.2)
        c.check("stopped during the TV: the TV goes on", len(strip.frames) > n and "restore" not in strip.log)
        try:
            await hub.start(STRIP, "fire", True, "slow")
            c.check("none starts over the TV", False)
        except ValueError as e:
            c.check("none starts over the TV", "following the TV" in str(e))
        tv.streaming.clear()
        c.check("and the strip is as before the preset at the end", await until(lambda: strip.log[-1] == "restore") and strip.restored[-1] == BEFORE)
        n = len(strip.frames)
        await asyncio.sleep(0.2)
        c.check("with no preset", len(strip.frames) == n)
        await tv.close()
        P.set_hue_presets(None)
        async with P.turn(STRIP, "TV") as turn:
            c.check("TV sync works with no presets loaded", turn.before is None and not turn.returns())


async def _wired(c: Checker) -> None:
    """The real device command method asks the preset first."""
    c.section("ordinary commands")
    from device import commands
    mixin = next(v for v in vars(commands).values() if isinstance(v, type) and "send_command" in vars(v))
    sent = []

    class Handler:
        async def set_brightness_pct(self, pct):
            sent.append(pct)
            return True

        async def turn_off(self, transition_time=None):
            sent.append("off")
            return True
    dev = mixin.__new__(type("Dev", (mixin,), {"update_state": lambda self, d, **k: self.state.update(d)}))
    dev.ieee, dev.state, dev.handlers = STRIP, {}, {6: Handler(), 8: Handler()}
    dev.capabilities = SimpleNamespace(has_capability=lambda n: n == "light")
    with tempfile.TemporaryDirectory() as tmp:
        strip = Strip()
        hub, _ = _hub(tmp, strip)
        await hub.start(STRIP, "fire", True, "slow")
        ok = await dev.send_command("brightness", 30)
        c.check("brightness: taken by the preset, and shown", ok and not sent and dev.state == {"brightness": 30}
                and hub.players[STRIP].cfg["brightness"] == 0.3, (ok, sent, dev.state))
        await dev.send_command("off")
        c.check("off: the preset ends, and off is sent", sent == ["off"] and hub.status(STRIP)["playing"] is None, sent)
    P.set_hue_presets(None)


def run() -> Checker:
    c = Checker("hue_presets")
    _shapes(c)
    for part in (_playing, _interrupted, _wired):
        asyncio.run(part(c))
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

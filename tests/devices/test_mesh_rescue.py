"""
docs/mesh-health.md §4-6: a silent router names its children; switched and weak
parents are flagged; a rescue window opens within its limits and lets no
stranger stay.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from harness import Checker
from test_mesh_watch import CHATTY, ROUTER, SENSOR, SENSOR2, Clock, Dev as _Dev, H, _service, _watch

from modules import join_audit, mesh_watch as mw
from modules.device_ban import DeviceBanManager

COORD = "00:00:00:00:00:00:00:00"
S1, S2, S3 = SENSOR, SENSOR2, CHATTY
R1, R2 = ROUTER, "bb:00:00:00:00:00:00:02"
UP = 48 * H     # the hub has long been listening, unless a test says otherwise
STRANGER = "ee:00:00:00:00:00:00:99"
LATE = "ee:00:00:00:00:00:00:97"


class Dev(_Dev):
    available = True

    def is_available(self):
        return self.available


class App:
    """zigpy's surface the watch touches; each permit takes `slow` seconds."""

    def __init__(self, tables, clock, slow=0):
        self.topology = NS(neighbors=tables)
        self.clock, self.slow = clock, slow
        self.permits, self.after = [], None

    async def permit(self, seconds, node=None):
        self.clock.t += self.slow
        self.permits.append((seconds, str(node), self.clock.t))
        if self.after:
            self.after()


def _nb(ieee, rel, lqi):
    return NS(ieee=ieee, relationship=rel, lqi=lqi)


def _world(slow=0):
    """R1 holds S1 (LQI 40) and S2; R2 holds S3; the routers hear each other."""
    clock = Clock()
    svc = _service([Dev(COORD, role="Coordinator", battery=False, seen=clock.t),
                    Dev(R1, role="Router", battery=False, seen=clock.t),
                    Dev(R2, role="Router", battery=False, seen=clock.t),
                    Dev(S1, seen=clock.t), Dev(S2, seen=clock.t), Dev(S3, seen=clock.t)],
                   {S1: "Motion - Desk", S2: "Temp - Desk", S3: "Door", R1: "Light - Desk Left", R2: "Socket - Media"})
    svc.app = App({R1: [_nb(S1, 1, 40), _nb(S2, 1, 120), _nb(R2, 2, 200)],
                   R2: [_nb(R1, 2, 190), _nb(S3, 1, 150)]}, clock, slow)
    svc.pairing_expiration = 0
    files = {}
    svc._save_json = lambda path, data: files.__setitem__(path, dict(data))
    svc.ban_manager = DeviceBanManager(str(Path(tempfile.mkdtemp()) / "banned.json"))
    w, alerts, resolved = _watch(svc, clock)
    w.started -= UP
    svc.ban_manager.add_rule(w.refuses)
    spawned = []
    w._spawn = spawned.append

    def drain():
        while spawned:
            asyncio.run(spawned.pop(0))
    return NS(clock=clock, svc=svc, files=files, w=w, alerts=alerts, resolved=resolved, drain=drain)


def _said(x, text):
    return any(text in d["message"] for k, d in x.svc.out if k == "log")


def _lose(x, ieee):
    x.w.lost[ieee] = {"since": x.clock.t, "last_seen": x.clock.t - 7 * H}


def _rescue(x, ieee):
    """One whole rescue: started, opened, run out."""
    started = x.w._maybe_rescue(ieee, x.clock.t)
    x.drain()
    if started:
        x.w._finish_window(x.w.window["until"])
    return started


def _routers(c: Checker):
    c.section("h2: a silent router names its last-known children as at risk")
    x = _world()
    x.w.tick()
    c.check("children are read from its neighbour table", x.w.children_of(R1) == [S1, S2], x.w.children_of(R1))
    x.svc.app.topology.neighbors = {R2: [_nb(R1, 2, 190), _nb(S3, 1, 150)]}
    x.svc.devices[R1].available = False
    x.w.tick()
    x.w.tick()
    mine = [a for a in x.alerts if a.key == mw.router_key(R1)]
    c.check("one alert names both, though its table is gone",
            len(mine) == 1 and "Motion - Desk" in mine[0].msg and "Temp - Desk" in mine[0].msg
            and mine[0].data["children"] == [S1, S2], x.alerts)
    c.check("and the logbook says so", _said(x, "router silent; at risk: Motion - Desk, Temp - Desk"), x.svc.out)
    x.svc.devices[R1].available = True
    x.w.heard(R1)
    c.check("its next frame clears it", x.resolved == [mw.router_key(R1)] and not x.w.silent, x.resolved)
    never = Dev("bb:00:00:00:00:00:00:09", role="Router", battery=False)
    never.available = False
    x.svc.devices[never.ieee] = never
    x.w.tick()
    c.check("a router never heard is unknown, not silent", never.ieee not in x.w.silent)

    c.section("h2: the newest word on a parent wins")
    x = _world()
    x.w.tick()
    app = NS(get_device=lambda nwk=None: NS(ieee=R2))
    was, mw._watch = mw._watch, x.w
    try:
        join_audit.record(x.svc, app, 0x1234, S1, "STANDARD_SECURITY_SECURED_REJOIN", "NO_ACTION", 0xA1FA)
        c.check("an accepted rejoin names the new parent", x.w.parents[S1] == R2, x.w.parents)
        x.w.tick()
        c.check("the old parent's unchanged table does not take it back", x.w.parents[S1] == R2, x.w.parents)
        join_audit.record(x.svc, app, 0x1234, S2, "STANDARD_SECURITY_UNSECURED_REJOIN", "DENY_JOIN", 0xA1FA)
        c.check("a refused one changes nothing", x.w.parents[S2] == R1, x.w.parents)
    finally:
        mw._watch = was
    x.svc.app.topology.neighbors[R1] = [_nb(S2, 1, 120)]
    x.w.tick()
    x.svc.app.topology.neighbors[R1] = [_nb(S1, 1, 90), _nb(S2, 1, 120)]
    x.w.tick()
    c.check("a row new in a later scan does", x.w.parents[S1] == R1, x.w.parents)


def _weak(c: Checker):
    c.section("h6: switched and weak parents are flagged with advice")
    x = _world()
    w, svc = x.w, x.svc
    w.tick()
    p = w.parent_view(S1)
    c.check("LQI 40 is weak, with advice", p["reasons"] == ["weak_link"] and "LQI 40" in p["advice"][0], p)
    c.check("LQI 120 is not", not w.parent_view(S2)["weak"], w.parent_view(S2))
    w.links[tuple(sorted((S2, R1)))] = 60
    c.check("nor is 60 itself", not w.parent_view(S2)["weak"], w.parent_view(S2))
    c.check("only a router can be marked switched", not w.set_switched(S1, True)["success"])
    w.set_switched(R2, True)
    p = w.parent_view(S3)
    c.check("a switched router's child is flagged", p["reasons"] == ["switched"] and "switched supply" in p["advice"][0], p)
    h = w.health()
    c.check("the mesh view lists both", sorted(i["ieee"] for i in h["weak"]) == [S1, S3], h["weak"])
    r2 = next(r for r in h["routers"] if r["ieee"] == R2)
    c.check("and the router with its children", r2["switched"] and [k["ieee"] for k in r2["children"]] == [S3], r2)
    c.check("the device modal gets the same", w.device_view(S3)["parent"]["switched"], w.device_view(S3))
    w.set_switched(R2, False)
    c.check("unmarking clears it", "switched" not in svc.device_settings[R2] and not w.parent_view(S3)["weak"])


def _rescues(c: Checker):
    c.section("h7: a lost device gets a rescue window")
    x = _world()
    w, svc, clock = x.w, x.svc, x.clock
    w.tick()
    svc.devices[R1].available = False
    clock.t += 6.1 * H
    for d in (COORD, R2, S2, S3):
        svc.devices[d].hear(clock.t)
    w.tick()
    c.check("via its silent parent's neighbour that answers", w.window and w.window["targets"] == [R2], w.window)
    x.drain()
    c.check("for 120 s", [p[:2] for p in svc.app.permits] == [(120, R2)], svc.app.permits)
    c.check("the start is in the logbook", _said(x, "rescue: joining open 120 s"), svc.out)
    c.check("a stranger is refused", svc.ban_manager.is_banned(STRANGER))
    c.check("without going on the ban list", STRANGER not in svc.ban_manager.get_banned_list())
    c.check("a known device is not", not svc.ban_manager.is_banned(S1))
    svc.devices[S1].hear(clock.t)
    w.heard(S1)
    clock.t += 126
    w.tick()
    c.check("it closes", w.window is None)
    c.check("the stranger stays refused, in case it never left", svc.ban_manager.is_banned(STRANGER))
    c.check("one that was never seen is not", not svc.ban_manager.is_banned(LATE))
    svc.pairing_expiration = clock.t + 60
    c.check("until the user opens joining", not svc.ban_manager.is_banned(STRANGER))
    w.joined(STRANGER)
    svc.pairing_expiration = 0
    c.check("and once let in that way it stays welcome", not svc.ban_manager.is_banned(STRANGER))
    r = w.rescues[-1]
    c.check("the result is kept: back, one removed", r["back"] and r["removed"] == [STRANGER], r)
    c.check("and logged", _said(x, "rescue ended: back on the mesh; 1 unknown"), svc.out)

    c.section("h7: no stranger slips in while a router still allows joining")
    x = _world(slow=20)
    x.w.tick()
    _lose(x, S1)
    x.w._maybe_rescue(S1, x.clock.t)
    c.check("refused while the requests are still going out", x.svc.ban_manager.is_banned(STRANGER))
    x.drain()
    last = x.svc.app.permits[-1]
    c.check("both routers were asked", [p[1] for p in x.svc.app.permits] == [R1, R2], x.svc.app.permits)
    x.clock.t = last[2] + last[0]
    x.w.tick()
    c.check("refused in the last router's last second", x.svc.ban_manager.is_banned("ee:00:00:00:00:00:00:98"))
    x.clock.t += mw.RESCUE_GRACE_SEC + 1
    x.w.tick()
    c.check("then the window ends", x.w.window is None and not x.svc.ban_manager.is_banned(LATE))

    c.section("h7: where it opens")
    x = _world()
    x.w.parents[S2] = "11:22:33:44:55:66:77:88"
    c.check("no known router answers: the coordinator", x.w.rescue_targets(S2) == [COORD], x.w.rescue_targets(S2))
    x.w.parents[S2] = COORD
    x.w.neighbours[COORD] = {R1, S1}
    c.check("a coordinator that was the parent, and its routers",
            x.w.rescue_targets(S2) == [COORD, R1], x.w.rescue_targets(S2))

    c.section("h7: limits")
    x = _world()
    _lose(x, S2)
    c.check("the first runs", _rescue(x, S2))
    x.clock.t += 29 * 60
    c.check("not again within 30 min", not _rescue(x, S2))
    n = 1
    for _ in range(10):
        x.clock.t += 31 * 60
        n += _rescue(x, S2)
    c.check("at most 6 a day", n == 6, n)
    x.clock.t += 24 * H
    c.check("the day rolls over", _rescue(x, S2))
    x.clock.t += 31 * 60
    del x.svc.devices[S2]
    x.w._forget_removed()
    c.check("a removed device is not rescued again, and its alert goes",
            S2 not in x.w.lost and mw.lost_key(S2) in x.resolved, x.resolved)

    c.section("h7: the user's own pairing wins")
    x = _world()
    x.w.tick()
    _lose(x, S1)
    x.svc.pairing_expiration = x.clock.t + 200
    c.check("no rescue while they have joining open", not _rescue(x, S1))
    x.svc.pairing_expiration = 0

    def pair():     # they press Pair while the first request is out
        x.w.user_permit()
        x.svc.pairing_expiration = x.clock.t + 60
    x.svc.app.after = pair
    x.w._maybe_rescue(S1, x.clock.t)
    x.drain()
    c.check("theirs ends the window", x.w.window is None and x.w.rescues[-1]["ended_by"], x.w.rescues)
    c.check("and no further router is opened", len(x.svc.app.permits) == 1, x.svc.app.permits)
    c.check("what they pair is not refused", not x.svc.ban_manager.is_banned(STRANGER))


def _strangers(c: Checker):
    from core.banning import BanningMixin
    from core.lifecycle import DeviceLifecycleMixin
    from core.service import ZigbeeService

    def opened(slow=0):
        x = _world(slow)
        x.w.tick()
        _lose(x, S1)
        x.w._maybe_rescue(S1, x.clock.t)
        x.drain()
        return x

    def audit(x, ieee, decision="USE_PRECONFIGURED_KEY"):
        app = NS(get_device=lambda nwk=None: NS(ieee=R2))
        was, mw._watch = mw._watch, x.w
        try:
            join_audit.record(x.svc, app, 0x1234, ieee, "STANDARD_SECURITY_UNSECURED_JOIN", decision, 0xA1FA)
        finally:
            mw._watch = was

    c.section("h7: let in by the radio during a rescue, announced after it")
    x = opened()
    audit(x, STRANGER)
    audit(x, LATE, "DENY_JOIN")
    x.clock.t += 600
    x.w.tick()
    banned = x.svc.ban_manager.is_banned
    c.check("is refused", banned(STRANGER) and x.w.rescues[-1]["removed"] == [STRANGER], x.w.rescues)
    c.check("one the radio itself denied is not held against it", not banned(LATE))
    audit(x, S1)
    c.check("a known device is never one", not banned(S1) and S1 not in x.w.strangers)

    c.section("h7: the user's joining does not drop the guard")
    for how in ("closes", "opens"):
        x = opened()
        banned = x.svc.ban_manager.is_banned
        x.w.user_permit()
        if how == "opens":
            x.svc.pairing_expiration = x.clock.t + 30
            audit(x, LATE)
            c.check("what they pair is let in", not banned(LATE))
            x.clock.t += 31
            c.check("and may still announce itself after", not banned(LATE))
        c.check(f"user {how} joining: a router the rescue opened admits no stranger", banned(STRANGER))
    x.clock.t += 200
    c.check("until its time is up", not banned("ee:00:00:00:00:00:00:96"))

    c.section("h7: across a restart")
    x = opened()
    banned = x.svc.ban_manager.is_banned
    banned(STRANGER)
    saved = x.files[mw.REFUSED_FILE]
    c.check("the refusal and the open window are saved", saved["refused"] == [STRANGER] and saved["until"] > x.clock.t, saved)
    y = _world()
    y.clock.t = x.clock.t
    y.svc.devices[STRANGER] = Dev(STRANGER, seen=y.clock.t)
    y.svc.devices[STRANGER].zigpy_dev = NS(ieee=STRANGER)
    kicked = []

    async def kick(dev):
        kicked.append(dev.ieee)
    y.svc._kick_banned_device = kick
    y.w.restore(saved)
    y.drain()
    c.check("one loaded before the rule was there is removed, and only it", kicked == [STRANGER], kicked)
    c.check("it is still refused", y.svc.ban_manager.is_banned(STRANGER))
    c.check("so is a new one while the old window lasts", y.svc.ban_manager.is_banned(LATE))
    c.check("known devices are not", not any(y.svc.ban_manager.is_banned(i) for i in (S1, S2, S3, R1, R2)))

    c.section("h7: in the service")
    x = opened()

    class Svc(DeviceLifecycleMixin, BanningMixin):
        devices, app = {}, NS(devices={})
        ban_manager = x.svc.ban_manager
        _emit_sync = staticmethod(lambda *a: None)
    svc, asked = Svc(), []

    async def leave(**kw):
        asked.append(kw)
        return [0x84]
    dev = NS(ieee=STRANGER, zdo=NS(leave=leave), manufacturer=None, model=None)

    async def both():
        svc.device_joined(dev)
        svc.device_initialized(dev)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    was, mw._watch = mw._watch, x.w
    try:
        asyncio.run(both())
        c.check("neither joining nor finishing its interview adds it", svc.devices == {} and len(asked) == 2, (svc.devices, asked))
        x.clock.t += 600
        x.w.tick()
        asyncio.run(both())
        c.check("nor later, when it would not leave", svc.devices == {} and len(asked) == 4, (svc.devices, asked))
        z = opened()
        mw._watch = z.w
        out = asyncio.run(ZigbeeService.permit_join(z.svc, 60, "no:such"))
        c.check("joining through an unknown router fails and leaves the rescue alone",
                not out["success"] and z.w.window is not None and not z.svc.pairing_expiration, out)

        async def broken(seconds, node=None):
            raise RuntimeError("radio")
        z.svc.app.permit = broken
        asyncio.run(ZigbeeService.permit_join(z.svc, 60))
        c.check("joining that could not be opened lets no stranger in", z.svc.ban_manager.is_banned(STRANGER))
    finally:
        mw._watch = was


def _startup(c: Checker):
    c.section("silence counts only while the hub is listening")
    x = _world()
    w, svc, clock = x.w, x.svc, x.clock
    for d in svc.devices.values():
        d.hear(clock.t - 30 * H)
    svc.devices[R1].available = svc.devices[R2].available = False
    w.started = clock.t
    clock.t += 60
    w.tick()
    c.check("after a 30 h outage nothing is lost, silent or rescued",
            not w.lost and not w.silent and w.window is None and not x.alerts, x.alerts)
    svc.devices[S1].hear(clock.t)
    w.heard(S1)
    clock.t += 6 * H
    w.tick()
    c.check("one still silent through a whole limit of listening is lost", S2 in w.lost, w.lost)
    c.check("with its real silence in the alert", any("36 h" in a.msg for a in x.alerts), x.alerts)
    c.check("one heard since is not", S1 not in w.lost, w.lost)
    c.check("a router waits its own 25 h", not w.silent, w.silent)
    clock.t += 19 * H
    w.tick()
    c.check("then is silent", R1 in w.silent, w.silent)

    c.section("a restart takes up the alerts it left open")
    x = _world()
    w, svc, clock = x.w, x.svc, x.clock
    w.started = clock.t
    ago = clock.t - 5 * H
    for d in (S1, R1):
        svc.devices[d].hear(ago - 8 * H)
    svc.devices[R1].available = False

    def alert(key, ieee, **data):
        return {"dedupe_key": key(ieee), "ts": ago, "data": {"ieee": ieee, **data}}
    gone = "cc:00:00:00:00:00:00:01"
    w.resume([alert(mw.lost_key, S1), alert(mw.lost_key, S2), alert(mw.lost_key, gone),
              alert(mw.router_key, R1, children=[S1])])
    c.check("the ones still silent stay lost and silent", set(w.lost) == {S1} and set(w.silent) == {R1}, (w.lost, w.silent))
    c.check("one heard since, and one removed, are cleared",
            sorted(x.resolved) == sorted([mw.lost_key(S2), mw.lost_key(gone)]), x.resolved)
    clock.t += 60
    w.tick()
    c.check("no new alert", not x.alerts, x.alerts)
    c.check("and no rescue in the first 30 min", w.window is None, w.window)
    clock.t += 30 * 60
    w.tick()
    c.check("then one", w.window and w.window["ieee"] == S1, w.window)
    w.heard(S1)
    w.heard(R1)
    c.check("a frame clears what the run before raised",
            {mw.lost_key(S1), mw.router_key(R1)} <= set(x.resolved), x.resolved)


def _wiring(c: Checker):
    c.section("wired into the service")
    from core.service import ZigbeeService
    svc = _world().svc
    saved, ended = [], []
    svc._save_json = lambda path, data: saved.append((path, dict(data)))
    was, alerts = mw._watch, mw._open_alerts
    try:
        mw._open_alerts = lambda: [{"dedupe_key": mw.lost_key(S1), "ts": svc.devices[S1].last_seen / 1000 + 1,
                                    "data": {"ieee": S1}}]
        mw.install(svc)
        mw.install(svc)
        c.check("starting takes up the open alerts", S1 in mw._watch.lost, mw._watch.lost)
        c.check("starting twice adds one rule", svc.ban_manager._rules.count(mw._refuses) == 1)
        out = ZigbeeService.set_switched(svc, R2, True)
        c.check("the switched mark is saved with the device settings", out["success"] and out["mesh"]["switched"]
                and saved == [("./data/device_settings.json", {R2: {"switched": True}})], (out, saved))
        ZigbeeService.set_switched(svc, S1, True)
        c.check("a refused mark saves nothing", len(saved) == 1, saved)
        mw._watch.user_permit = lambda: ended.append(1)

        async def permit(seconds, node=None):
            pass
        svc.app.permit = permit
        for seconds in (60, 0):
            asyncio.run(ZigbeeService.permit_join(svc, seconds))
        c.check("opening and closing joining both end a rescue", len(ended) == 2, ended)
    finally:
        mw._watch, mw._open_alerts = was, alerts


def run() -> Checker:
    c = Checker("mesh_rescue")
    _routers(c)
    _weak(c)
    _rescues(c)
    _strangers(c)
    _startup(c)
    _wiring(c)
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

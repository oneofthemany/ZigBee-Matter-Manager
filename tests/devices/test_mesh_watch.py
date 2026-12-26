"""
docs/mesh-health.md §3: a battery device silent past its own cadence is lost
and alerted, then cleared on its next frame; one quiet within its cadence is
not.
"""

from __future__ import annotations

from types import SimpleNamespace as NS

from harness import Checker

from modules import mesh_watch as mw

H = 3600.0
SENSOR, SENSOR2, CHATTY = "aa:00:00:00:00:00:00:01", "aa:00:00:00:00:00:00:02", "aa:00:00:00:00:00:00:03"
ROUTER = "bb:00:00:00:00:00:00:01"


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


class Dev:
    def __init__(self, ieee, role="EndDevice", battery=True, checkin_s=None, seen=None):
        self.ieee = ieee
        self._role = role
        self.is_battery = battery
        self.last_seen = int(seen * 1000) if seen else 0
        self.state = {}
        clusters = {0x0020: NS(_attr_cache={0: int(checkin_s * 4)})} if checkin_s else {}
        self.zigpy_dev = NS(endpoints={1: NS(in_clusters=clusters)}, model="m", manufacturer="x")

    def get_role(self):
        return self._role

    def hear(self, t):
        self.last_seen = int(t * 1000)


def _service(devs, names=None):
    out = []
    return NS(devices={d.ieee: d for d in devs}, friendly_names=names or {}, device_settings={},
              _emit_sync=lambda kind, data: out.append((kind, data)), out=out)


def _watch(svc, clock):
    alerts, resolved = [], []
    w = mw.MeshWatch(svc, clock=clock,
                     raise_alert=lambda sev, src, title, msg, dedupe_key=None, data=None:
                     alerts.append(NS(sev=sev, title=title, msg=msg, key=dedupe_key, data=data)),
                     resolve_alert=lambda key: resolved.append(key),
                     off_loop=lambda fn, *a: fn(*a))
    return w, alerts, resolved


def _lost(c: Checker):
    c.section("h1: lost after the decided margin, not while quiet within cadence")
    c.check("3 missed reports of an hourly device", mw.lost_after(H) == 3 * H)
    c.check("never sooner than 2 h for a chatty device", mw.lost_after(600) == 2 * H)
    c.check("6 h with no known cadence", mw.lost_after(None) == 6 * H)

    clock = Clock()
    hourly = Dev(SENSOR, checkin_s=H, seen=clock.t)
    unknown = Dev(SENSOR2, seen=clock.t)
    chatty = Dev(CHATTY, checkin_s=600, seen=clock.t)
    router = Dev(ROUTER, role="Router", battery=False, seen=clock.t - 30 * H)
    svc = _service([hourly, unknown, chatty, router], {SENSOR: "Motion - Hall"})
    w, alerts, resolved = _watch(svc, clock)
    c.check("the check-in interval is read as the cadence",
            mw.expected_interval(hourly) == (H, "check-in"), mw.expected_interval(hourly))

    clock.t += 1.9 * H
    w.tick()
    c.check("a 10-min device quiet 1.9 h is not lost (2 h floor)", CHATTY not in w.lost, w.lost)
    clock.t += 1.0 * H
    w.tick()
    c.check("an hourly device quiet 2.9 h is not lost", SENSOR not in w.lost, w.lost)
    c.check("a 10-min device quiet 2.9 h is", CHATTY in w.lost, w.lost)
    c.check("a mains router is never judged by the battery rule", ROUTER not in w.lost)

    clock.t += 0.2 * H
    n = len(alerts)
    w.tick()
    c.check("after 3.1 h the hourly device is lost", SENSOR in w.lost, w.lost)
    mine = [a for a in alerts[n:] if a.key == mw.lost_key(SENSOR)]
    c.check("with one alert naming it, keyed on its ieee",
            len(mine) == 1 and "Motion - Hall" in mine[0].title and mine[0].data["ieee"] == SENSOR, alerts)
    log = [d for k, d in svc.out if k == "log" and d["ieee"] == SENSOR]
    c.check("and a logbook entry", bool(log) and log[-1]["level"] == "WARNING"
            and log[-1]["category"] == "connection" and "lost" in log[-1]["message"], log)
    c.check("a device with no cadence is still not lost at 3.1 h", SENSOR2 not in w.lost)

    n = len(alerts)
    w.tick()
    c.check("a second tick raises nothing new", len(alerts) == n, alerts[n:])

    hourly.hear(clock.t)
    w.heard(SENSOR)
    c.check("its next frame clears it and the alert",
            SENSOR not in w.lost and resolved == [mw.lost_key(SENSOR)], (w.lost, resolved))
    c.check("and says so in the logbook", "back on the mesh" in svc.out[-1][1]["message"], svc.out[-1])
    w.heard(SENSOR)
    c.check("a frame from a device that was not lost does nothing", resolved == [mw.lost_key(SENSOR)])

    clock.t += 3 * H
    w.tick()
    c.check("a device with no cadence is lost past 6 h", SENSOR2 in w.lost, w.lost)

    never = Dev("cc:00:00:00:00:00:00:01")
    svc.devices[never.ieee] = never
    w.tick()
    c.check("a device never heard stays unknown, not lost", never.ieee not in w.lost)


def run() -> Checker:
    c = Checker("mesh_watch")
    _lost(c)
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

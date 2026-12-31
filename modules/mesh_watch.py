"""
Mesh health watch (docs/mesh-health.md §3-6): battery devices silent past
their own cadence, routers that went away and the children they leave at risk,
weak parents, and the automatic rescue window.

One watch per service (`install`). `tick` runs every TICK_SEC from the
service's task, `heard` on every frame. Clock, alerts, the off-loop runner and
the task spawner are injectable so tests drive the real rules without the app.

Limits are the form's (f-01ed9bc2 decisions).
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

logger = logging.getLogger("modules.mesh_watch")

LOST_MISSED_REPORTS = 3
LOST_MIN_SEC = 2 * 3600
LOST_UNKNOWN_SEC = 6 * 3600
TICK_SEC = 60

RESCUE_WINDOW_SEC = 120
# A router's own window starts when its request lands, so refusing strangers
# outlasts the last request by this.
RESCUE_GRACE_SEC = 5
RESCUE_COOLDOWN_SEC = 30 * 60
RESCUE_MAX_PER_DAY = 6
WEAK_PARENT_LQI = 60

SOURCE = "mesh"
REFUSED_FILE = "./data/rescue_refused.json"
POLL_CONTROL = 0x0020
# Neighbour-table relationship: what the neighbour is to the table's owner.
REL_PARENT, REL_CHILD = 0, 1
DAY = 86400.0


def lost_key(ieee: str) -> str:
    return f"mesh_lost:{ieee}"


def router_key(ieee: str) -> str:
    return f"mesh_router_silent:{ieee}"


def _default_raise(severity, source, title, message, dedupe_key=None, data=None):
    from modules.app_alerts import raise_alert
    return raise_alert(severity, source, title, message, dedupe_key=dedupe_key, data=data)


def _open_alerts() -> List[Dict[str, Any]]:
    from modules.app_alerts import get_alert_center
    return [a for a in get_alert_center().list_alerts() if a.get("source") == SOURCE]


def _default_resolve(dedupe_key):
    from modules.app_alerts import resolve_alert
    return resolve_alert(dedupe_key)


def _off_loop(fn: Callable, *args) -> None:
    """The alert store writes its JSON file: never on the event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        fn(*args)
        return
    loop.run_in_executor(None, fn, *args)


_tasks: Set[asyncio.Task] = set()


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def _rel(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _checkin_sec(device) -> Optional[float]:
    """The Poll Control check-in interval the device holds, if read."""
    z = getattr(device, "zigpy_dev", None)
    for ep_id, ep in (getattr(z, "endpoints", None) or {}).items():
        if ep_id == 0:
            continue
        cl = (getattr(ep, "in_clusters", None) or {}).get(POLL_CONTROL)
        v = (getattr(cl, "_attr_cache", None) or {}).get(0x0000) if cl is not None else None
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v) / 4.0
    return None


def expected_interval(device, requested_max: Optional[float] = None) -> Tuple[Optional[float], Optional[str]]:
    """(seconds, source): the shortest interval the device is known to keep.
    Any frame proves it alive, so the shortest is the yardstick; change-only
    reporting is no cadence."""
    known = []
    try:
        from modules.device_profiles import report_cadence
        cad = report_cadence(device, "temperature", requested_max)
        if cad.get("interval_sec") and not cad.get("change_only"):
            known.append((float(cad["interval_sec"]), f"report {cad.get('source')}"))
    except Exception as e:
        logger.debug(f"report cadence unavailable: {e}")
    checkin = _checkin_sec(device)
    if checkin:
        known.append((checkin, "check-in"))
    return min(known) if known else (None, None)


def lost_after(interval: Optional[float]) -> float:
    if not interval:
        return float(LOST_UNKNOWN_SEC)
    return max(LOST_MISSED_REPORTS * interval, float(LOST_MIN_SEC))


def _span(sec: float) -> str:
    sec = max(0, int(sec))
    if sec < 3600:
        return f"{sec // 60} min"
    h, m = divmod(sec // 60, 60)
    return f"{h} h {m} min" if m else f"{h} h"


class MeshWatch:
    def __init__(self, service, clock: Callable[[], float] = time.time,
                 raise_alert: Callable = _default_raise, resolve_alert: Callable = _default_resolve,
                 off_loop: Callable = _off_loop, spawn: Callable = _spawn):
        self.service = service
        self._clock = clock
        self._raise = raise_alert
        self._resolve = resolve_alert
        self._off_loop = off_loop
        self._spawn = spawn
        # Nothing is heard while the hub is down: silence counts from here.
        self.started = clock()
        self.lost: Dict[str, Dict[str, Any]] = {}
        # child ieee -> last-known parent ieee; kept until a newer one is seen
        self.parents: Dict[str, str] = {}
        self._rows: Dict[str, Set[Tuple[str, Optional[int]]]] = {}
        self.links: Dict[Tuple[str, str], int] = {}
        self.neighbours: Dict[str, Set[str]] = {}
        self.silent: Dict[str, Dict[str, Any]] = {}
        self.rescue_starts: Dict[str, List[float]] = {}
        self.window: Optional[Dict[str, Any]] = None
        # The window whose joining a router may still allow: outlives `window`
        # when the user's own joining ends that early.
        self.guard: Optional[Dict[str, Any]] = None
        # Refused for good, since a leave request can fail and a device can
        # announce itself late; only the user's own joining lets one in.
        self.strangers: Set[str] = set()
        self._save_lock = threading.Lock()
        self.rescues: deque = deque(maxlen=50)

    # ── plumbing ─────────────────────────────────────────────────────────

    def _devices(self) -> Dict[str, Any]:
        return getattr(self.service, "devices", None) or {}

    def _name(self, ieee: Optional[str]) -> Optional[str]:
        if not ieee:
            return None
        return (getattr(self.service, "friendly_names", None) or {}).get(ieee) or ieee

    def _log(self, level: str, ieee: Optional[str], text: str, **extra) -> None:
        logger.log(getattr(logging, level), text)
        emit = getattr(self.service, "_emit_sync", None)
        if callable(emit):
            try:
                emit("log", {"level": level, "message": text, "ieee": ieee,
                             "device_name": self._name(ieee) or "Unknown",
                             "category": "connection", **extra})
            except Exception as e:
                logger.debug(f"logbook entry not made: {e}")

    def _alert(self, severity, key, title, message, data) -> None:
        def go():
            try:
                self._raise(severity, SOURCE, title, message, dedupe_key=key, data=data)
            except Exception as e:
                logger.debug(f"alert {key} not raised: {e}")
        self._off_loop(go)

    def _clear(self, key) -> None:
        def go():
            try:
                self._resolve(key)
            except Exception as e:
                logger.debug(f"alert {key} not resolved: {e}")
        self._off_loop(go)

    def _requested_max(self, ieee: str) -> Optional[float]:
        saved = (getattr(self.service, "device_settings", None) or {}).get(ieee) or {}
        v = (saved.get("updates") or {}).get("reporting_max")
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _role(dev) -> str:
        try:
            return str(dev.get_role())
        except Exception:
            return "Unknown"

    def _is_battery(self, dev) -> bool:
        if self._role(dev) in ("Coordinator", "Router"):
            return False
        try:
            return bool(dev.is_battery)
        except Exception:
            return False

    @staticmethod
    def _available(dev) -> bool:
        try:
            return bool(dev.is_available())
        except Exception:
            return False

    def switched(self, ieee: Optional[str]) -> bool:
        saved = (getattr(self.service, "device_settings", None) or {}).get(ieee or "") or {}
        return bool(saved.get("switched"))

    def _coordinator(self) -> Optional[str]:
        for ieee, dev in self._devices().items():
            if self._role(dev) == "Coordinator":
                return ieee
        app = getattr(self.service, "app", None)
        ieee = getattr(app, "ieee", None)
        return str(ieee) if ieee is not None else None

    # ── startup ──────────────────────────────────────────────────────────

    def resume(self, alerts: List[Dict[str, Any]]) -> None:
        """Take up the alerts a previous run left open: they outlive it on disk,
        and only a device held here as lost or silent clears its own."""
        for a in alerts:
            key, ieee = a.get("dedupe_key"), (a.get("data") or {}).get("ieee")
            dev = self._devices().get(ieee)
            seen = (getattr(dev, "last_seen", 0) or 0) / 1000.0
            if dev is None or seen > a.get("ts", 0):
                self._clear(key)
            elif key == lost_key(ieee):
                self.lost[ieee] = {"since": a["ts"], "last_seen": seen}
            elif key == router_key(ieee):
                self.silent[ieee] = {"since": a["ts"], "children": a["data"].get("children") or []}

    def restore(self, saved: Dict[str, Any]) -> None:
        """Take up what a previous run refused, and a window it left open.
        Devices restored or joined before this rule was in place are removed."""
        self.strangers = {str(i).lower() for i in saved.get("refused") or []}
        until = float(saved.get("until") or 0)
        if until > self._clock():
            self.guard = {"ieee": None, "opening": False, "until": until,
                          "known": self._known(), "refused": set()}
        for ieee in self.strangers & set(self._devices()):
            self._spawn(self.service._kick_banned_device(self._devices()[ieee].zigpy_dev))

    def _keep(self) -> None:
        def go():
            # Read under the lock: the last write always holds the newest state.
            with self._save_lock:
                g = self.guard
                self.service._save_json(REFUSED_FILE, {"refused": sorted(self.strangers),
                                                       "until": g["until"] if g else 0})
        self._off_loop(go)

    # ── tick ─────────────────────────────────────────────────────────────

    def tick(self) -> None:
        now = self._clock()
        self._forget_removed()
        self._read_topology()
        for ieee, dev in list(self._devices().items()):
            try:
                role = self._role(dev)
                if role == "Router":
                    self._check_router(ieee, dev, now)
                elif self._is_battery(dev):
                    self._check_lost(ieee, dev, now)
            except Exception as e:
                logger.debug(f"[{ieee}] mesh check skipped: {type(e).__name__}: {e}")
        self._finish_window(now)
        for ieee in list(self.lost):
            self._maybe_rescue(ieee, now)

    def _forget_removed(self) -> None:
        """A device removed from ZMM is no longer lost, silent or rescued."""
        devs = self._devices()
        for held, key in ((self.lost, lost_key), (self.silent, router_key)):
            for ieee in [i for i in held if i not in devs]:
                del held[ieee]
                self._clear(key(ieee))

    # ── h2: who is whose parent ──────────────────────────────────────────

    def _read_topology(self) -> None:
        app = getattr(self.service, "app", None)
        tables = getattr(getattr(app, "topology", None), "neighbors", None) or {}
        links: Dict[Tuple[str, str], int] = {}
        near: Dict[str, Set[str]] = {}
        for owner, rows in list(tables.items()):
            src = str(owner)
            before, seen = self._rows.get(src, set()), set()
            for n in rows or []:
                dst = str(getattr(n, "ieee", "") or "")
                if not dst or dst == src:
                    continue
                rel = _rel(getattr(n, "relationship", None))
                seen.add((dst, rel))
                # Only a new row can be newer than what the join audit said: an
                # old parent lists a child long after it moved.
                if (dst, rel) not in before:
                    if rel == REL_CHILD:
                        self.parents[dst] = src
                    elif rel == REL_PARENT:
                        self.parents[src] = dst
                lqi = getattr(n, "lqi", None)
                if isinstance(lqi, (int, float)):
                    key = tuple(sorted((src, dst)))
                    links[key] = min(links.get(key, 255), int(lqi))
                near.setdefault(src, set()).add(dst)
                near.setdefault(dst, set()).add(src)
            self._rows[src] = seen
        # A silent router's table is not rescanned: keep what it last said.
        self.links.update(links)
        for k, v in near.items():
            self.neighbours.setdefault(k, set()).update(v)

    def note_parent(self, child: str, parent: Optional[str]) -> None:
        """An accepted join or rejoin named the device's parent."""
        if child and parent and child != parent:
            self.parents[child] = parent

    def children_of(self, router: str) -> List[str]:
        devs = self._devices()
        return sorted(c for c, p in self.parents.items() if p == router and c in devs)

    def _check_router(self, ieee: str, dev, now: float) -> None:
        if not (getattr(dev, "last_seen", 0) or 0):
            return  # never heard: unknown
        if self._available(dev):
            if ieee in self.silent:
                self._router_back(ieee)
            return
        from device.state import CONSIDER_UNAVAILABLE_MAINS
        if ieee in self.silent or now - self.started < CONSIDER_UNAVAILABLE_MAINS:
            return
        kids = self.children_of(ieee)
        self.silent[ieee] = {"since": now, "children": kids}
        name = self._name(ieee)
        names = ", ".join(self._name(k) for k in kids)
        risk = (f"Its last-known children are at risk of dropping off: {names}." if kids
                else "No children of it are known.")
        self._log("WARNING", ieee, f"[{ieee}] ({name}) router silent; at risk: {names or 'none known'}",
                  mesh={"event": "router_silent", "children": kids})
        self._alert("warning", router_key(ieee), f"Router {name} is not responding",
                    f"{name} has not been heard past its availability threshold; it may be "
                    f"switched off or unplugged. {risk} This clears when it is heard again.",
                    {"ieee": ieee, "children": kids})

    def _router_back(self, ieee: str) -> None:
        if self.silent.pop(ieee, None) is None:
            return
        self._log("INFO", ieee, f"[{ieee}] ({self._name(ieee)}) router heard again",
                  mesh={"event": "router_back"})
        self._clear(router_key(ieee))

    # ── h1: lost battery devices ─────────────────────────────────────────

    def _check_lost(self, ieee: str, dev, now: float) -> None:
        seen_ms = getattr(dev, "last_seen", 0) or 0
        if not seen_ms:
            return  # never heard: unknown, not lost
        age = now - seen_ms / 1000.0
        interval, source = expected_interval(dev, self._requested_max(ieee))
        limit = lost_after(interval)
        if min(age, now - self.started) <= limit or ieee in self.lost:
            return
        parent = self.parents.get(ieee)
        self.lost[ieee] = {"since": now, "last_seen": seen_ms / 1000.0, "interval_sec": interval,
                           "source": source, "threshold_sec": limit, "parent": parent}
        name = self._name(ieee)
        cadence = (f"it should be heard at least every {_span(interval)} ({source})"
                   if interval else "its cadence is unknown")
        via = ""
        if parent:
            state = "not responding" if parent in self.silent else "still heard"
            via = f" Its last-known parent is {self._name(parent)} ({state})."
        text = (f"[{ieee}] ({name}) lost: not heard for {_span(age)}; {cadence}, "
                f"so it counts as lost after {_span(limit)}")
        self._log("WARNING", ieee, text, mesh={"event": "lost", **self.lost[ieee]})
        self._alert("warning", lost_key(ieee), f"{name} has dropped off the mesh",
                    f"{name} has not been heard for {_span(age)}; {cadence}.{via} "
                    "Its parent router may have been switched off or unplugged. "
                    "This clears when it is heard again.",
                    {"ieee": ieee, "parent": parent})

    def heard(self, ieee: str) -> None:
        """A frame from `ieee` arrived. O(1) unless it was lost or silent."""
        if ieee in self.silent:
            self._router_back(ieee)
        info = self.lost.pop(ieee, None)
        if info is None:
            return
        gone = self._clock() - info["last_seen"]
        self._log("INFO", ieee, f"[{ieee}] ({self._name(ieee)}) back on the mesh after {_span(gone)}",
                  mesh={"event": "found"})
        self._clear(lost_key(ieee))

    # ── h6: weak parents ─────────────────────────────────────────────────

    def parent_view(self, ieee: str) -> Optional[Dict[str, Any]]:
        """The device's last-known parent and why it is weak, with advice."""
        parent = self.parents.get(ieee)
        if not parent:
            return None
        lqi = self.links.get(tuple(sorted((ieee, parent))))
        name, pname = self._name(ieee), self._name(parent)
        reasons, advice = [], []
        if self.switched(parent):
            reasons.append("switched")
            advice.append(f"{pname} is on a switched supply: while it is off, {name} has no "
                          "route. Keep it powered, or re-pair this device next to a router "
                          "that is always on.")
        if lqi is not None and lqi < WEAK_PARENT_LQI:
            reasons.append("weak_link")
            advice.append(f"The link to {pname} is weak (LQI {lqi}, below {WEAK_PARENT_LQI}): "
                          "move the device closer or add an always-on router between them.")
        return {"ieee": parent, "name": pname, "lqi": lqi, "switched": self.switched(parent),
                "silent": parent in self.silent, "weak": bool(reasons), "reasons": reasons,
                "advice": advice}

    def set_switched(self, ieee: str, on: bool) -> Dict[str, Any]:
        """Mark a router as on a switched supply. Persisting is the caller's."""
        dev = self._devices().get(ieee)
        if dev is None or self._role(dev) != "Router":
            return {"success": False, "error": "Only a router can be marked switched"}
        settings = self.service.device_settings.setdefault(ieee, {})
        if on:
            settings["switched"] = True
        else:
            settings.pop("switched", None)
        return {"success": True, "ieee": ieee, "switched": bool(on)}

    def device_view(self, ieee: str) -> Dict[str, Any]:
        dev = self._devices().get(ieee)
        out: Dict[str, Any] = {"lost": ieee in self.lost}
        if dev is not None and self._role(dev) == "Router":
            out.update(router=True, switched=self.switched(ieee), silent=ieee in self.silent,
                       children=[{"ieee": c, "name": self._name(c)} for c in self.children_of(ieee)])
        elif dev is not None and self._is_battery(dev):
            out["parent"] = self.parent_view(ieee)
        return out

    def health(self) -> Dict[str, Any]:
        devs = self._devices()
        routers, weak = [], []
        for ieee, dev in devs.items():
            role = self._role(dev)
            if role == "Router":
                routers.append({"ieee": ieee, "name": self._name(ieee), **self.device_view(ieee)})
            elif self._is_battery(dev):
                p = self.parent_view(ieee)
                if p and p["weak"]:
                    weak.append({"ieee": ieee, "name": self._name(ieee), "parent": p})
        routers.sort(key=lambda r: (not r["silent"], str(r["name"]).lower()))
        weak.sort(key=lambda w: str(w["name"]).lower())
        lost = [{"ieee": i, "name": self._name(i), **v} for i, v in self.lost.items()]
        w = self.window
        return {"lost": lost, "routers": routers, "weak": weak, "rescues": list(self.rescues)[::-1],
                "window": None if not w else {k: w[k] for k in ("ieee", "until", "targets")},
                "limits": {"weak_lqi": WEAK_PARENT_LQI, "window_sec": RESCUE_WINDOW_SEC}}

    # ── h7: rescue window ────────────────────────────────────────────────

    def _user_joining(self, now: float) -> bool:
        return float(getattr(self.service, "pairing_expiration", 0) or 0) > now

    def rescue_targets(self, ieee: str) -> List[str]:
        """Its last parent and that parent's routers that still answer; the
        coordinator when none is known."""
        devs = self._devices()
        parent = self.parents.get(ieee)
        out: List[str] = []
        coord = self._coordinator()
        if parent:
            if parent == coord:
                out.append(coord)
            for r in [parent] + sorted(self.neighbours.get(parent, ())):
                d = devs.get(r)
                if d is not None and self._role(d) == "Router" and self._available(d) and r not in out:
                    out.append(r)
        if not out and coord:
            out.append(coord)
        return out

    def _maybe_rescue(self, ieee: str, now: float) -> bool:
        if self.window is not None or self._user_joining(now):
            return False
        starts = [t for t in self.rescue_starts.get(ieee, []) if now - t < DAY]
        self.rescue_starts[ieee] = starts
        # A start counts as one: the rescues of the run before are not known.
        if now - max(starts[-1:] + [self.started]) < RESCUE_COOLDOWN_SEC:
            return False
        if len(starts) >= RESCUE_MAX_PER_DAY:
            return False
        targets = self.rescue_targets(ieee)
        app = getattr(self.service, "app", None)
        if not targets or app is None:
            return False
        starts.append(now)
        self.window = self.guard = {
            "ieee": ieee, "start": now, "opening": True,
            "until": now + RESCUE_WINDOW_SEC + RESCUE_GRACE_SEC,
            "targets": targets, "known": self._known(), "refused": set()}
        self._keep()
        via = ", ".join(self._name(t) for t in targets)
        self._log("INFO", ieee, f"[{ieee}] ({self._name(ieee)}) rescue: joining open "
                  f"{RESCUE_WINDOW_SEC} s via {via}; only known devices may stay",
                  mesh={"event": "rescue", "targets": targets})
        self._spawn(self._open(app, self.window))
        return True

    async def _open(self, app, w: Dict[str, Any]) -> None:
        """Open joining on each target; the window's end counts from the last."""
        import zigpy.types as zt
        try:
            for t in w["targets"]:
                if self.window is not w:
                    return  # the user's own joining took over
                try:
                    await app.permit(RESCUE_WINDOW_SEC, node=zt.EUI64.convert(t))
                except Exception as e:
                    logger.warning(f"Rescue could not open joining via {self._name(t)}: {e}")
        finally:
            w["until"] = self._clock() + RESCUE_WINDOW_SEC + RESCUE_GRACE_SEC
            w["opening"] = False
            self._keep()

    def _known(self) -> Set[str]:
        """Ours: also what zigpy holds that ZMM could not load."""
        app = getattr(self.service, "app", None)
        held = {str(i) for i in (getattr(app, "devices", None) or {})}
        return (set(self._devices()) | held) - self.strangers

    def refuses(self, ieee: str) -> bool:
        """Ban rule: a device unknown when a rescue began may not join through
        it, nor later, until the user opens joining."""
        now = self._clock()
        if self._user_joining(now):
            return False
        if ieee in self.strangers:
            return True
        g = self.guard
        if g is None or ieee in g["known"] or not (g["opening"] or now < g["until"]):
            return False
        g["refused"].add(ieee)
        self.strangers.add(ieee)
        self._keep()
        self._log("WARNING", ieee, f"[{ieee}] unknown device joined during a rescue window: refused. "
                  "To add it, open joining and pair it again", mesh={"event": "rescue_refused"})
        return True

    def joined(self, ieee: str) -> None:
        """The radio let `ieee` in, which can be long before it announces itself:
        judged now, by whose joining was open."""
        if not self._user_joining(self._clock()):
            self.refuses(ieee)
            return
        if self.guard is not None:
            self.guard["known"].add(ieee)
        if ieee in self.strangers:
            self.strangers.discard(ieee)
            self._keep()

    def _finish_window(self, now: float, why: Optional[str] = None) -> None:
        w = self.window
        if w is None or (why is None and (w["opening"] or now < w["until"])):
            return
        self.window = None
        ieee = w["ieee"]
        back = ieee not in self.lost
        result = "back on the mesh" if back else "still lost"
        removed = sorted(w["refused"])
        text = f"[{ieee}] ({self._name(ieee)}) rescue ended" + (f" ({why})" if why else "") + f": {result}"
        if removed:
            text += f"; {len(removed)} unknown device(s) refused"
        self.rescues.append({"ieee": ieee, "name": self._name(ieee), "start": w["start"], "end": now,
                             "targets": w["targets"], "back": back, "removed": removed, "ended_by": why})
        self._log("INFO" if back else "WARNING", ieee, text,
                  mesh={"event": "rescue_result", "back": back, "removed": removed})

    def user_permit(self) -> None:
        """The user opened or closed joining: their pairing wins over a rescue.
        `guard` stays, for the routers the rescue already opened."""
        self._finish_window(self._clock(), why="joining changed by the user")


_watch: Optional[MeshWatch] = None


def get_watch() -> Optional[MeshWatch]:
    return _watch


def install(service, **kw) -> MeshWatch:
    global _watch
    _watch = MeshWatch(service, **kw)
    bans = getattr(service, "ban_manager", None)
    if bans is not None and hasattr(bans, "add_rule"):
        bans.add_rule(_refuses)
    try:
        _watch.resume(_open_alerts())
    except Exception as e:
        logger.warning(f"Open mesh alerts not taken up: {type(e).__name__}: {e}")
    try:
        _watch.restore(_saved_refusals())
    except Exception as e:
        logger.warning(f"Refused devices not taken up: {type(e).__name__}: {e}")
    try:
        # Rows from before the start are old news: they must not outrank a rejoin.
        _watch._read_topology()
    except Exception as e:
        logger.debug(f"topology not read yet: {e}")
    return _watch


def _saved_refusals() -> Dict[str, Any]:
    try:
        with open(REFUSED_FILE) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _refuses(ieee: str) -> bool:
    return _watch is not None and _watch.refuses(ieee)


def heard(ieee: str) -> None:
    if _watch is not None:
        _watch.heard(ieee)


def note_parent(child: str, parent: Optional[str]) -> None:
    if _watch is not None:
        _watch.note_parent(child, parent)


def joined(ieee: str) -> None:
    if _watch is not None:
        _watch.joined(ieee)


def user_permit() -> None:
    if _watch is not None:
        _watch.user_permit()


def device_view(ieee: str) -> Optional[Dict[str, Any]]:
    return _watch.device_view(ieee) if _watch is not None else None


async def run(service) -> None:
    """The service's watch task: one tick a minute."""
    watch = install(service)
    while True:
        await asyncio.sleep(TICK_SEC)
        try:
            watch.tick()
        except Exception as e:
            logger.warning(f"Mesh watch tick failed: {type(e).__name__}: {e}")

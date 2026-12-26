"""
Mesh health watch (docs/mesh-health.md §3-6): battery devices silent past
their own cadence, routers that went away and the children they leave at risk,
weak parents, and the automatic rescue window.

One watch per service (`install`). `tick` runs every TICK_SEC from the
service's task, `heard` on every frame. Clock, alerts and the off-loop runner
are injectable so tests drive the real rules without the app.

Limits are the form's (f-01ed9bc2 decisions).
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger("modules.mesh_watch")

LOST_MISSED_REPORTS = 3
LOST_MIN_SEC = 2 * 3600
LOST_UNKNOWN_SEC = 6 * 3600
TICK_SEC = 60

SOURCE = "mesh"
POLL_CONTROL = 0x0020


def lost_key(ieee: str) -> str:
    return f"mesh_lost:{ieee}"


def _default_raise(severity, source, title, message, dedupe_key=None, data=None):
    from modules.app_alerts import raise_alert
    return raise_alert(severity, source, title, message, dedupe_key=dedupe_key, data=data)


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
                 off_loop: Callable = _off_loop):
        self.service = service
        self._clock = clock
        self._raise = raise_alert
        self._resolve = resolve_alert
        self._off_loop = off_loop
        self.lost: Dict[str, Dict[str, Any]] = {}

    # ── plumbing ─────────────────────────────────────────────────────────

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

    # ── h1: lost battery devices ─────────────────────────────────────────

    def tick(self) -> None:
        now = self._clock()
        for ieee, dev in list((getattr(self.service, "devices", None) or {}).items()):
            try:
                if self._is_battery(dev):
                    self._check_lost(ieee, dev, now)
            except Exception as e:
                logger.debug(f"[{ieee}] mesh check skipped: {type(e).__name__}: {e}")

    def _check_lost(self, ieee: str, dev, now: float) -> None:
        seen_ms = getattr(dev, "last_seen", 0) or 0
        if not seen_ms:
            return  # never heard: unknown, not lost
        age = now - seen_ms / 1000.0
        interval, source = expected_interval(dev, self._requested_max(ieee))
        limit = lost_after(interval)
        if age <= limit or ieee in self.lost:
            return
        self.lost[ieee] = {"since": now, "last_seen": seen_ms / 1000.0, "interval_sec": interval,
                           "source": source, "threshold_sec": limit}
        name = self._name(ieee)
        cadence = (f"it should be heard at least every {_span(interval)} ({source})"
                   if interval else "its cadence is unknown")
        text = (f"[{ieee}] ({name}) lost: not heard for {_span(age)}; {cadence}, "
                f"so it counts as lost after {_span(limit)}")
        self._log("WARNING", ieee, text, mesh={"event": "lost", **self.lost[ieee]})
        self._alert("warning", lost_key(ieee), f"{name} has dropped off the mesh",
                    f"{name} has not been heard for {_span(age)}; {cadence}. "
                    "Its parent router may have been switched off or unplugged. "
                    "This clears when it is heard again.",
                    {"ieee": ieee})

    def heard(self, ieee: str) -> None:
        """A frame from `ieee` arrived. O(1) unless it was lost."""
        info = self.lost.pop(ieee, None)
        if info is None:
            return
        gone = self._clock() - info["last_seen"]
        self._log("INFO", ieee, f"[{ieee}] ({self._name(ieee)}) back on the mesh after {_span(gone)}",
                  mesh={"event": "found"})
        self._clear(lost_key(ieee))


_watch: Optional[MeshWatch] = None


def get_watch() -> Optional[MeshWatch]:
    return _watch


def install(service, **kw) -> MeshWatch:
    global _watch
    _watch = MeshWatch(service, **kw)
    return _watch


def heard(ieee: str) -> None:
    if _watch is not None:
        _watch.heard(ieee)


async def run(service) -> None:
    """The service's watch task: one tick a minute."""
    watch = install(service)
    while True:
        await asyncio.sleep(TICK_SEC)
        try:
            watch.tick()
        except Exception as e:
            logger.warning(f"Mesh watch tick failed: {type(e).__name__}: {e}")

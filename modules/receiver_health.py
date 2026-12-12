"""
Hive receiver (SLR) health: write failures, back-off, read-back latency and
silence, and the app alerts that tell the user a receiver needs a power cycle.

Why this exists (docs/heating-controller.md, "Receiver health"): Hive SLR
receivers degrade over a day or two and then stop answering, or lose their
thermostat, until they are power-cycled. Their radio stays on the mesh, so
last_seen keeps looking healthy. The signals that do show it are:

- writes that time out or are rejected,
- the 5 s read-back after a write getting slow or timing out,
- no thermostat-cluster (0x0201) report or reply for a long time.

One tracker per process (get_receiver_health()). device/commands.py feeds it
write and read-back results, handlers/hvac.py feeds it 0x0201 traffic, and the
heating controller asks it whether a failing receiver is due a retry and runs
the silence check on each tick. The clock and the alert functions are
injectable so tests run without the app.

Thresholds are the user's choices on intent form f-921fd4bc.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

logger = logging.getLogger("modules.receiver_health")

# Retry spacing while a receiver keeps failing, in minutes: the nth
# consecutive failure waits BACKOFF_MIN[n-1], the last step repeats.
BACKOFF_MIN = (5, 10, 20, 40, 60)
# "Needs a power cycle" after this many consecutive failed writes, or this
# long since the first failure of the run, whichever comes first.
ALERT_AFTER_FAILS = 3
ALERT_AFTER_SEC = 15 * 60
# Early warning: a read-back slower than this, or one that failed, on this many
# consecutive commands.
SLOW_READBACK_SEC = 2.0
SLOW_READBACK_STREAK = 2
# Early warning: no 0x0201 report or reply for this long. Receivers are
# configured to report system_mode and setpoint at least every 300 s.
SILENCE_SEC = 30 * 60
# Per-write time limit for an awaited receiver write.
WRITE_TIMEOUT_SEC = 15.0

SOURCE = "heating"


def _default_raise(severity, source, title, message, dedupe_key=None, data=None):
    from modules.app_alerts import raise_alert
    return raise_alert(severity, source, title, message, dedupe_key=dedupe_key, data=data)


def _default_resolve(dedupe_key):
    from modules.app_alerts import resolve_alert
    return resolve_alert(dedupe_key)


@dataclass
class _Rx:
    name: str
    registered_at: float
    fail_streak: int = 0
    first_fail_at: Optional[float] = None
    last_fail_at: Optional[float] = None
    last_error: Optional[str] = None
    slow_streak: int = 0
    last_readback_sec: Optional[float] = None
    last_heard_at: Optional[float] = None
    hang_alerted: bool = False
    slow_alerted: bool = False
    silent_alerted: bool = False


def hang_key(ieee: str) -> str:
    return f"receiver_hang:{ieee}"


def slow_key(ieee: str) -> str:
    return f"receiver_slow:{ieee}"


def silent_key(ieee: str) -> str:
    return f"receiver_silent:{ieee}"


class ReceiverHealth:
    def __init__(self, clock: Callable[[], float] = time.time,
                 raise_alert: Callable = _default_raise,
                 resolve_alert: Callable = _default_resolve):
        self._clock = clock
        self._raise = raise_alert
        self._resolve = resolve_alert
        self._rx: Dict[str, _Rx] = {}
        self._lock = threading.Lock()

    # ── bookkeeping ──────────────────────────────────────────────────────

    def _get(self, ieee: str, name: Optional[str] = None) -> _Rx:
        rx = self._rx.get(ieee)
        if rx is None:
            rx = _Rx(name=name or ieee, registered_at=self._clock())
            self._rx[ieee] = rx
        elif name and rx.name == ieee:
            rx.name = name
        return rx

    def _alert(self, severity: str, key: str, title: str, message: str, ieee: str) -> None:
        try:
            self._raise(severity, SOURCE, title, message, dedupe_key=key, data={"ieee": ieee})
        except Exception as e:
            logger.debug(f"raise_alert failed for {key}: {e}")

    def _clear(self, key: str) -> None:
        try:
            self._resolve(key)
        except Exception as e:
            logger.debug(f"resolve_alert failed for {key}: {e}")

    # ── writes ───────────────────────────────────────────────────────────

    def record_write(self, ieee: str, ok: bool, name: Optional[str] = None,
                     error: Optional[str] = None) -> None:
        """A write to the receiver finished: ok, or failed/timed out."""
        now = self._clock()
        with self._lock:
            rx = self._get(ieee, name)
            if ok:
                recovered = rx.fail_streak > 0
                rx.fail_streak = 0
                rx.first_fail_at = rx.last_fail_at = None
                rx.last_error = None
                rx.last_heard_at = now
                was_alerted, rx.hang_alerted = rx.hang_alerted, False
                if recovered:
                    logger.info(f"Receiver '{rx.name}' ({ieee}) answering again")
            else:
                rx.fail_streak += 1
                rx.first_fail_at = rx.first_fail_at or now
                rx.last_fail_at = now
                rx.last_error = error
                logger.warning(
                    f"Receiver '{rx.name}' ({ieee}) write failed "
                    f"({rx.fail_streak} in a row): {error or 'no answer'}; "
                    f"next retry in {self._step_min(rx.fail_streak)} min")
                was_alerted = False
        if ok:
            if was_alerted:
                self._clear(hang_key(ieee))
        else:
            self._maybe_alert_hang(ieee)

    @staticmethod
    def _step_min(fail_streak: int) -> int:
        if fail_streak <= 0:
            return 0
        return BACKOFF_MIN[min(fail_streak, len(BACKOFF_MIN)) - 1]

    def is_failing(self, ieee: str) -> bool:
        rx = self._rx.get(ieee)
        return bool(rx and rx.fail_streak > 0)

    def next_retry_at(self, ieee: str) -> Optional[float]:
        rx = self._rx.get(ieee)
        if not rx or rx.fail_streak <= 0 or rx.last_fail_at is None:
            return None
        return rx.last_fail_at + self._step_min(rx.fail_streak) * 60

    def retry_due(self, ieee: str) -> bool:
        """True when a write may be sent: the receiver isn't failing, or its
        back-off step has elapsed."""
        at = self.next_retry_at(ieee)
        return at is None or self._clock() >= at

    def _maybe_alert_hang(self, ieee: str) -> None:
        now = self._clock()
        with self._lock:
            rx = self._rx.get(ieee)
            if not rx or rx.fail_streak <= 0 or rx.hang_alerted:
                return
            failing_for = now - (rx.first_fail_at or now)
            if rx.fail_streak < ALERT_AFTER_FAILS and failing_for < ALERT_AFTER_SEC:
                return
            rx.hang_alerted = True
            name, streak, err = rx.name, rx.fail_streak, rx.last_error
            mins = int(failing_for // 60)
        self._alert(
            "error", hang_key(ieee), f"Receiver {name} needs a power cycle",
            f"Hive receiver '{name}' ({ieee}) has not answered {streak} write(s) in a row "
            f"over {mins} min ({err or 'no answer'}). Its radio may still look online. "
            f"Turn the boiler/receiver supply off for 10 s and back on. "
            f"ZMM keeps retrying every {self._step_min(streak)} min meanwhile.",
            ieee)

    # ── read-back after a write ──────────────────────────────────────────

    def record_readback(self, ieee: str, elapsed_sec: float, ok: bool,
                        name: Optional[str] = None) -> None:
        """The read-back poll after a write finished in elapsed_sec; ok is
        False when any read in it failed or timed out."""
        slow = (not ok) or elapsed_sec > SLOW_READBACK_SEC
        with self._lock:
            rx = self._get(ieee, name)
            rx.last_readback_sec = round(elapsed_sec, 2)
            if ok:
                rx.last_heard_at = self._clock()
            if not slow:
                rx.slow_streak = 0
                was_alerted, rx.slow_alerted = rx.slow_alerted, False
                fire = False
            else:
                rx.slow_streak += 1
                was_alerted = False
                fire = rx.slow_streak >= SLOW_READBACK_STREAK and not rx.slow_alerted
                if fire:
                    rx.slow_alerted = True
            rx_name, streak = rx.name, rx.slow_streak
        if was_alerted:
            self._clear(slow_key(ieee))
        if fire:
            what = "timed out or failed" if not ok else f"took {elapsed_sec:.1f} s"
            self._alert(
                "warning", slow_key(ieee), f"Receiver {rx_name} is slowing down",
                f"Hive receiver '{rx_name}' ({ieee}): the read-back after the last "
                f"{streak} commands was slow or failed (last {what}; healthy is under "
                f"{SLOW_READBACK_SEC:.0f} s). Receivers have gone on to hang a day or two "
                f"after this; a power cycle clears it.",
                ieee)

    # ── silence ──────────────────────────────────────────────────────────

    def record_heard(self, ieee: str, name: Optional[str] = None) -> None:
        """The receiver sent a 0x0201 report or reply."""
        with self._lock:
            rx = self._get(ieee, name)
            rx.last_heard_at = self._clock()
            was_alerted, rx.silent_alerted = rx.silent_alerted, False
        if was_alerted:
            self._clear(silent_key(ieee))

    def check_silence(self, ieee: str, name: Optional[str] = None) -> bool:
        """Raise the silence warning when nothing has been heard for
        SILENCE_SEC (counted from first sight when never heard). Returns
        whether the receiver is silent."""
        now = self._clock()
        with self._lock:
            rx = self._get(ieee, name)
            since = rx.last_heard_at or rx.registered_at
            silent_for = now - since
            if silent_for < SILENCE_SEC:
                return False
            if rx.silent_alerted:
                return True
            rx.silent_alerted = True
            rx_name = rx.name
        self._alert(
            "warning", silent_key(ieee), f"Receiver {rx_name} has gone quiet",
            f"Hive receiver '{rx_name}' ({ieee}) has sent no thermostat report or reply "
            f"for {int(silent_for // 60)} min; it normally reports at least every 5 min. "
            f"If its light is red or heating stops, power-cycle it.",
            ieee)
        return True

    # ── state for the UI / API ───────────────────────────────────────────

    def snapshot(self, ieee: str) -> Optional[dict]:
        rx = self._rx.get(ieee)
        if rx is None:
            return None
        return {
            "failing": rx.fail_streak > 0,
            "fail_streak": rx.fail_streak,
            "last_error": rx.last_error,
            "next_retry_at": self.next_retry_at(ieee),
            "last_readback_sec": rx.last_readback_sec,
            "slow_streak": rx.slow_streak,
            "last_heard_at": rx.last_heard_at,
            "needs_power_cycle": rx.hang_alerted,
        }


_instance: Optional[ReceiverHealth] = None
_instance_lock = threading.Lock()


def get_receiver_health() -> ReceiverHealth:
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = ReceiverHealth()
        return _instance

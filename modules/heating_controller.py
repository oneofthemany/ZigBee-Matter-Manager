"""
Active control of heating receivers and TRVs — the counterpart to the read-only
HeatingAdvisor.

Circuits hold rooms, rooms hold TRVs and an optional external sensor. Each tick
classifies every room COLD/ONTARGET/HOT with hysteresis, decides whether each
circuit calls for boiler heat, and writes TRV setpoints. Decision flow, external
sensor modes, per-TRV config and the config.yaml schema: docs/heating-controller.md.
"""
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Optional, Tuple

from modules.receiver_health import get_receiver_health

from modules.thermal_profile import (
    correct_sensor_reading,
    stratification_offset_c,
    STRATIFICATION_MAX_PLAUSIBLE_HEIGHT_M,
)

# Top-level import is fine: telemetry_db has no heavy deps.
try:
    from modules.telemetry_db import write_heating_tick as _write_heating_tick
except Exception:
    _write_heating_tick = None

# Detects the "frozen attribute" failure last_seen cannot: a device still in
# the snapshot but no longer reporting temperature.
try:
    from modules.telemetry_db import query_last_report_age_sec as _query_last_report_age
except Exception:
    _query_last_report_age = None

# A sensor that keeps reporting one frozen value passes the age check.
try:
    from modules.telemetry_db import query_distinct_values as _query_distinct_values
except Exception:
    _query_distinct_values = None

logger = logging.getLogger("modules.heating_controller")

# Hysteresis: a call starts below target - COLD_BAND and is latched until the
# room reaches target, less any learned overshoot (docs/heating-controller.md).
COLD_BAND = 0.5
HOT_BAND = 0.3      # room is HOT  if temp > target + 0.3

# The learned early stop stays above the start threshold, or the latch would
# release before it ever engaged.
MAX_EARLY_STOP_C = COLD_BAND - 0.1

# Advisory mode: a TRV judges by its own reading beside the radiator, which runs
# warmer than the room, so a cold room's TRV is set this far above target to
# keep its valve open while the boiler fires.
ADVISORY_OPEN_BOOST_C = 2.0
TRV_MAX_SETPOINT = 30.0

# out_of_hours_action 'off': the lowest setpoint a TRV accepts, so the room
# neither calls nor holds its valves open. Distinct from 'min_only' (min_temp).
OUT_OF_HOURS_OFF_C = 5.0

# A room sensor reporting one identical value this many times across this window
# is stuck, however recently the last report landed.
FLATLINE_HOURS = 12
FLATLINE_MIN_REPORTS = 6
_FLATLINE_CACHE_TTL_SEC = 600.0

# A solar suppression has to show the room warming this much, this soon.
SOLAR_PROOF_SEC = 30 * 60
SOLAR_PROOF_RISE_C = 0.2

# Receivers report a held heat call as either.
HEAT_MODES = ("heat", "emergency_heat")

OVERSHOOT_STATE_FILE = os.path.join(
    os.environ.get("ZMM_DATA_DIR", "./data"), "heating_overshoot.json")

# Room is flagged critical if its external sensor has not reported a temperature
# in this long. Per-room override: room config 'freshness_threshold_minutes'.
DEFAULT_FRESHNESS_THRESHOLD_SEC = 15 * 60

# When shutting a TRV, write (current - this) so its own thermostat holds it shut.
FORCE_CLOSE_OFFSET = 1.0

# Minimum setpoint change worth sending (avoid hammering battery TRVs)
MIN_SETPOINT_DELTA = 0.5

# How often the controller loop runs
TICK_INTERVAL_SEC = 60

# Don't repeat the same setpoint command more often than this
COMMAND_COOLDOWN_SEC = 300

# Bounce a receiver stuck commanded-but-unconfirmed (off, then heat next tick).
RECEIVER_STALL_RECOVERY_SEC = 300

# Default external-temp push cadence when mode='push' and room doesn't override
DEFAULT_EXT_TEMP_PUSH_INTERVAL_SEC = 300

# Min delta before we re-push external temp to a TRV (°C). Saves battery airtime.
EXT_TEMP_PUSH_MIN_DELTA = 0.3

# After this many consecutive failed writes the push interval doubles per
# further failure, capped at the max. See docs/heating-controller.md.
EXT_PUSH_FAIL_STREAK_THRESHOLD = 3
EXT_PUSH_BACKOFF_MAX_SEC = 3600.0

# Weather suppression. Hysteresis prevents flap around a single threshold.
WX_SUPPRESS_OFF_C = 16.0       # engage when current outdoor ≥ this
WX_SUPPRESS_ON_C = 14.0        # release when current outdoor <  this
WX_FORECAST_LOOKAHEAD_H = 6    # hours of forecast to consider
WX_FORECAST_MIN_C = 12.0       # if forecast min within window < this → never suppress
OVERSHOOT_LEARN_ALPHA = 0.3            # EWMA weight on each new observation
OVERSHOOT_PEAK_DROP_C = 0.1            # peak considered set once temp drops by this
OVERSHOOT_PEAK_TIMEOUT_SEC = 1200      # 20 min — accept whatever peak we have
OVERSHOOT_MAX_OFFSET_C = 1.5           # safety cap
CONTACT_DEBOUNCE_OPEN_SEC = 30          # ignore brief openings
CONTACT_REQUIRE_TEMP_DROP_C = 0.5       # only act if room actually cooling
CONTACT_REQUIRE_DROP_WINDOW_SEC = 600   # within 10 min of opening
CONTACT_MAX_CLOSE_SEC = 3600            # safety release
CONTACT_CLOSE_DEBOUNCE_SEC = 5          # avoid flutter on door close
PROFILE_CACHE_TTL_SEC = 1800        # refresh per-room W/K + tau every 30 min
PREHEAT_SAFETY_MARGIN = 1.15        # start 15% earlier than the model says
PREHEAT_LOOKAHEAD_MAX_MIN = 240     # don't preheat more than 4h ahead
PREHEAT_TELEMETRY_HOURS = 72        # window of temperature history to fit

DAY_KEYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _as_float(v, default: Optional[float] = None) -> Optional[float]:
    try:
        return float(v) if v is not None else default
    except (TypeError, ValueError):
        return default


def _as_bool(v, default: Optional[bool] = None) -> Optional[bool]:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("1", "true", "yes", "on", "enable", "enabled", "lock"):
            return True
        if s in ("0", "false", "no", "off", "disable", "disabled", "unlock"):
            return False
    return default


def _parse_hhmm(s: str) -> Optional[int]:
    try:
        hh, mm = str(s).split(":")
        return int(hh) * 60 + int(mm)
    except (ValueError, AttributeError):
        return None


def _device_state(dev: Any) -> Dict[str, Any]:
    """Extract state dict from either a dict-style or object-style device."""
    if isinstance(dev, dict):
        return dev.get("state") or {}
    return getattr(dev, "state", None) or {}


def _device_friendly_name(dev: Any, fallback: str) -> str:
    if isinstance(dev, dict):
        return dev.get("friendly_name") or dev.get("name") or fallback
    name = getattr(dev, "friendly_name", None) or getattr(dev, "name", None)
    if not name:
        service = getattr(dev, "service", None)
        if service is not None:
            fn_map = getattr(service, "friendly_names", None) or {}
            name = fn_map.get(fallback)
    return name or fallback


def _pick_temperature(state: Dict[str, Any]) -> Optional[float]:
    """
    Pull a temperature reading from a device's state, preferring the most
    'room-like' key. Works for thermostats, TRVs and bare temperature sensors.
    """
    for key in ("local_temperature", "current_temperature", "temperature"):
        v = state.get(key)
        f = _as_float(v)
        if f is not None and f != 0:   # filter out the init-zero we sometimes see
            return f
    return None

def _primary_sensor_height_m(room: Dict[str, Any]) -> Optional[float]:
    """
    Resolve the mounting height of the room's primary temperature sensor,
    in metres. Used by the stratification-correction logic.

    Lookup precedence (to handle every schema state cleanly):

      1. ``room.temperature_sensors`` — the canonical plural list (step 2).
         Walk it for the entry marked ``primary: true``; if none flagged,
         use the first entry. This is the only path that ever returns a
         non-None value after a manual-mode round-trip through _clean_room.

      2. No fallback to anything else — manual config without the plural
         list (legacy state) simply has no height info, so correction is
         a no-op. The user can add height by editing the room in the
         multi-sensor UI (step 3b).

    Returns None when:
      - the room has no sensor list (legacy single-only state),
      - the primary sensor has no ``height_m``,
      - the value is implausible (outside 0–5 m).
    """
    sensors = room.get("temperature_sensors")
    if not isinstance(sensors, list) or not sensors:
        return None
    primary = next((s for s in sensors if isinstance(s, dict) and s.get("primary")), None)
    if primary is None:
        primary = next((s for s in sensors if isinstance(s, dict)), None)
    if not primary:
        return None
    h = primary.get("height_m")
    try:
        h = float(h) if h is not None else None
    except (TypeError, ValueError):
        return None
    if h is None or h < 0.0 or h > STRATIFICATION_MAX_PLAUSIBLE_HEIGHT_M:
        return None
    return h

# Per-tick cache: IEEE -> (checked_at, last_report_age). Rooms sharing a sensor
# then cost one DuckDB query per tick rather than one each.
_freshness_cache: Dict[str, Tuple[float, Optional[float]]] = {}
_FRESHNESS_CACHE_TTL_SEC = 30.0  # well under tick interval; just a cheap dedupe


def _on_event_loop() -> bool:
    """Whether this thread is running the asyncio event loop.

    The freshness query is a DuckDB scan of `device_states`, and this module
    shares its event loop with the OpenZone audio engine, whose stream
    generators are plain loop tasks (open-zone.md §A.1: anything blocking the
    loop stops every generator with it, and the speakers drain their buffers).
    On 2026-08-10 this query took 10.5 s on the loop thread — telemetry.duckdb
    was 14 MB behind a 9.6 MB un-checkpointed WAL — and put all five speakers
    2.4-6.4 s out of sync, which cost the group four and a half minutes.

    The cache TTL is under the tick interval, so *every* tick used to miss and
    query. Callers on the loop now pre-warm off-thread (`prewarm_freshness`)
    and the miss path below refuses to query rather than blocking.
    """
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


def _query_freshness(ieee: str) -> Optional[float]:
    """The DuckDB half of `_last_temperature_ts`. Blocking — worker only."""
    try:
        age = _query_last_report_age(
            ieee,
            ["local_temperature", "current_temperature", "temperature"],
            FRESHNESS_LOOKBACK_HOURS,
        )
    except Exception as e:
        logger.debug(f"freshness query failed for {ieee}: {e}")
        return None
    return None if age is None else time.time() - age


def _freshness_ieees(circuits) -> set:
    """Every IEEE a tick's freshness checks can ask about: each room's external
    sensor, plus its TRVs — `_check_room_health` falls back to those whenever no
    external sensor is authoritative. Over-collecting is cheap (the batch is
    deduped and cached); under-collecting puts a query back on the loop."""
    out = set()
    for circuit in (circuits or []):
        for room in (circuit.get("rooms") or []):
            sensor = room.get("temperature_sensor_ieee")
            if sensor:
                out.add(sensor)
            for trv in (room.get("trvs") or []):
                ieee = trv.get("ieee") if isinstance(trv, dict) else None
                if ieee:
                    out.add(ieee)
    return out


async def prewarm_freshness(ieees) -> None:
    """Refresh the freshness cache for `ieees` on a worker thread.

    Every loop-thread consumer of `_last_temperature_ts` must call this first:
    it is what keeps the DuckDB scan off the event loop (see `_on_event_loop`).
    One `to_thread` hop for the whole batch — the queries are sequential inside
    it, which is fine at one per room and keeps a slow DB to a single hop.
    """
    if _query_last_report_age is None:
        return
    now = time.time()
    due = sorted({
        i for i in ieees if i
        and not (_freshness_cache.get(i)
                 and (now - _freshness_cache[i][0]) < _FRESHNESS_CACHE_TTL_SEC)
    })
    if not due:
        return

    def _batch() -> Dict[str, Optional[float]]:
        return {i: _query_freshness(i) for i in due}

    try:
        fetched = await asyncio.to_thread(_batch)
    except Exception as e:
        logger.debug(f"freshness prewarm failed: {e}")
        return
    stamped = time.time()
    for ieee, most_recent in fetched.items():
        _freshness_cache[ieee] = (stamped, most_recent)


# IEEE -> (checked_at, is_flatlined). Loop-side reads are served from here only.
_flatline_cache: Dict[str, Tuple[float, bool]] = {}


def _sensor_ieees(circuits) -> set:
    return {r.get("temperature_sensor_ieee")
            for c in (circuits or []) for r in (c.get("rooms") or [])
            if r.get("temperature_sensor_ieee")}


async def prewarm_flatline(ieees) -> None:
    """Refresh `_flatline_cache` off the loop, as `prewarm_freshness`."""
    if _query_distinct_values is None:
        return
    now = time.time()
    due = sorted({i for i in ieees if i and not (
        _flatline_cache.get(i) and now - _flatline_cache[i][0] < _FLATLINE_CACHE_TTL_SEC)})
    if not due:
        return

    def _batch() -> Dict[str, bool]:
        out = {}
        for i in due:
            try:
                n, distinct = _query_distinct_values(
                    i, ["local_temperature", "current_temperature", "temperature"],
                    FLATLINE_HOURS)
            except Exception as e:
                logger.debug(f"flatline query failed for {i}: {e}")
                continue
            out[i] = n >= FLATLINE_MIN_REPORTS and distinct <= 1
        return out

    try:
        fetched = await asyncio.to_thread(_batch)
    except Exception as e:
        logger.debug(f"flatline prewarm failed: {e}")
        return
    stamped = time.time()
    for ieee, flat in fetched.items():
        _flatline_cache[ieee] = (stamped, flat)


def _is_flatlined(ieee: str) -> bool:
    cached = _flatline_cache.get(ieee)
    return bool(cached and cached[1])


def _supports(dev: Any, setting: str) -> bool:
    """Whether a device takes the named setting. A device that can't say (a
    plain dict in a test, an older wrapper) is assumed to."""
    ask = getattr(dev, "supports_setting", None)
    if not callable(ask):
        return True
    try:
        return bool(ask(setting))
    except Exception as e:
        logger.debug(f"supports_setting({setting}) failed: {e}")
        return True


def _send_ok(resp: Any) -> bool:
    """The command sender reports failure as {"success": False}, never by raising."""
    if isinstance(resp, dict):
        return bool(resp.get("success", False))
    return resp is not False


def _send_error(resp: Any) -> str:
    return (resp.get("error") if isinstance(resp, dict) else None) or "no response"


def circuits_for_mode(heating_cfg: dict) -> list:
    """The circuits the active config_mode owns: floor_plan reads
    heating.controller.circuits, manual reads heating.circuits — never the other."""
    heating_cfg = heating_cfg or {}
    ctrl = heating_cfg.get("controller") or {}
    if (ctrl.get("config_mode") or "manual") == "floor_plan":
        return ctrl.get("circuits") or []
    return heating_cfg.get("circuits") or []

# Look back beyond the threshold so a sensor reporting every 20 min is not
# flagged just because nothing landed in the last 15.
FRESHNESS_LOOKBACK_HOURS = 6

# Stale-sensor fallback warnings repeat every tick — rate-limit per sensor.
_stale_warned: Dict[str, float] = {}
_STALE_WARN_INTERVAL_SEC = 3600.0

# Tracked separately so neither warning suppresses the other.
_push_stale_warned: Dict[str, float] = {}


def _room_freshness_threshold_sec(room: dict) -> float:
    """Per-room freshness threshold, falling back to the global default."""
    threshold_min = _as_float(room.get("freshness_threshold_minutes"))
    return float(threshold_min * 60) if threshold_min and threshold_min > 0 \
        else float(DEFAULT_FRESHNESS_THRESHOLD_SEC)


# Stale = this many reports missed, plus grace (heating-controller.md, "Per-device freshness").
STALE_MISSED_REPORTS = 2
STALE_GRACE_SEC = 5 * 60

# () -> {ieee: settings saved from the device modal}; set by the controller.
_device_settings_getter: Optional[Callable[[], dict]] = None


def _requested_report_max(ieee: str) -> Optional[float]:
    if _device_settings_getter is None:
        return None
    try:
        saved = (_device_settings_getter() or {}).get(ieee) or {}
        return _as_float((saved.get("updates") or {}).get("reporting_max"))
    except Exception:
        return None


def _device_freshness(room: dict, dev: Any, ieee: str) -> Dict[str, Any]:
    """The staleness rule for one device's temperature in this room:
    {threshold_sec, interval_sec, source, change_only}. A room override wins;
    else the device's own report cadence, never below the default."""
    override = _as_float(room.get("freshness_threshold_minutes"))
    if override and override > 0:
        return {"threshold_sec": override * 60.0, "interval_sec": None,
                "source": "room", "change_only": False}
    cad: Dict[str, Any] = {}
    if dev is not None:
        try:
            from modules.device_profiles import report_cadence
            cad = report_cadence(dev, "temperature", _requested_report_max(ieee))
            if cad.get("unread"):
                from modules import zmm_settings
                zmm_settings.request_read(dev, cad["unread"])
        except Exception as e:
            logger.debug(f"report cadence for {ieee} unavailable: {e}")
            cad = {}
    if cad.get("change_only"):
        # Silent while steady is normal: only no report in the lookback is stale.
        return {"threshold_sec": FRESHNESS_LOOKBACK_HOURS * 3600.0, "interval_sec": None,
                "source": "change_only", "change_only": True}
    interval = cad.get("interval_sec")
    if interval:
        return {"threshold_sec": max(STALE_MISSED_REPORTS * interval + STALE_GRACE_SEC,
                                      float(DEFAULT_FRESHNESS_THRESHOLD_SEC)),
                "interval_sec": float(interval), "source": cad.get("source"),
                "change_only": False}
    return {"threshold_sec": float(DEFAULT_FRESHNESS_THRESHOLD_SEC), "interval_sec": None,
            "source": "default", "change_only": False}


def _stale_text(what: str, age: float, fr: Dict[str, Any]) -> str:
    """Why a device counts as stale, and what to check."""
    age_min = int(age / 60)
    interval = fr.get("interval_sec")
    if interval:
        missed = int(age // interval)
        return (f"{what} last reported {age_min} min ago; it should report every "
                f"{int(interval / 60)} min, so {missed} reports are missed "
                f"— check its battery and signal")
    return f"{what} last reported {age_min} min ago (threshold {int(fr['threshold_sec'] / 60)} min)"


def _last_temperature_ts(ieee: str) -> Optional[float]:
    """
    Return the unix timestamp of the most recent temperature report for this
    IEEE in DuckDB, or None if no row exists or the query layer isn't loaded.

    Looks at the three temperature attribute names devices commonly use,
    matching the keys _pick_temperature considers — fresh if *any* is recent.

    The age is computed inside DuckDB and converted to an epoch here, rather
    than interpreting the stored naive `ts` with .timestamp(): DuckDB's
    session timezone (typically UTC) differs from Python's local time, and
    mixing the two skewed every report's age by the UTC↔local offset,
    flagging actively-reporting sensors as stale.

    **Never queries from the event-loop thread** (`_on_event_loop`). A caller
    on the loop is served the cache, which `prewarm_freshness` is responsible
    for having filled; an expired entry is preferred over blocking, because
    the freshness *of the freshness reading* is measured against a threshold
    in minutes and one tick of slack cannot change a verdict.
    """
    if _query_last_report_age is None:
        return None
    cached = _freshness_cache.get(ieee)
    now = time.time()
    if cached and (now - cached[0]) < _FRESHNESS_CACHE_TTL_SEC:
        return cached[1]
    if _on_event_loop():
        if cached is None:
            logger.debug(f"freshness for {ieee} not pre-warmed — "
                         f"reporting unknown rather than blocking the loop")
            return None
        return cached[1]

    most_recent = _query_freshness(ieee)
    _freshness_cache[ieee] = (now, most_recent)
    return most_recent


def _valve_report_ts(dev: Any, ieee: str) -> Optional[float]:
    """When a valve last reported a temperature: the device's own note, so a
    database fault can't make every valve look dead. The database answers only
    until the valve reports after a restart."""
    noted = (dev.get("temperature_reported_at") if isinstance(dev, dict)
             else getattr(dev, "temperature_reported_at", None))
    return noted or _last_temperature_ts(ieee)


def _valve_freshness(room: dict, dev: Any, ieee: str) -> Dict[str, Any]:
    """`_device_freshness`, but an unknown cadence gets the full lookback: the
    15-min default would drop a healthy valve that reports less often, and its
    room would lose heating."""
    fr = _device_freshness(room, dev, ieee)
    if fr["source"] == "default":
        fr = {**fr, "threshold_sec": FRESHNESS_LOOKBACK_HOURS * 3600.0}
    return fr


def _valve_is_stale(room: dict, dev: Any, ieee: str) -> bool:
    """Whether a valve's cached reading is too old to steer the room. No report
    on record counts as old, unless there is no database layer to ask."""
    last_ts = _valve_report_ts(dev, ieee)
    if last_ts is None:
        return _query_last_report_age is not None
    return time.time() - last_ts > _valve_freshness(room, dev, ieee)["threshold_sec"]


def _check_room_health(room: dict, devices: Dict[str, Any],
                       decision: "RoomDecision",
                       sensor_present_in_devices: bool,
                       sensor_raw: Dict[str, Any]) -> Dict[str, Any]:
    """
    Decide whether the data feeding this room's classification is trustworthy.

    Severity:
        ok       — every configured device is in the snapshot and reporting fresh
        warning  — data is usable but a device's config needs attention
        critical — any failure: device missing, no temp keys, or stale per DuckDB

    Staleness is judged per device against its own report cadence
    (`_device_freshness`). Returns {"level", "reasons", "warnings",
    "stale_devices": [{ieee, age_sec, threshold_sec}], "threshold_minutes"}
    so the frontend can both badge and explain.
    """
    reasons: List[str] = []
    warnings: List[str] = []
    stale: List[Dict[str, Any]] = []
    threshold_sec = _room_freshness_threshold_sec(room)
    now = time.time()

    sensor_ieee = room.get("temperature_sensor_ieee")
    ext_mode = room.get("external_temp_mode", "off")

    if sensor_ieee and ext_mode != "off":
        fr = _device_freshness(room, devices.get(sensor_ieee), sensor_ieee)
        threshold_sec = fr["threshold_sec"]
        if fr["change_only"]:
            warnings.append(
                f"Sensor {sensor_ieee} reports temperature only when it changes, "
                f"so heating can't tell a steady room from a dead sensor until "
                f"{FRESHNESS_LOOKBACK_HOURS}h pass — set its temperature reporting "
                f"mode to include an interval"
            )
        if not sensor_present_in_devices:
            reasons.append(
                f"Sensor {sensor_ieee} not on the network "
                f"— check pairing"
            )
        elif not sensor_raw:
            reasons.append(
                f"Sensor {sensor_ieee} reports no temperature attributes"
            )
        else:
            last_ts = _last_temperature_ts(sensor_ieee)
            if last_ts is None:
                reasons.append(
                    f"Sensor {sensor_ieee} has no temperature reports in the "
                    f"last {FRESHNESS_LOOKBACK_HOURS}h — check the sensor"
                )
            else:
                age = now - last_ts
                if age > fr["threshold_sec"]:
                    reasons.append(_stale_text(f"Sensor {sensor_ieee}", age, fr))
                    stale.append({"ieee": sensor_ieee, "age_sec": int(age),
                                  "threshold_sec": int(fr["threshold_sec"]),
                                  "kind": "sensor"})
            if _is_flatlined(sensor_ieee):
                reasons.append(
                    f"Sensor {sensor_ieee} has reported one unchanging value "
                    f"for {FLATLINE_HOURS}h — likely stuck"
                )

    # With temp_source == "external" the TRV's own local_temperature drives no
    # decision, so its freshness is not a health signal for this room.
    using_external = (decision.temp_source == "external")

    for t in (room.get("trvs") or []):
        ieee = t.get("ieee") if isinstance(t, dict) else None
        if not ieee:
            continue
        dev = devices.get(ieee)
        if dev is None:
            reasons.append(f"TRV {ieee} not on the network")
            continue
        # State already extracted by caller into decision.trvs — find it
        trv_dec = next((x for x in decision.trvs if x.get("ieee") == ieee), None)
        if not trv_dec or not trv_dec.get("online"):
            reasons.append(f"TRV {ieee} offline")
            continue
        if trv_dec.get("current_temp") is None:
            # No reading at all — distinct from "stale", and a genuine failure
            # even when an external sensor is present.
            reasons.append(f"TRV {ieee} reports no temperature")
            continue

        # Skipped when the external sensor is authoritative (see above).
        if not using_external:
            last_ts = _valve_report_ts(dev, ieee)
            if last_ts is None:
                if _query_last_report_age is not None:
                    reasons.append(
                        f"TRV {ieee} has no temperature reports in the last "
                        f"{FRESHNESS_LOOKBACK_HOURS}h — check its battery and signal")
            else:
                age = now - last_ts
                fr = _valve_freshness(room, dev, ieee)
                if age > fr["threshold_sec"]:
                    reasons.append(_stale_text(f"TRV {ieee} temperature", age, fr))
                    stale.append({"ieee": ieee, "age_sec": int(age),
                                  "threshold_sec": int(fr["threshold_sec"]), "kind": "trv"})

        if trv_dec.get("valve_alarm"):
            reasons.append(f"TRV {trv_dec.get('name') or ieee}: valve alarm (stuck/seized)")
        # A setpoint is still accepted in both states, so nothing else shows it.
        if trv_dec.get("uncalibrated"):
            reasons.append(f"TRV {trv_dec.get('name') or ieee} reports it is not calibrated — "
                           f"it can't position its valve; run calibration")
        if trv_dec.get("switched_off"):
            reasons.append(f"TRV {trv_dec.get('name') or ieee} is switched off — "
                           f"it will not open for a setpoint")

    # No data source at all.
    if decision.temp_source == "none":
        reasons.append("No temperature data available — room cannot be controlled")

    return {
        "level": "critical" if reasons else ("warning" if warnings else "ok"),
        "reasons": reasons,
        "warnings": warnings,
        "stale_devices": stale,
        "threshold_minutes": int(threshold_sec / 60),
    }


class RoomDecision:
    """Per-tick analysis of a single room."""

    __slots__ = (
        "room_id", "name", "target_temp", "current_temp", "temp_source",
        "status", "calling_for_heat", "trvs", "sensor_ieee", "sensor_online",
        "sensor_stale", "health", "preheat", "overshoot", "contact",
        "current_temp_raw", "sensor_height_m", "stratification_offset_c",
    )

    def __init__(self, room_id: str, name: str):
        self.room_id = room_id
        self.name = name
        self.target_temp: Optional[float] = None
        self.current_temp: Optional[float] = None
        self.current_temp_raw: Optional[float] = None       # what the sensor actually said
        self.sensor_height_m: Optional[float] = None        # mount height used for correction
        self.stratification_offset_c: float = 0.0           # what we added to raw to get current_temp
        self.temp_source: str = "none"
        self.sensor_ieee: Optional[str] = None
        self.sensor_online: Optional[bool] = None
        self.sensor_stale: bool = False   # reading exists but is too old to steer on
        self.status: str = "unknown"
        self.calling_for_heat: bool = False
        self.trvs: List[Dict] = []
        self.health: Dict[str, Any] = {"level": "ok", "reasons": [],
                                       "stale_devices": [], "threshold_minutes": 15}
        self.preheat: Optional[Dict[str, Any]] = None
        self.overshoot: Optional[Dict[str, Any]] = None
        self.contact: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict:
        return {
            "room_id": self.room_id,
            "name": self.name,
            "target_temp": self.target_temp,
            "current_temp": self.current_temp,
            "temp_source": self.temp_source,
            "sensor_ieee": self.sensor_ieee,
            "sensor_online": self.sensor_online,
            "sensor_stale": self.sensor_stale,
            "status": self.status,
            "calling_for_heat": self.calling_for_heat,
            "trvs": self.trvs,
            "health": self.health,
            "preheat": self.preheat,
            "overshoot": self.overshoot,
            "contact": self.contact,
            "current_temp_raw": self.current_temp_raw,
            "sensor_height_m": self.sensor_height_m,
            "stratification_offset_c": self.stratification_offset_c,
        }


class HeatingController:
    """Active control of multi-zone heating with TRV coordination."""

    def __init__(self, config: dict, device_getter: Callable,
                 command_sender: Callable, comfort_defaults: Optional[dict] = None,
                 weather_service: Any = None,
                 anomaly_getter: Optional[Callable] = None,
                 telemetry_query: Optional[Callable] = None,
                 device_settings_getter: Optional[Callable[[], dict]] = None):
        """
        Args:
            config: heating config block (will read 'circuits' and 'enabled')
            device_getter: callable returning {ieee: device}
            command_sender: async callable (ieee, command, value) -> coroutine
            comfort_defaults: optional defaults for night_setback, min_temp, etc.
            weather_service: WeatherService for outdoor-aware suppression
        """
        config = config or {}
        controller_cfg = config.get("controller") or {}
        self.enabled = bool(config.get("enabled", False)) and \
                       bool(controller_cfg.get("enabled", False))
        self.dry_run = bool(controller_cfg.get("dry_run", False))

        self._get_devices = device_getter
        if device_settings_getter is not None:
            global _device_settings_getter
            _device_settings_getter = device_settings_getter
        # Raw sender; every caller goes through _throttled_send for the radio
        # lock and the resilience gate.
        self._send_command = command_sender
        self._weather = weather_service
        self._anomaly_getter = anomaly_getter
        self._telemetry_query = telemetry_query
        self._insulation = str(
            (config.get("property") or {}).get("insulation", "partial")
        )
        # room_id -> {w_per_k, tau_seconds, radiator_watts, expires_at}
        self._room_profile_cache: Dict[str, Dict[str, Any]] = {}

        defaults = comfort_defaults or {}
        self._default_target = _as_float(defaults.get("target_temp"), 21.0)
        self._default_setback = _as_float(defaults.get("night_setback"), 17.0)
        self._default_min = _as_float(defaults.get("min_temp"), 16.0)

        # Weather-suppression config (per-circuit override read in _clean_circuits)
        wx_cfg = controller_cfg.get("weather_suppression") or {}

        self._wx_enabled = bool(wx_cfg.get("enabled", False))
        self._wx_off_c = _as_float(wx_cfg.get("off_threshold_c"), WX_SUPPRESS_OFF_C)
        self._wx_on_c = _as_float(wx_cfg.get("on_threshold_c"), WX_SUPPRESS_ON_C)
        self._wx_lookahead_h = int(_as_float(
            wx_cfg.get("forecast_lookahead_hours"), WX_FORECAST_LOOKAHEAD_H
        ))
        self._wx_forecast_min_c = _as_float(
            wx_cfg.get("forecast_min_c"), WX_FORECAST_MIN_C
        )
        oh_cfg = controller_cfg.get("operating_hours") or {}
        self._oh_enabled = bool(oh_cfg.get("enabled", False))
        wk = oh_cfg.get("weekday") or {}
        we = oh_cfg.get("weekend") or {}
        self._oh_weekday_start = str(wk.get("day_start", "07:00"))
        self._oh_weekday_end = str(wk.get("day_end", "22:00"))
        self._oh_weekend_start = str(we.get("day_start", "08:00"))
        self._oh_weekend_end = str(we.get("day_end", "23:00"))
        self._oh_setback_offset = _as_float(
            oh_cfg.get("night_setback_offset_c"), -3.0
        )
        action = str(oh_cfg.get("out_of_hours_action", "setback")).lower()
        self._oh_action = action if action in ("setback", "off", "min_only") else "setback"

        self.circuits = self._clean_circuits(circuits_for_mode(config))

        # Last-command tracking for cooldown / change detection
        self._last_command: Dict[str, Tuple[str, Any, float]] = {}
        # Last external-temp push tracking:  trv_ieee -> (last_pushed_c, ts)
        self._last_ext_push: Dict[str, Tuple[float, float]] = {}
        # Last push *attempt* (advances on failure too, unlike _last_ext_push)
        self._ext_push_attempt: Dict[str, float] = {}
        # Last decision snapshot (for dashboard/API)
        self._last_decision: Dict[str, Any] = {}
        self._last_decision_ts: float = 0
        # Applied-on-start flags so we don't spam configuration writes every tick
        self._trv_config_applied: set = set()
        # Sticky weather-suppression state per circuit_id
        self._weather_suppressed: Dict[str, bool] = {}
        # room_id -> {learned_offset_c, phase, watch_started_ts, watch_target,
        #              peak_temp, samples, last_observed_overshoot}
        self._overshoot: Dict[str, Dict[str, Any]] = self._load_overshoot()
        self._overshoot_dirty = False
        # room_id -> latched heat demand (see COLD_BAND)
        self._heat_latch: Dict[str, bool] = {}
        # receiver ieee -> a heat call was seen confirmed since it was sent
        self._receiver_confirmed: Dict[str, bool] = {}
        # room_id -> {since, temp0, gave_up}: a solar suppression on probation
        self._solar_hold: Dict[str, Dict[str, Any]] = {}

        # room_id -> {state, sensors_open, opened_ts, opened_temp, activated_ts,
        #              last_closed_ts, observed_drop_c}
        self._contact: Dict[str, Dict[str, Any]] = {}

        self._task: Optional[asyncio.Task] = None
        self._ext_push_task: Optional[asyncio.Task] = None

        self._radio_write_lock = asyncio.Lock()
        self._last_radio_write_ts = 0.0
        self._min_write_gap = 0.5
        self._config_lock = asyncio.Lock()

        if self.enabled:
            mode = "DRY-RUN" if self.dry_run else "LIVE"
            n_rooms = sum(len(c["rooms"]) for c in self.circuits)
            n_trvs = sum(len(r["trvs"]) for c in self.circuits for r in c["rooms"])
            n_sensors = sum(
                1 for c in self.circuits for r in c["rooms"]
                if r.get("temperature_sensor_ieee")
            )
            n_push = sum(
                1 for c in self.circuits for r in c["rooms"]
                if r.get("external_temp_mode") == "push"
            )
            logger.info(
                f"Heating Controller [{mode}]: "
                f"{len(self.circuits)} circuits, {n_rooms} rooms, {n_trvs} TRVs, "
                f"{n_sensors} room sensors, {n_push} rooms pushing ext-temp"
            )
        elif config.get("circuits"):
            logger.info("Heating Controller defined but not enabled (set heating.controller.enabled: true)")

    async def apply_config(self, new_config: dict,
                           reason: str = "user-edit") -> Dict[str, Any]:
        """
        Re-derive enabled / dry_run / circuits from new_config in place,
        without restarting the controller. Operational state is preserved:
        - _last_command (idempotent gate stays warm)
        - _last_ext_push / _ext_push_attempt (TRV external-temp push
          throttle and failure-backoff bookkeeping)
        - _trv_config_applied (don't re-push window/child-lock/valve config
          to TRVs that were already configured in this session)
        - _last_decision (panel keeps showing the last tick until a new one
          fires; replaced by the immediate post-reload tick below)

        Returns a dict describing what changed:
            {
                "applied": True,
                "diff": {
                    "rooms_added":   [{"circuit_id", "room_id", "name"}],
                    "rooms_removed": [{"circuit_id", "room_id", "name"}],
                    "rooms_changed": [{"circuit_id", "room_id", "name",
                                       "fields": ["target_temp", ...],
                                       "before": {...}, "after": {...}}],
                    "circuits_added":   [{"id", "name"}],
                    "circuits_removed": [{"id", "name"}],
                    "controller_changes": ["enabled", "dry_run"],
                },
                "restart_required_fields": [],   # reserved for future use
                "tick_triggered": bool,
            }

        The diff is the audit trail — both the user-facing toast and the
        log line are built from it, so they're guaranteed to match.
        """
        async with self._config_lock:
            new_config = new_config or {}

            # Diagnostic: log the raw incoming structure, one line per room.
            try:
                incoming_circuits = new_config.get("circuits") or []
                logger.debug(
                    f"[apply_config] entry: reason={reason} "
                    f"top_keys={list(new_config.keys())} "
                    f"enabled_top={new_config.get('enabled')} "
                    f"enabled_ctrl={(new_config.get('controller') or {}).get('enabled')} "
                    f"circuit_count={len(incoming_circuits)}"
                )
                for ci, c in enumerate(incoming_circuits):
                    if not isinstance(c, dict):
                        continue
                    for ri, r in enumerate(c.get("rooms") or []):
                        if not isinstance(r, dict):
                            continue
                        logger.debug(
                            f"[apply_config] incoming room "
                            f"circuit[{ci}].id={c.get('id')} "
                            f"room[{ri}].id={r.get('id')} "
                            f"name={r.get('name')!r} "
                            f"target_temp={r.get('target_temp')!r}"
                        )
            except Exception as diag_err:
                logger.warning(f"[apply_config] entry-diag failed: {diag_err}")

            controller_cfg = new_config.get("controller") or {}
            new_enabled = bool(new_config.get("enabled", False)) and \
                          bool(controller_cfg.get("enabled", False))
            new_dry_run = bool(controller_cfg.get("dry_run", False))
            new_wx_cfg = controller_cfg.get("weather_suppression") or {}
            new_wx_enabled = bool(new_wx_cfg.get("enabled", self._wx_enabled))
            new_wx_off_c = _as_float(new_wx_cfg.get("off_threshold_c"), self._wx_off_c)
            new_wx_on_c = _as_float(new_wx_cfg.get("on_threshold_c"), self._wx_on_c)
            new_wx_lookahead_h = int(_as_float(
                new_wx_cfg.get("forecast_lookahead_hours"), self._wx_lookahead_h
            ))
            new_wx_forecast_min_c = _as_float(
                new_wx_cfg.get("forecast_min_c"), self._wx_forecast_min_c
            )
            new_oh_cfg = controller_cfg.get("operating_hours") or {}
            new_oh_enabled = bool(new_oh_cfg.get("enabled", self._oh_enabled))
            new_wk = new_oh_cfg.get("weekday") or {}
            new_we = new_oh_cfg.get("weekend") or {}
            new_oh_weekday_start = str(new_wk.get("day_start", self._oh_weekday_start))
            new_oh_weekday_end = str(new_wk.get("day_end", self._oh_weekday_end))
            new_oh_weekend_start = str(new_we.get("day_start", self._oh_weekend_start))
            new_oh_weekend_end = str(new_we.get("day_end", self._oh_weekend_end))
            new_oh_setback_offset = _as_float(
                new_oh_cfg.get("night_setback_offset_c"), self._oh_setback_offset
            )
            new_action_raw = str(
                new_oh_cfg.get("out_of_hours_action", self._oh_action)
            ).lower()
            new_oh_action = new_action_raw if new_action_raw in (
                "setback", "off", "min_only"
            ) else self._oh_action
            new_circuits = self._clean_circuits(circuits_for_mode(new_config))

            # Diagnostic: what _clean_circuits produced.
            try:
                logger.debug(
                    f"[apply_config] post-parse: new_enabled={new_enabled} "
                    f"(was {self.enabled}) new_dry_run={new_dry_run} "
                    f"clean_circuit_count={len(new_circuits)}"
                )
                for ci, c in enumerate(new_circuits):
                    for ri, r in enumerate(c.get("rooms") or []):
                        logger.debug(
                            f"[apply_config] cleaned room "
                            f"circuit[{ci}].id={c.get('id')} "
                            f"room[{ri}].id={r.get('id')} "
                            f"target_temp={r.get('target_temp')!r}"
                        )
            except Exception as diag_err:
                logger.warning(f"[apply_config] post-parse-diag failed: {diag_err}")

            # The room's external-temp mode is part of what a TRV is configured
            # with (its sensor mode), so it is part of the signature.
            def _sigs(circuits):
                return {t["ieee"]: f"{self._trv_signature(t)}|{r.get('external_temp_mode')}"
                        for c in circuits for r in c["rooms"] for t in r["trvs"]}
            old_trv_sigs = _sigs(self.circuits)
            diff = self._diff_config(
                old_circuits=self.circuits,
                new_circuits=new_circuits,
                old_enabled=self.enabled,
                new_enabled=new_enabled,
                old_dry_run=self.dry_run,
                new_dry_run=new_dry_run,
            )

            # Leaving live control: a receiver we left calling is held on
            # indefinitely (Hive hold 0xFFFF), so stand it down first.
            if self.enabled and not self.dry_run and (not new_enabled or new_dry_run):
                await self._stand_down_receivers(reason)

            # Atomic swap under the config lock, so no tick is mid-flight.
            self.circuits = new_circuits
            self.enabled = new_enabled
            if new_dry_run != self.dry_run:
                self._reset_command_cache()
            self.dry_run = new_dry_run
            self._wx_enabled = new_wx_enabled
            self._wx_off_c = new_wx_off_c
            self._wx_on_c = new_wx_on_c
            self._wx_lookahead_h = new_wx_lookahead_h
            self._wx_forecast_min_c = new_wx_forecast_min_c
            self._oh_enabled = new_oh_enabled
            self._oh_weekday_start = new_oh_weekday_start
            self._oh_weekday_end = new_oh_weekday_end
            self._oh_weekend_start = new_oh_weekend_start
            self._oh_weekend_end = new_oh_weekend_end
            self._oh_setback_offset = new_oh_setback_offset
            self._oh_action = new_oh_action
            valid_circuit_ids = {c["id"] for c in new_circuits}
            valid_room_ids = {
                r["id"]
                for c in new_circuits
                for r in (c.get("rooms") or [])
            }
            self._overshoot = {
                k: v for k, v in self._overshoot.items()
                if k in valid_room_ids
            }
            self._contact = {
                k: v for k, v in self._contact.items()
                if k in valid_room_ids
            }
            self._weather_suppressed = {
                k: v for k, v in self._weather_suppressed.items()
                if k in valid_circuit_ids
            }

            # Diagnostic: confirm the swap landed.
            try:
                logger.debug(
                    f"[apply_config] post-swap: self.enabled={self.enabled} "
                    f"self.circuits.id={id(self.circuits)} "
                    f"len={len(self.circuits)}"
                )
                for ci, c in enumerate(self.circuits):
                    for ri, r in enumerate(c.get("rooms") or []):
                        logger.debug(
                            f"[apply_config] live-state room "
                            f"circuit[{ci}].id={c.get('id')} "
                            f"room[{ri}].id={r.get('id')} "
                            f"target_temp={r.get('target_temp')!r}"
                        )
            except Exception as diag_err:
                logger.warning(f"[apply_config] post-swap-diag failed: {diag_err}")

            # Drop entries for IEEEs no longer in config, or the idempotent gate
            # could suppress a legitimate command if one is re-added later.
            valid_ieees = set()
            for c in new_circuits:
                if c.get("receiver_ieee"):
                    valid_ieees.add(c["receiver_ieee"])
                    valid_ieees.add(f"{c['receiver_ieee']}:setpoint")
                for r in c.get("rooms") or []:
                    for t in r.get("trvs") or []:
                        if isinstance(t, dict) and t.get("ieee"):
                            valid_ieees.add(t["ieee"])
            stale = [k for k in self._last_command if k not in valid_ieees]
            for k in stale:
                del self._last_command[k]

            # Re-apply persistent settings to a TRV whose flags changed, and to
            # a removed one if it returns.
            new_trv_sigs = _sigs(new_circuits)
            self._trv_config_applied = {
                i for i in self._trv_config_applied
                if i in new_trv_sigs and old_trv_sigs.get(i) == new_trv_sigs[i]}

        # Audit-trail log — shows exactly what changed and why.
        if diff.get("any_changes"):
            logger.info(
                f"Heating Controller config reloaded ({reason}): "
                f"{diff['summary']}"
            )
        else:
            logger.info(
                f"Heating Controller config reloaded ({reason}): no changes"
            )

        # The loop only runs while enabled; it ticks on start, so a fresh
        # start needs no separate tick.
        started = False
        if self.enabled and self._task is None:
            self.start(initial_delay=0)
            started = True
        elif not self.enabled and self._task is not None:
            self.stop()

        # Immediate tick so the UI reflects the new config within seconds.
        # Outside the config lock so the tick can take it.
        tick_triggered = started
        if self.enabled and not started and diff.get("any_changes"):
            try:
                asyncio.create_task(self._tick())
                asyncio.create_task(self._apply_all_trv_config())
                tick_triggered = True
            except Exception as e:
                logger.warning(f"post-reload tick scheduling failed: {e}")

        return {
            "applied": True,
            "diff": diff,
            "restart_required_fields": [],
            "tick_triggered": tick_triggered,
        }

    def _diff_config(self, old_circuits: List[Dict], new_circuits: List[Dict],
                     old_enabled: bool, new_enabled: bool,
                     old_dry_run: bool, new_dry_run: bool) -> Dict[str, Any]:
        """
        Compute a structured diff between old and new config. Used both for
        the audit-trail log line and the response payload that the
        frontend turns into a toast.
        """
        # Index circuits and rooms by id for fast lookup
        old_circ_by_id = {c["id"]: c for c in old_circuits}
        new_circ_by_id = {c["id"]: c for c in new_circuits}

        # Add any new user-editable room field here so the diff picks it up.
        ROOM_FIELDS = (
            "name", "target_temp", "night_setback", "min_temp",
            "temperature_sensor_ieee", "external_temp_mode",
            "external_temp_push_interval_sec",
            "freshness_threshold_minutes",
        )

        circuits_added = [
            {"id": c["id"], "name": c["name"]}
            for c in new_circuits if c["id"] not in old_circ_by_id
        ]
        circuits_removed = [
            {"id": c["id"], "name": c["name"]}
            for c in old_circuits if c["id"] not in new_circ_by_id
        ]

        rooms_added: List[Dict] = []
        rooms_removed: List[Dict] = []
        rooms_changed: List[Dict] = []

        # Walk new circuits — pick up adds and changes
        for nc in new_circuits:
            oc = old_circ_by_id.get(nc["id"])
            new_rooms_by_id = {r["id"]: r for r in nc.get("rooms") or []}
            old_rooms_by_id = {r["id"]: r for r in (oc.get("rooms") if oc else [])}

            for rid, nr in new_rooms_by_id.items():
                or_ = old_rooms_by_id.get(rid)
                if or_ is None:
                    rooms_added.append({
                        "circuit_id": nc["id"], "room_id": rid,
                        "name": nr.get("name", rid),
                    })
                    continue
                changed_fields = [
                    f for f in ROOM_FIELDS
                    if or_.get(f) != nr.get(f)
                ]
                # TRV list — compare as set of (ieee + sorted feature flags)
                or_trvs = sorted(
                    [self._trv_signature(t) for t in (or_.get("trvs") or [])]
                )
                nr_trvs = sorted(
                    [self._trv_signature(t) for t in (nr.get("trvs") or [])]
                )
                if or_trvs != nr_trvs:
                    changed_fields.append("trvs")
                # Schedule — compare full structure
                if (or_.get("schedule") or []) != (nr.get("schedule") or []):
                    changed_fields.append("schedule")
                if changed_fields:
                    rooms_changed.append({
                        "circuit_id": nc["id"],
                        "room_id": rid,
                        "name": nr.get("name", rid),
                        "fields": changed_fields,
                        "before": {f: or_.get(f) for f in changed_fields if f in ROOM_FIELDS},
                        "after": {f: nr.get(f) for f in changed_fields if f in ROOM_FIELDS},
                    })

            # Removed rooms in this circuit
            for rid, or_ in old_rooms_by_id.items():
                if rid not in new_rooms_by_id:
                    rooms_removed.append({
                        "circuit_id": nc["id"], "room_id": rid,
                        "name": or_.get("name", rid),
                    })

        # Rooms in fully-removed circuits
        for oc in old_circuits:
            if oc["id"] not in new_circ_by_id:
                for r in oc.get("rooms") or []:
                    rooms_removed.append({
                        "circuit_id": oc["id"], "room_id": r["id"],
                        "name": r.get("name", r["id"]),
                    })

        controller_changes = []
        if old_enabled != new_enabled:
            controller_changes.append(
                f"enabled: {old_enabled} → {new_enabled}"
            )
        if old_dry_run != new_dry_run:
            controller_changes.append(
                f"dry_run: {old_dry_run} → {new_dry_run}"
            )

        any_changes = bool(
            circuits_added or circuits_removed
            or rooms_added or rooms_removed or rooms_changed
            or controller_changes
        )

        # Human-readable one-line summary for the log
        parts: List[str] = []
        if controller_changes:
            parts.append("controller " + ", ".join(controller_changes))
        if circuits_added:
            parts.append(f"circuits added: {len(circuits_added)}")
        if circuits_removed:
            parts.append(f"circuits removed: {len(circuits_removed)}")
        if rooms_added:
            parts.append(f"rooms added: {len(rooms_added)}")
        if rooms_removed:
            parts.append(f"rooms removed: {len(rooms_removed)}")
        if rooms_changed:
            # Inline the most-common change (target_temp) for readability
            target_changes = [
                f"{r['name']} {r['before'].get('target_temp')} → "
                f"{r['after'].get('target_temp')}°C"
                for r in rooms_changed
                if "target_temp" in r["fields"]
            ]
            if target_changes:
                parts.append("targets: " + "; ".join(target_changes))
            other_count = sum(
                1 for r in rooms_changed if "target_temp" not in r["fields"]
            )
            if other_count:
                parts.append(f"{other_count} other room change(s)")

        return {
            "any_changes": any_changes,
            "summary": "; ".join(parts) if parts else "no changes",
            "circuits_added": circuits_added,
            "circuits_removed": circuits_removed,
            "rooms_added": rooms_added,
            "rooms_removed": rooms_removed,
            "rooms_changed": rooms_changed,
            "controller_changes": controller_changes,
        }

    @staticmethod
    def _trv_signature(t: Any) -> str:
        """Stable string for TRV equality comparison in the diff."""
        if not isinstance(t, dict):
            return str(t)
        ieee = t.get("ieee", "")
        flags = sorted(
            f"{k}={v}" for k, v in t.items()
            if k != "ieee" and v is not None
        )
        return f"{ieee}|{'|'.join(flags)}"

    def _clean_circuits(self, circuits: list) -> List[Dict]:
        if not isinstance(circuits, list):
            return []
        out = []
        for c in circuits:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            cid = str(c.get("id") or c["name"]).lower().replace(" ", "_")
            rooms = self._clean_rooms(c.get("rooms") or [])
            cleaned = {
                "id": cid,
                "name": str(c["name"]),
                "receiver_ieee": str(c.get("receiver_ieee") or "").strip() or None,
                "receiver_command": str(c.get("receiver_command", "switch")).lower(),
                "receiver_endpoint": c.get("receiver_endpoint"),
                "rooms": rooms,
                "weather_suppression": _as_bool(c.get("weather_suppression"), None),
                "operating_hours": _as_bool(c.get("operating_hours"), None),
            }
            # Only carry when set, so the call-site .get() defaults still apply.
            call_sp = _as_float(c.get("receiver_call_setpoint"))
            if call_sp is not None:
                cleaned["receiver_call_setpoint"] = call_sp
            idle_sp = _as_float(c.get("receiver_idle_setpoint"))
            if idle_sp is not None:
                cleaned["receiver_idle_setpoint"] = idle_sp
            out.append(cleaned)
        return out

    def _config_floor_plan(self) -> Optional[Dict[str, Any]]:
        """The saved floor plan, for thermal_profile's plan-aware heat-loss path."""
        from modules.floor_plan_store import load_plan
        return load_plan()

    def _clean_rooms(self, rooms: list) -> List[Dict]:
        if not isinstance(rooms, list):
            return []
        out = []
        for r in rooms:
            if not isinstance(r, dict) or not r.get("name"):
                continue
            rid = str(r.get("id") or r["name"]).lower().replace(" ", "_")

            # Parse TRVs from either the new 'trvs' list (dicts) or legacy 'trv_ieees' list (strings).
            trvs = self._clean_trvs(r)

            sensor_ieee = r.get("temperature_sensor_ieee")
            sensor_ieee = str(sensor_ieee).strip() if sensor_ieee else None
            sensor_ieee = sensor_ieee or None

            if not trvs and not sensor_ieee:
                logger.warning(
                    f"Room '{rid}' has no TRVs and no temperature_sensor_ieee "
                    f"— it will never call for heat. Ignoring."
                )
                continue
            if not trvs:
                logger.info(
                    f"Room '{rid}' is sensor-only (no TRVs) — call-for-heat "
                    f"will be driven by sensor reading only."
                )

            schedule = r.get("schedule") or []
            if not isinstance(schedule, list):
                schedule = []
            clean_sched = []
            for slot in schedule:
                if not isinstance(slot, dict):
                    continue
                days = slot.get("days") or []
                if not isinstance(days, list):
                    days = []
                clean_sched.append({
                    "days": [d for d in days if d in DAY_KEYS],
                    "start": str(slot.get("start", "07:00")),
                    "end": str(slot.get("end", "22:00")),
                    "temp": _as_float(slot.get("temp"), 20.0),
                })

            mode = str(r.get("external_temp_mode", "advisory" if sensor_ieee else "off")).lower()
            if mode not in ("off", "advisory", "push"):
                mode = "advisory" if sensor_ieee else "off"
            # Push without a sensor is nonsensical — coerce to off.
            if not sensor_ieee and mode == "push":
                logger.warning(
                    f"Room {rid}: external_temp_mode='push' but no temperature_sensor_ieee — treating as 'off'"
                )
                mode = "off"

            push_interval = int(_as_float(
                r.get("external_temp_push_interval_sec"),
                DEFAULT_EXT_TEMP_PUSH_INTERVAL_SEC
            ) or DEFAULT_EXT_TEMP_PUSH_INTERVAL_SEC)

            # Optional contact sensors that influence heating for this room
            contact_in = r.get("contact_sensors") or []
            contact_clean = []
            for cs in contact_in:
                if not isinstance(cs, dict):
                    continue
                ieee = str(cs.get("ieee") or "").strip()
                if not ieee:
                    continue
                contact_clean.append({
                    "ieee": ieee,
                    "name": str(cs.get("name") or ieee),
                    "debounce_open_seconds": int(_as_float(
                        cs.get("debounce_open_seconds"), CONTACT_DEBOUNCE_OPEN_SEC
                    )),
                    "require_temp_drop_c": _as_float(
                        cs.get("require_temp_drop_c"), CONTACT_REQUIRE_TEMP_DROP_C
                    ),
                    "max_close_minutes": int(_as_float(
                        cs.get("max_close_minutes"), CONTACT_MAX_CLOSE_SEC // 60
                    )),
                    "enabled": _as_bool(cs.get("enabled"), True),
                })

            room_out = {
                "id": rid,
                "name": str(r["name"]),
                "target_temp": _as_float(r.get("target_temp"), self._default_target),
                "night_setback": _as_float(r.get("night_setback"), self._default_setback),
                "min_temp": _as_float(r.get("min_temp"), self._default_min),
                "temperature_sensor_ieee": sensor_ieee,
                "external_temp_mode": mode,
                "external_temp_push_interval_sec": push_interval,
                "trvs": trvs,
                # Keep legacy key populated so older code paths still work.
                "trv_ieees": [t["ieee"] for t in trvs],
                "schedule": clean_sched,
                "contact_sensors": contact_clean,
            }

            if isinstance(r.get("dimensions"), dict):
                room_out["dimensions"] = r["dimensions"]
            if isinstance(r.get("radiator"), dict):
                room_out["radiator"] = r["radiator"]
            if isinstance(r.get("radiators"), list):
                room_out["radiators"] = r["radiators"]
            if isinstance(r.get("temperature_sensors"), list):
                room_out["temperature_sensors"] = r["temperature_sensors"]
            if isinstance(r.get("floor_plan_ref"), dict):
                room_out["floor_plan_ref"] = r["floor_plan_ref"]
            out.append(room_out)
        return out


    async def _throttled_send(self, ieee: str, command: str, value=None,
                              endpoint_id=None):
        # Bail if the radio isn't healthy
        res_mgr = getattr(self, "_resilience_manager", None)
        if res_mgr is not None:
            from modules.resilience import ConnectionState
            if res_mgr.state != ConnectionState.CONNECTED:
                logger.debug(
                    f"Skip send {command} to {ieee} — radio is {res_mgr.state}"
                )
                return {"success": False, "error": "Radio not connected"}

        async with self._radio_write_lock:
            gap = time.time() - self._last_radio_write_ts
            if gap < self._min_write_gap:
                await asyncio.sleep(self._min_write_gap - gap)
            try:
                if endpoint_id is None:
                    resp = await self._send_command(ieee, command, value)
                else:
                    resp = await self._send_command(ieee, command, value,
                                                    endpoint_id=endpoint_id)
            finally:
                self._last_radio_write_ts = time.time()
            return resp

    def _clean_trvs(self, room: dict) -> List[Dict]:
        """
        Accept both shapes:
            trvs: [{ieee, window_detection?, child_lock?, valve_detection?}, ...]
            trv_ieees: ["aa:bb:...", ...]
        Later-listed IEEE in either collection wins on conflict (dict form preferred).
        """
        by_ieee: Dict[str, Dict[str, Any]] = {}

        # Legacy list first, so explicit dicts override.
        legacy = room.get("trv_ieees") or []
        if isinstance(legacy, list):
            for ieee in legacy:
                if not ieee:
                    continue
                ieee_s = str(ieee).strip()
                if not ieee_s:
                    continue
                by_ieee[ieee_s] = {
                    "ieee": ieee_s,
                    "window_detection": None,
                    "child_lock": None,
                    "valve_detection": None,
                }

        new = room.get("trvs") or []
        if isinstance(new, list):
            for t in new:
                if isinstance(t, str):
                    ieee_s = t.strip()
                    if ieee_s:
                        by_ieee.setdefault(ieee_s, {
                            "ieee": ieee_s,
                            "window_detection": None,
                            "child_lock": None,
                            "valve_detection": None,
                        })
                elif isinstance(t, dict):
                    ieee_s = str(t.get("ieee") or "").strip()
                    if not ieee_s:
                        continue
                    by_ieee[ieee_s] = {
                        "ieee": ieee_s,
                        "window_detection": _as_bool(t.get("window_detection"), None),
                        "child_lock": _as_bool(t.get("child_lock"), None),
                        "valve_detection": _as_bool(t.get("valve_detection"), None),
                    }
                    min_sp = _as_float(t.get("min_setpoint"))
                    if min_sp is not None:
                        by_ieee[ieee_s]["min_setpoint"] = min_sp

        return list(by_ieee.values())

    def start(self, initial_delay: float = 15.0):
        if not self.enabled or self._task is not None:
            return
        self._task = asyncio.create_task(self._control_loop(initial_delay))
        self._ext_push_task = asyncio.create_task(self._ext_push_loop())
        logger.info("Heating Controller started")

    def stop(self):
        if self._task:
            self._task.cancel()
            self._task = None
        if self._ext_push_task:
            self._ext_push_task.cancel()
            self._ext_push_task = None
        logger.info("Heating Controller stopped")

    async def _control_loop(self, initial_delay: float = 15.0):
        # Lets other services finish startup.
        await asyncio.sleep(initial_delay)
        try:
            await self._apply_all_trv_config()
        except asyncio.CancelledError:
            return
        except Exception as e:
            logger.error(f"TRV config apply failed: {e}", exc_info=True)

        while True:
            try:
                await self._tick()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Controller tick failed: {e}", exc_info=True)
            await asyncio.sleep(TICK_INTERVAL_SEC)

    async def _ext_push_loop(self):
        """Background task: push external temperature into Aqara TRVs."""
        await asyncio.sleep(30)  # settle
        while True:
            try:
                if self.enabled:
                    await self._push_external_temps_once()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"External temp push failed: {e}", exc_info=True)
            # Use shortest configured push interval as loop cadence, clamped
            intervals = [
                r.get("external_temp_push_interval_sec", DEFAULT_EXT_TEMP_PUSH_INTERVAL_SEC)
                for c in self.circuits for r in c["rooms"]
                if r.get("external_temp_mode") == "push"
            ]
            sleep_for = min(intervals) if intervals else DEFAULT_EXT_TEMP_PUSH_INTERVAL_SEC
            sleep_for = max(60, min(sleep_for, 1800))
            await asyncio.sleep(sleep_for)

    def _reset_command_cache(self):
        """Forget every command we think is in force. Dry run records simulated
        sends, so crossing the dry-run boundary must not trust them."""
        self._last_command.clear()
        self._last_ext_push.clear()
        self._receiver_confirmed.clear()

    async def set_dry_run(self, dry_run: bool, reason: str = "api") -> None:
        async with self._config_lock:
            dry_run = bool(dry_run)
            if dry_run == self.dry_run:
                return
            if dry_run and self.enabled:
                await self._stand_down_receivers(reason)
            self._reset_command_cache()
            self.dry_run = dry_run
        logger.warning(f"Heating controller dry_run set to {dry_run} ({reason})")

    async def _stand_down_receivers(self, reason: str) -> None:
        """Send off to every receiver our last live command left calling."""
        for c in self.circuits:
            ieee = c.get("receiver_ieee")
            last = self._last_command.get(ieee) if ieee else None
            if not (last and (last[1] == "heat" or last[0] == "on")):
                continue
            off_cmd, off_val = (("system_mode", "off")
                                if str(c.get("receiver_command", "thermostat")).lower() == "thermostat"
                                else ("off", None))
            resp = await self._throttled_send(ieee, off_cmd, off_val,
                                              endpoint_id=c.get("receiver_endpoint"))
            if _send_ok(resp):
                logger.warning(f"Receiver '{c['name']}' stood down on leaving live control ({reason})")
            else:
                logger.error(f"Receiver '{c['name']}' stand-down failed ({reason}): {resp}")

    @staticmethod
    def _load_overshoot() -> Dict[str, Dict[str, Any]]:
        """Learned offsets survive restarts; in-flight watches do not."""
        try:
            with open(OVERSHOOT_STATE_FILE) as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return {}
        out = {}
        for rid, v in (raw or {}).items():
            if not isinstance(v, dict):
                continue
            out[str(rid)] = {
                "learned_offset_c": max(0.0, min(_as_float(v.get("learned_offset_c"), 0.0),
                                                 OVERSHOOT_MAX_OFFSET_C)),
                "phase": "idle", "watch_started_ts": None, "watch_target": None,
                "peak_temp": None, "samples": int(_as_float(v.get("samples"), 0)),
                "last_observed_overshoot": _as_float(v.get("last_observed_overshoot")),
            }
        return out

    def _save_overshoot(self) -> None:
        """Blocking file write — worker thread only."""
        data = {rid: {k: st.get(k) for k in ("learned_offset_c", "samples",
                                              "last_observed_overshoot")}
                for rid, st in self._overshoot.items()}
        tmp = OVERSHOOT_STATE_FILE + ".tmp"
        try:
            os.makedirs(os.path.dirname(OVERSHOOT_STATE_FILE) or ".", exist_ok=True)
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, OVERSHOOT_STATE_FILE)
        except OSError as e:
            logger.warning(f"overshoot state save failed: {e}")

    def get_state(self) -> Dict[str, Any]:
        """Last decision snapshot for the dashboard/API."""
        return {
            "enabled": self.enabled,
            "dry_run": self.dry_run,
            "last_tick_ts": self._last_decision_ts,
            "last_tick_age_seconds": (time.time() - self._last_decision_ts) if self._last_decision_ts else None,
            "circuits": self._last_decision.get("circuits", []),
        }

    async def force_tick(self) -> Dict[str, Any]:
        """Run one tick on demand (used by API for manual evaluate-now)."""
        await self._tick()
        return self.get_state()

    def find_trv(self, ieee: str) -> Optional[Tuple[Dict, Dict, Dict]]:
        """Locate a TRV in the config. Returns (circuit, room, trv) or None."""
        for c in self.circuits:
            for r in c["rooms"]:
                for t in r["trvs"]:
                    if t["ieee"] == ieee:
                        return c, r, t
        return None

    async def _tick(self):
        # Disabled means no decisions and no commands, whatever task calls this.
        if not self.enabled:
            return
        # Gate: don't fire radio operations when the stack is in recovery
        try:
            from modules.resilience import ConnectionState
            res_mgr = getattr(self, "_resilience_manager", None)
            if res_mgr is None:
                # Fallback: try to find it on the zigbee app
                app = getattr(self._get_devices, "__self__", None)
                if app and hasattr(app, "_resilience_manager"):
                    res_mgr = app._resilience_manager
            if res_mgr and res_mgr.state != ConnectionState.CONNECTED:
                logger.debug(
                    f"Skipping heating tick — radio state is {res_mgr.state}"
                )
                return
        except Exception:
            pass  # if we can't check, proceed — fail-open

        # Held for the whole tick body, blocking apply_config(). Near-instant
        # in practice — apply_config is a CPU-bound dict swap.
        async with self._config_lock:
            if self.enabled:
                await self._tick_body()
        if self._overshoot_dirty:
            self._overshoot_dirty = False
            await asyncio.to_thread(self._save_overshoot)

    async def _tick_body(self):
        # Diagnostic: id() of the circuits list catches "held a reference to the
        # old list" bugs.
        try:
            logger.debug(
                f"[tick] reading self.circuits id={id(self.circuits)} "
                f"len={len(self.circuits)}"
            )
            for ci, c in enumerate(self.circuits):
                for ri, r in enumerate(c.get("rooms") or []):
                    logger.debug(
                        f"[tick] using room "
                        f"circuit[{ci}].id={c.get('id')} "
                        f"room[{ri}].id={r.get('id')} "
                        f"target_temp={r.get('target_temp')!r}"
                    )
        except Exception as diag_err:
            logger.warning(f"[tick] entry-diag failed: {diag_err}")

        devices = self._snapshot_devices()
        # Off-thread, before any room is evaluated: _evaluate_room and
        # _check_room_health both read sensor freshness synchronously, and that
        # read is a DuckDB scan. On the loop it stalls every other task on it —
        # including the OpenZone stream generators (see `_on_event_loop`).
        await prewarm_freshness(_freshness_ieees(self.circuits))
        await prewarm_flatline(_sensor_ieees(self.circuits))
        now = datetime.now()
        circuits_out = []
        outdoor_now = None
        if self._weather is not None:
            try:
                outdoor_now = self._weather.get_outdoor_temperature()
            except Exception:
                pass

        for circuit in self.circuits:
            room_decisions = []
            any_calling = False

            for room in circuit["rooms"]:
                room["_oh_enabled_for_circuit"] = circuit.get("operating_hours")
                decision = self._evaluate_room(room, devices, now, outdoor_now)
                if decision.calling_for_heat:
                    any_calling = True
                room_decisions.append(decision)

            # Circuit-level decision (pre-suppression)
            any_calling_pre_wx = any_calling
            should_call = any_calling

            # Weather suppression — runs after room eval, before receiver action.
            wx = self._evaluate_weather_suppression(circuit, room_decisions)
            if wx["active"] and should_call:
                logger.info(
                    f"Circuit '{circuit['name']}': weather-suppressed "
                    f"(would-have-called=True). {wx['reason']}"
                )
                should_call = False

            receiver_action = await self._apply_receiver(circuit, should_call)

            # TRV decisions — pass any_calling so we can force-close hot rooms
            trv_actions = []
            for decision in room_decisions:
                room = next((r for r in circuit["rooms"] if r["id"] == decision.room_id), None)
                if room is None:
                    continue
                actions = await self._apply_trvs(room, decision, circuit_calling=should_call)
                trv_actions.extend(actions)
                # Decorate decision dict with the TRV setpoint commands made
                for trv in decision.trvs:
                    a = next((a for a in actions if a["ieee"] == trv["ieee"]), None)
                    if a:
                        trv["intended_setpoint"] = a["target_setpoint"]
                        trv["action"] = a["action"]

            # Surface the receiver's live running_state / system_mode so the
            # controller panel can show whether the boiler is actually firing.
            recv_state = {}
            rx_ieee = circuit.get("receiver_ieee")
            if rx_ieee and rx_ieee in devices:
                rx_dev = devices[rx_ieee]
                rs_dict = (
                              rx_dev.get("state") if isinstance(rx_dev, dict)
                              else getattr(rx_dev, "state", None)
                          ) or {}
                rs = rs_dict.get("running_state")
                rs_on = False
                if isinstance(rs, (int, float)):
                    rs_on = bool(int(rs) & 0x0001)
                elif isinstance(rs, str) and "heat" in rs.lower():
                    rs_on = True
                recv_state = {
                    "running_state": rs,
                    "running": rs_on,
                    "system_mode": rs_dict.get("system_mode"),
                    "setpoint": rs_dict.get("occupied_heating_setpoint"),
                }

            circuits_out.append({
                "id": circuit["id"],
                "name": circuit["name"],
                "calling_for_heat": should_call,
                "any_room_calling": any_calling_pre_wx,
                "receiver_ieee": circuit["receiver_ieee"],
                "receiver_action": receiver_action,
                "receiver_state": recv_state,
                "weather": wx,
                "outdoor_temp": outdoor_now,
                "rooms": [d.to_dict() for d in room_decisions],
                "trv_actions": trv_actions,
            })

        self._last_decision = {"circuits": circuits_out}
        self._last_decision_ts = time.time()

        # Must not block: this runs on the event loop and the write waits on the
        # telemetry lock, which would stall every other loop task.
        if _write_heating_tick is not None:
            try:
                await asyncio.to_thread(
                    _write_heating_tick,
                    ts=self._last_decision_ts,
                    dry_run=self.dry_run,
                    circuits=circuits_out,
                )
            except Exception as e:
                logger.warning(f"tick persistence failed (non-fatal): {e}")

    def on_device_rejoin(self, ieee: str):
        """
        Called when a receiver rejoins the network. Clears the command cache
        so the next tick re-sends all commands — the device will have lost its
        state on rejoin/power cycle.
        """
        ieee = str(ieee)
        cleared = False
        for key in list(self._last_command.keys()):
            if key == ieee or key.startswith(f"{ieee}:"):
                del self._last_command[key]
                cleared = True
        if cleared:
            logger.info(
                f"Heating controller: cleared command cache for {ieee} after rejoin"
            )

    def _snapshot_devices(self) -> Dict[str, Any]:
        try:
            raw = self._get_devices() or {}
        except Exception as e:
            logger.error(f"device_getter raised: {e}")
            return {}
        return {str(ieee): dev for ieee, dev in raw.items()}

    def _evaluate_room(self, room: dict, devices: Dict[str, Any],
                       now: datetime, outdoor: Optional[float] = None) -> RoomDecision:
        decision = RoomDecision(room_id=room["id"], name=room["name"])
        base_target = self._effective_target(room, now)
        decision.target_temp = base_target

        # Gather TRV state
        trv_temps = []
        trvs = []
        for t in room["trvs"]:
            ieee = t["ieee"]
            dev = devices.get(ieee)
            if dev is None:
                trvs.append({
                    "ieee": ieee,
                    "name": ieee,
                    "current_temp": None,
                    "current_setpoint": None,
                    "online": False,
                    "valve_alarm": False,
                    "window_open": False,
                })
                continue
            state = _device_state(dev)
            temp = _pick_temperature(state)
            setpoint = state.get("occupied_heating_setpoint") or state.get("target_temp")
            if temp is not None:
                trv_temps.append((dev, ieee, temp))
            entry = {
                "ieee": ieee,
                "name": _device_friendly_name(dev, ieee),
                "current_temp": temp,
                "current_setpoint": _as_float(setpoint),
                "online": True,
                "valve_alarm": bool(state.get("valve_alarm")),
                "window_open": bool(state.get("window_open")),
                # The device's own flag, not our command bookkeeping; a
                # calibration in flight reads false until the stroke is done.
                "uncalibrated": (state.get("calibrated") is False
                                 and state.get("calibration_status") != "in_progress"),
                "switched_off": str(state.get("system_mode") or "").lower() == "off",
            }
            for k in ("valve_opening_degree", "pi_heating_demand", "valve_open_degree",
                      "hvac_action"):
                if state.get(k) is not None:
                    entry[k] = state.get(k)
            trvs.append(entry)

        decision.trvs = trvs

        # Pick room temperature: external sensor wins if present & reading.
        sensor_ieee = room.get("temperature_sensor_ieee")
        ext_mode = room.get("external_temp_mode", "off")
        decision.sensor_ieee = sensor_ieee

        ext_temp: Optional[float] = None
        sensor_raw: Dict[str, Any] = {}  # diagnostic: raw temp keys from sensor state
        sensor_present_in_devices = False
        if sensor_ieee and ext_mode != "off":
            sensor_dev = devices.get(sensor_ieee)
            if sensor_dev is not None:
                sensor_present_in_devices = True
                sensor_state = _device_state(sensor_dev)
                sensor_raw = {
                    k: sensor_state.get(k)
                    for k in ("local_temperature", "current_temperature", "temperature")
                    if k in sensor_state
                }
                ext_temp = _pick_temperature(sensor_state)
                decision.sensor_online = ext_temp is not None
            else:
                decision.sensor_online = False

        # Stale-sensor fallback: the cached value outlives the sensor, so a dead
        # one would steer the room on a weeks-old reading. A frozen value
        # re-reported on a timer is just as dead. Discarding it lets source
        # selection fall back to the TRV mean (or "none").
        if ext_temp is not None and _query_last_report_age is not None:
            last_ts = _last_temperature_ts(sensor_ieee)
            threshold_sec = _device_freshness(room, devices.get(sensor_ieee), sensor_ieee)["threshold_sec"]
            now_ts = time.time()
            too_old = last_ts is None or (now_ts - last_ts) > threshold_sec
            flat = _is_flatlined(sensor_ieee)
            if too_old or flat:
                decision.sensor_stale = True
                decision.sensor_online = False
                ext_temp = None
                last_warn = _stale_warned.get(sensor_ieee, 0.0)
                if (now_ts - last_warn) > _STALE_WARN_INTERVAL_SEC:
                    _stale_warned[sensor_ieee] = now_ts
                    if flat:
                        age_txt = f"one unchanging value for {FLATLINE_HOURS}h"
                    elif last_ts is not None:
                        age_txt = f"last report {int((now_ts - last_ts) / 60)} min ago"
                    else:
                        age_txt = f"no reports in the last {FRESHNESS_LOOKBACK_HOURS}h"
                    logger.warning(
                        f"Room '{room['name']}': external sensor {sensor_ieee} "
                        f"reading is stale ({age_txt}) — ignoring it and "
                        f"falling back to TRV temperature"
                    )
            elif sensor_ieee in _stale_warned:
                # Sensor recovered — allow an immediate warning on next stall.
                del _stale_warned[sensor_ieee]

        # A dead valve's cached reading would hold the room cold and the heat on.
        valve_temps = [] if ext_temp is not None else [
            t for dev, ieee, t in trv_temps if not _valve_is_stale(room, dev, ieee)]

        # Stratification: shift an external reading toward the 1.5 m comfort
        # reference. External only — TRV readings already carry convective bias.
        sensor_height_m = _primary_sensor_height_m(room)
        decision.sensor_height_m = sensor_height_m

        if ext_temp is not None:
            corrected = correct_sensor_reading(ext_temp, sensor_height_m)
            decision.current_temp_raw = round(ext_temp, 1)
            decision.current_temp = corrected if corrected is not None else round(ext_temp, 1)
            decision.temp_source = "external"
            decision.stratification_offset_c = (
                round(decision.current_temp - decision.current_temp_raw, 2)
                if corrected is not None else 0.0
            )
        elif valve_temps:
            mean = sum(valve_temps) / len(valve_temps)
            decision.current_temp = round(mean, 1)
            decision.current_temp_raw = decision.current_temp
            decision.temp_source = "trv_mean"
            decision.stratification_offset_c = 0.0
        else:
            decision.current_temp = None
            decision.current_temp_raw = None
            decision.temp_source = "none"
            decision.stratification_offset_c = 0.0

        # Predictive pre-heat raises the target for an upcoming slot; it never
        # lowers the one in force.
        try:
            preheat_target, preheat_info = self._maybe_preheat_target(
                room, decision.current_temp, now
            )
            if preheat_info is not None:
                decision.preheat = preheat_info
            if preheat_target is not None and preheat_target > base_target:
                decision.target_temp = preheat_target
        except Exception as e:
            logger.debug(f"preheat eval failed for {room['id']}: {e}")

        rid = room["id"]
        latched = self._heat_latch.get(rid, False)
        cur, tgt = decision.current_temp, decision.target_temp
        learned = (self._overshoot.get(rid) or {}).get("learned_offset_c", 0.0) or 0.0
        early_stop = min(learned, MAX_EARLY_STOP_C)

        demand = False
        if cur is not None and tgt is not None:
            demand = cur < tgt - COLD_BAND or (latched and cur < tgt - early_stop)
        self._heat_latch[rid] = demand
        if not demand:
            self._solar_hold.pop(rid, None)

        _, overshoot_info = self._track_overshoot(
            room_id=rid,
            target_temp=tgt,
            current_temp=cur,
            was_calling=latched,
            is_now_calling_pre_offset=demand,
            now_ts=time.time(),
        )
        overshoot_info["early_stop_c"] = round(early_stop, 2)
        decision.overshoot = overshoot_info

        if cur is None or tgt is None:
            decision.status = "unknown"
            decision.calling_for_heat = False
        elif demand:
            decision.status = "cold"
            decision.calling_for_heat = True

            if self._solar_suppresses(room, decision, cur, tgt, outdoor):
                decision.status = "solar_suppressed"
                decision.calling_for_heat = False

        elif cur > tgt + HOT_BAND:
            decision.status = "hot"
            decision.calling_for_heat = False
        else:
            decision.status = "ontarget"

        contact = self._evaluate_contact_state(
            room, devices, decision.current_temp, time.time()
        )
        decision.contact = contact
        if contact["is_active"]:
            decision.status = "contact_open"
            decision.calling_for_heat = False

        # Runs after classification so it can use temp_source. WARNING level so
        # failures show in journalctl without the panel open.
        try:
            decision.health = _check_room_health(
                room, devices, decision,
                sensor_present_in_devices=sensor_present_in_devices,
                sensor_raw=sensor_raw,
            )
            if decision.health["level"] == "critical":
                logger.warning(
                    f"Room '{decision.name}' health={decision.health['level']}: "
                    + "; ".join(decision.health["reasons"])
                )
        except Exception as e:
            logger.error(f"Health check failed for room {decision.name}: {e}")
            decision.health = {"level": "ok", "reasons": [],
                               "stale_devices": [], "threshold_minutes": 15}

        # Diagnostic: every input that fed the classification, so a surprising
        # call-for-heat can be traced to the value that caused it.
        try:
            trv_dbg = [
                f"{t['ieee'][-8:]}={t['current_temp']}"
                for t in decision.trvs
            ]
            if sensor_ieee:
                if not sensor_present_in_devices:
                    sensor_dbg = f"sensor={sensor_ieee[-8:]}:NOT_IN_SNAPSHOT"
                elif not sensor_raw:
                    sensor_dbg = f"sensor={sensor_ieee[-8:]}:no_temp_keys"
                else:
                    sensor_dbg = (
                            f"sensor={sensor_ieee[-8:]}:"
                            + ",".join(f"{k}={v}" for k, v in sensor_raw.items())
                            + f" picked={ext_temp}"
                    )
            else:
                sensor_dbg = "sensor=none"
            logger.info(
                f"Room '{decision.name}' eval: "
                f"target={decision.target_temp} "
                f"current={decision.current_temp} "
                f"source={decision.temp_source} "
                f"status={decision.status} "
                f"calling={decision.calling_for_heat} "
                f"latched={latched}->{demand} early_stop={early_stop:.2f} "
                f"health={decision.health['level']} | "
                f"{sensor_dbg} | trvs=[{', '.join(trv_dbg) or 'none'}]"
            )
        except Exception as e:  # never let diagnostics break a tick
            logger.debug(f"Diagnostic log failed for room {decision.name}: {e}")

        return decision

    def _solar_suppresses(self, room: dict, decision: RoomDecision, cur: float,
                          tgt: float, outdoor: Optional[float]) -> bool:
        """Whether the sun should stand in for this room's heat call.

        The model's say-so is on probation: unless the room has actually warmed
        SOLAR_PROOF_RISE_C within SOLAR_PROOF_SEC the suppression is dropped
        until this call for heat is satisfied — the estimate was wrong, and a
        cold room is the evidence.
        """
        rid = room["id"]
        hold = self._solar_hold.get(rid)
        if self._weather is None or (hold and hold.get("gave_up")):
            return False
        try:
            w_per_k = (self._get_room_profile(room) or {}).get("w_per_k")
            lat = getattr(self._weather, "latitude", None)
            lon = getattr(self._weather, "longitude", None)
            if not w_per_k or lat is None or lon is None:
                return False
            from modules.solar_gain import should_suppress_heat_call
            suppress, solar_w = should_suppress_heat_call(
                room_config=room, lat=lat, lon=lon,
                current_temp_c=cur, target_temp_c=tgt, w_per_k=w_per_k,
                shortwave_wm2=self._weather.get_solar_irradiance(),
                cloud_fraction=self._weather.get_cloud_fraction() or 0.0,
                outdoor_temp_c=outdoor,
            )
        except Exception as e:
            logger.debug(f"solar suppression check failed for {rid}: {e}")
            return False
        if not (suppress and solar_w > 0):
            self._solar_hold.pop(rid, None)
            return False

        now_ts = time.time()
        if hold is None:
            hold = self._solar_hold[rid] = {"since": now_ts, "temp0": cur}
        elif cur >= hold["temp0"] + SOLAR_PROOF_RISE_C:
            hold.update(since=now_ts, temp0=cur)
        elif now_ts - hold["since"] > SOLAR_PROOF_SEC:
            hold["gave_up"] = True
            logger.info(
                f"Room '{decision.name}': solar gain ({solar_w:.0f}W) hasn't warmed it "
                f"in {SOLAR_PROOF_SEC // 60} min — calling for heat")
            return False
        logger.info(
            f"Room '{decision.name}': solar suppressing heat call "
            f"(solar={solar_w:.0f}W, deficit={tgt - cur:.1f}°C)")
        return True

    WEEKEND_DAYS = ("sat", "sun")

    def _is_within_operating_hours(self, now: datetime) -> Tuple[bool, str]:
        """
        Returns (is_day, period_label). period_label is one of
        "weekday-day", "weekday-night", "weekend-day", "weekend-night".
        """
        day = DAY_KEYS[now.weekday()]
        is_weekend = day in self.WEEKEND_DAYS
        if is_weekend:
            start_s, end_s = self._oh_weekend_start, self._oh_weekend_end
        else:
            start_s, end_s = self._oh_weekday_start, self._oh_weekday_end

        start_m = _parse_hhmm(start_s)
        end_m = _parse_hhmm(end_s)
        now_minutes = now.hour * 60 + now.minute

        if start_m is None or end_m is None:
            return True, ("weekend-day" if is_weekend else "weekday-day")

        in_day = ((start_m <= now_minutes < end_m) if start_m <= end_m
                  else (now_minutes >= start_m or now_minutes < end_m))
        prefix = "weekend" if is_weekend else "weekday"
        return in_day, f"{prefix}-{'day' if in_day else 'night'}"

    def _effective_target(self, room: dict, now: datetime) -> float:
        """
        Resolution order (most-specific first):
          1. Active per-room schedule slot
          2. Room has a schedule but no slot is active → night_setback
          3. Operating hours on: in hours → target_temp; out of hours →
             setback / min_only (min_temp) / off (OUT_OF_HOURS_OFF_C)
          4. Otherwise the fixed 22:00–06:00 night setback
        """
        day = DAY_KEYS[now.weekday()]
        now_minutes = now.hour * 60 + now.minute

        # 1. Schedule slots (most specific)
        for slot in room.get("schedule", []):
            if day not in (slot.get("days") or []):
                continue
            start_m = _parse_hhmm(slot.get("start", "00:00"))
            end_m = _parse_hhmm(slot.get("end", "23:59"))
            if start_m is None or end_m is None:
                continue
            in_slot = ((start_m <= now_minutes < end_m) if start_m <= end_m
                       else (now_minutes >= start_m or now_minutes < end_m))
            if in_slot:
                return float(slot.get("temp", room["target_temp"]))

        target = float(room.get("target_temp", self._default_target))
        min_t = float(room.get("min_temp", self._default_min))

        # 2. A schedule says when the room is wanted warm; outside it, set back.
        if room.get("schedule"):
            return max(float(room.get("night_setback", self._default_setback)), min_t)

        # 2. Operating-hours framework — opt-in per circuit/global
        oh_circuit = room.get("_oh_enabled_for_circuit", None)
        oh_active = self._oh_enabled if oh_circuit is None else bool(oh_circuit)

        if oh_active:
            is_day, _ = self._is_within_operating_hours(now)
            if is_day:
                return target
            # Out-of-hours — per-room override takes precedence over global
            room_ooh = room.get("out_of_hours_action")
            room_offset = room.get("night_setback_offset_c")
            action = room_ooh if room_ooh else self._oh_action
            offset = room_offset if room_offset is not None else self._oh_setback_offset
            if action == "off":
                return OUT_OF_HOURS_OFF_C
            if action == "min_only":
                return min_t
            # "setback"
            setback = target + offset
            return max(setback, min_t)

        # 3. Legacy fallback (operating_hours disabled): old 22-06 setback
        if now_minutes >= 22 * 60 or now_minutes < 6 * 60:
            return float(room.get("night_setback", self._default_setback))

        return target

    def _forecast_window_min(self, lookahead_h: int) -> Optional[float]:
        """Min forecast temperature in the next `lookahead_h` hours from now."""
        if not self._weather:
            return None
        try:
            fc = self._weather.get_forecast() or {}
        except Exception:
            return None
        times = fc.get("times") or []
        temps = fc.get("temperature_2m") or []
        if not times or not temps:
            return None

        now_dt = datetime.now().replace(minute=0, second=0, microsecond=0)
        start_idx = 0
        for i, t_str in enumerate(times):
            try:
                if datetime.fromisoformat(str(t_str)) >= now_dt:
                    start_idx = i
                    break
            except (ValueError, TypeError):
                continue

        window = [
            t for t in temps[start_idx:start_idx + lookahead_h]
            if isinstance(t, (int, float))
        ]
        return min(window) if window else None

    def _evaluate_contact_state(
            self, room: dict, devices: Dict[str, Any],
            current_temp: Optional[float], now_ts: float
    ) -> Dict[str, Any]:
        """
        Update the window state machine for a room and return a snapshot.

        States:
          closed       — no configured sensor reports open
          open_pending — sensor open, debounce or temp-drop not yet met
          open_active  — force-close TRVs, stop calling for heat

        The temp-drop guard means a brief vent (e.g. steam off the hob)
        won't kill the radiator: if the room doesn't actually cool, we
        stay in pending forever (or until the door closes).
        """
        rid = room["id"]
        contact_cfg = room.get("contact_sensors") or []
        st = self._contact.setdefault(rid, {
            "state": "closed",
            "sensors_open": set(),
            "opened_ts": None,
            "opened_temp": None,
            "activated_ts": None,
            "last_closed_ts": None,
            "observed_drop_c": None,
            "reason": "",
        })

        if not contact_cfg:
            st["state"] = "closed"
            st["sensors_open"] = set()
            return self._contact_snapshot(st)

        # Resolve which configured sensors are currently reporting open
        open_now = set()
        active_sensors_meta: List[Dict[str, Any]] = []
        for cs in contact_cfg:
            if not cs.get("enabled", True):
                continue
            dev = devices.get(cs["ieee"])
            is_open = False
            if dev is not None:
                state = _device_state(dev)
                # Security handler exposes is_open=True when magnet separated.
                # Tolerate either key in case other handlers populate "contact".
                if "is_open" in state:
                    is_open = bool(state.get("is_open"))
                elif "contact" in state:
                    is_open = not bool(state.get("contact"))
            active_sensors_meta.append({
                "ieee": cs["ieee"], "name": cs["name"], "is_open": is_open,
            })
            if is_open:
                open_now.add(cs["ieee"])

        st["sensors_open"] = open_now
        any_open = bool(open_now)

        # Cache resolved config for whichever sensor opened first
        # (use largest debounce / drop / max-close among open sensors)
        debounce_s = CONTACT_DEBOUNCE_OPEN_SEC
        drop_required = CONTACT_REQUIRE_TEMP_DROP_C
        max_close_s = CONTACT_MAX_CLOSE_SEC
        if any_open:
            relevant = [c for c in contact_cfg if c["ieee"] in open_now]
            if relevant:
                debounce_s = max(c["debounce_open_seconds"] for c in relevant)
                drop_required = max(c["require_temp_drop_c"] for c in relevant)
                max_close_s = max(c["max_close_minutes"] * 60 for c in relevant)

        prev_state = st["state"]

        if prev_state == "closed":
            if any_open:
                st["state"] = "open_pending"
                st["opened_ts"] = now_ts
                st["opened_temp"] = current_temp
                st["activated_ts"] = None
                st["observed_drop_c"] = None
                st["reason"] = f"sensor opened, debouncing {debounce_s}s"

        elif prev_state == "open_pending":
            if not any_open:
                st["state"] = "closed"
                st["last_closed_ts"] = now_ts
                st["opened_ts"] = None
                st["opened_temp"] = None
                st["reason"] = "sensor closed during debounce"
            else:
                elapsed = now_ts - (st["opened_ts"] or now_ts)
                drop = None
                if (st["opened_temp"] is not None and current_temp is not None):
                    drop = st["opened_temp"] - current_temp
                    st["observed_drop_c"] = round(drop, 2)

                if elapsed < debounce_s:
                    st["reason"] = (
                        f"open {int(elapsed)}s/{debounce_s}s — debouncing"
                    )
                else:
                    # Past debounce — temp-drop guard decides escalation
                    if drop is None:
                        st["reason"] = "no temperature reading — staying pending"
                    elif drop >= drop_required:
                        st["state"] = "open_active"
                        st["activated_ts"] = now_ts
                        st["reason"] = (
                            f"temp drop {drop:.1f}°C ≥ {drop_required:.1f}°C "
                            f"— force-closing valves"
                        )
                    elif elapsed > CONTACT_REQUIRE_DROP_WINDOW_SEC:
                        st["reason"] = (
                            f"open {int(elapsed/60)}m, drop {drop:.1f}°C "
                            f"< {drop_required:.1f}°C — likely steam vent, "
                            f"holding heat"
                        )
                    else:
                        st["reason"] = (
                            f"open {int(elapsed)}s, drop {drop:.1f}°C "
                            f"< {drop_required:.1f}°C — watching"
                        )

        elif prev_state == "open_active":
            if not any_open:
                st["state"] = "closed"
                st["last_closed_ts"] = now_ts
                st["opened_ts"] = None
                st["opened_temp"] = None
                st["activated_ts"] = None
                st["reason"] = "sensor closed — resuming normal control"
            else:
                active_for = now_ts - (st["activated_ts"] or now_ts)
                if active_for > max_close_s:
                    # Safety release — sensor stuck open?
                    st["state"] = "closed"
                    st["last_closed_ts"] = now_ts
                    st["reason"] = (
                        f"max_close {int(max_close_s/60)}min reached — "
                        f"safety release; sensor still open"
                    )
                else:
                    st["reason"] = (
                        f"active {int(active_for/60)}m — valves force-closed"
                    )

        snap = self._contact_snapshot(st)
        snap["sensors"] = active_sensors_meta
        snap["debounce_seconds"] = debounce_s
        snap["drop_required_c"] = drop_required
        snap["max_close_minutes"] = int(max_close_s / 60)
        return snap

    @staticmethod
    def _contact_snapshot(st: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "state": st["state"],
            "reason": st.get("reason", ""),
            "opened_ts": st.get("opened_ts"),
            "activated_ts": st.get("activated_ts"),
            "observed_drop_c": st.get("observed_drop_c"),
            "is_active": st["state"] == "open_active",
        }

    def _track_overshoot(
            self, room_id: str, target_temp: Optional[float],
            current_temp: Optional[float], was_calling: bool,
            is_now_calling_pre_offset: bool, now_ts: float
    ) -> Tuple[float, Dict[str, Any]]:
        """
        Run one step of per-room overshoot learning.

        Returns (learned_offset_c, info_dict). The offset is the EWMA of
        observed overshoots after stopping a call-for-heat cycle. Info is
        surfaced in the decision dict for the UI.
        """
        st = self._overshoot.setdefault(room_id, {
            "learned_offset_c": 0.0,
            "phase": "idle",            # idle | watching
            "watch_started_ts": None,
            "watch_target": None,
            "peak_temp": None,
            "samples": 0,
            "last_observed_overshoot": None,
        })

        if current_temp is None or target_temp is None:
            return st["learned_offset_c"], {
                "learned_offset_c": st["learned_offset_c"],
                "phase": st["phase"],
                "samples": st["samples"],
                "last_observed_overshoot": st["last_observed_overshoot"],
            }

        # 1. Trigger watch when we just stopped calling
        if st["phase"] == "idle" and was_calling and not is_now_calling_pre_offset:
            st["phase"] = "watching"
            st["watch_started_ts"] = now_ts
            st["watch_target"] = target_temp
            st["peak_temp"] = current_temp

        # 2. Watching: track peak, record on drop or timeout, abandon if calling resumes
        elif st["phase"] == "watching":
            if is_now_calling_pre_offset:
                # Calling resumed before we saw a peak — abandon, no sample
                st["phase"] = "idle"
                st["peak_temp"] = None
                st["watch_target"] = None
                st["watch_started_ts"] = None
            else:
                if current_temp > (st["peak_temp"] or current_temp):
                    st["peak_temp"] = current_temp

                peak = st["peak_temp"] or current_temp
                started = st["watch_started_ts"] or now_ts
                timed_out = (now_ts - started) > OVERSHOOT_PEAK_TIMEOUT_SEC
                dropped = current_temp <= (peak - OVERSHOOT_PEAK_DROP_C)

                if dropped or timed_out:
                    observed = max(0.0, peak - (st["watch_target"] or target_temp))
                    st["last_observed_overshoot"] = round(observed, 2)
                    # A rise this large is a shower or the sun, not radiator
                    # carry-over. The EWMA starts from zero so no single cycle
                    # sets the offset.
                    if observed <= OVERSHOOT_MAX_OFFSET_C * 2:
                        alpha = OVERSHOOT_LEARN_ALPHA
                        new_offset = (1 - alpha) * st["learned_offset_c"] + alpha * observed
                        st["learned_offset_c"] = max(0.0, min(new_offset, OVERSHOOT_MAX_OFFSET_C))
                        st["samples"] += 1
                        self._overshoot_dirty = True
                    st["phase"] = "idle"
                    st["peak_temp"] = None
                    st["watch_target"] = None
                    st["watch_started_ts"] = None

        return st["learned_offset_c"], {
            "learned_offset_c": round(st["learned_offset_c"], 2),
            "phase": st["phase"],
            "samples": st["samples"],
            "last_observed_overshoot": st["last_observed_overshoot"],
        }

    def _evaluate_weather_suppression(
            self, circuit: dict, decisions: List["RoomDecision"]
    ) -> Dict[str, Any]:
        """
        Decide whether to suppress this circuit's call-for-heat based on outdoor
        conditions. Sticky hysteresis lives in self._weather_suppressed.

        Safety overrides (one-tick, don't clear sticky state):
          - any room < its min_temp        → never suppress
          - any room with health != 'ok'   → never suppress
          - no outdoor reading             → never suppress (fail-safe)
        """
        cid = circuit["id"]
        per_circuit = circuit.get("weather_suppression")
        enabled = self._wx_enabled if per_circuit is None else bool(per_circuit)

        out = {
            "enabled": enabled,
            "active": False,
            "sticky": self._weather_suppressed.get(cid, False),
            "outdoor_current": None,
            "forecast_min_window": None,
            "lookahead_hours": self._wx_lookahead_h,
            "off_threshold_c": self._wx_off_c,
            "on_threshold_c": self._wx_on_c,
            "forecast_min_c": self._wx_forecast_min_c,
            "reason": "",
        }

        if not enabled or self._weather is None:
            self._weather_suppressed[cid] = False
            out["sticky"] = False
            out["reason"] = "disabled" if not enabled else "no weather service"
            return out

        try:
            outdoor = self._weather.get_outdoor_temperature()
        except Exception as e:
            logger.debug(f"weather: get_outdoor_temperature failed: {e}")
            outdoor = None

        forecast_min = self._forecast_window_min(self._wx_lookahead_h)
        out["outdoor_current"] = outdoor
        out["forecast_min_window"] = forecast_min

        if outdoor is None:
            self._weather_suppressed[cid] = False
            out["sticky"] = False
            out["reason"] = "no outdoor reading — fail-safe"
            return out

        sticky = self._weather_suppressed.get(cid, False)
        if sticky:
            if outdoor < self._wx_on_c:
                sticky = False
                out["reason"] = (
                    f"outdoor {outdoor:.1f}°C < on_threshold "
                    f"{self._wx_on_c:.1f}°C — release"
                )
            elif forecast_min is not None and forecast_min < self._wx_forecast_min_c:
                sticky = False
                out["reason"] = (
                    f"forecast min {forecast_min:.1f}°C in next "
                    f"{self._wx_lookahead_h}h < {self._wx_forecast_min_c:.1f}°C — release"
                )
            else:
                fc_str = f"{forecast_min:.1f}°C" if forecast_min is not None else "n/a"
                out["reason"] = f"outdoor {outdoor:.1f}°C, forecast min {fc_str} — held"
        else:
            forecast_clear = (forecast_min is None) or (forecast_min >= self._wx_forecast_min_c)
            if outdoor >= self._wx_off_c and forecast_clear:
                sticky = True
                fc_str = f"{forecast_min:.1f}°C" if forecast_min is not None else "n/a"
                out["reason"] = (
                    f"outdoor {outdoor:.1f}°C ≥ off_threshold "
                    f"{self._wx_off_c:.1f}°C, forecast min {fc_str} — engage"
                )
            else:
                fc_str = f"{forecast_min:.1f}°C" if forecast_min is not None else "n/a"
                out["reason"] = f"outdoor {outdoor:.1f}°C, forecast min {fc_str} — clear"

        self._weather_suppressed[cid] = sticky
        out["sticky"] = sticky

        if not sticky:
            return out

        # Pull anomaly snapshot once for this circuit
        active_anomaly_room_ids: set = set()
        if self._anomaly_getter is not None:
            try:
                snap = self._anomaly_getter() or {}
                for a in (snap.get("active") or []):
                    if str(a.get("circuit_id")) == cid:
                        active_anomaly_room_ids.add(str(a.get("room_id")))
            except Exception as e:
                logger.debug(f"anomaly snapshot failed: {e}")

        # Sticky says suppress — check one-tick safety overrides
        for d in decisions:
            room = next((r for r in circuit["rooms"] if r["id"] == d.room_id), None)
            if room is None:
                continue
            min_t = _as_float(room.get("min_temp"), self._default_min)
            if (d.current_temp is not None and min_t is not None
                    and d.current_temp < min_t):
                out["active"] = False
                out["reason"] += (
                    f"; OVERRIDE: room '{d.name}' at {d.current_temp:.1f}°C "
                    f"below min_temp {min_t:.1f}°C"
                )
                return out
            # A config warning leaves the data trusted, so only critical blocks.
            if d.health and d.health.get("level") == "critical":
                out["active"] = False
                out["reason"] += (
                    f"; OVERRIDE: room '{d.name}' health="
                    f"{d.health.get('level')} — not safe to suppress"
                )
                return out
            if d.room_id in active_anomaly_room_ids:
                out["active"] = False
                out["reason"] += (
                    f"; OVERRIDE: room '{d.name}' has active anomaly — "
                    f"not safe to suppress"
                )
                return out

        out["active"] = True
        return out


    def _next_schedule_slot(
            self, room: dict, now: datetime
    ) -> Optional[Dict[str, Any]]:
        """
        Find the next schedule slot starting AFTER `now` within the next 24 h.
        Returns {start_dt, temp, minutes_until} or None.
        """
        schedule = room.get("schedule") or []
        if not schedule:
            return None

        candidates = []
        for offset_days in range(0, 2):  # today + tomorrow
            day_dt = now + (datetime.fromtimestamp(0) - datetime.fromtimestamp(0))
            day_dt = (now.replace(hour=0, minute=0, second=0, microsecond=0)
                      + (offset_days * (datetime(2000, 1, 2) - datetime(2000, 1, 1))))
            day_key = DAY_KEYS[day_dt.weekday()]
            for slot in schedule:
                if day_key not in (slot.get("days") or []):
                    continue
                start_m = _parse_hhmm(slot.get("start"))
                if start_m is None:
                    continue
                slot_start = day_dt.replace(
                    hour=start_m // 60, minute=start_m % 60
                )
                if slot_start <= now:
                    continue
                temp = _as_float(slot.get("temp"))
                if temp is None:
                    continue
                candidates.append((slot_start, temp))

        if not candidates:
            return None
        candidates.sort(key=lambda x: x[0])
        slot_start, temp = candidates[0]
        minutes_until = (slot_start - now).total_seconds() / 60.0
        if minutes_until > PREHEAT_LOOKAHEAD_MAX_MIN:
            return None
        return {
            "start_dt": slot_start,
            "temp": temp,
            "minutes_until": minutes_until,
        }

    def _next_operating_start(self, room: dict, now: datetime) -> Optional[Dict[str, Any]]:
        """The coming start of the operating day, as an upcoming slot at the
        room's target. Only for a room the operating hours actually govern: no
        schedule of its own, hours enabled for its circuit, and night now."""
        if room.get("schedule"):
            return None
        oh_circuit = room.get("_oh_enabled_for_circuit")
        if not (self._oh_enabled if oh_circuit is None else bool(oh_circuit)):
            return None
        if self._is_within_operating_hours(now)[0]:
            return None
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        for days_ahead in (0, 1):
            day = midnight + timedelta(days=days_ahead)
            weekend = DAY_KEYS[day.weekday()] in self.WEEKEND_DAYS
            start_m = _parse_hhmm(self._oh_weekend_start if weekend else self._oh_weekday_start)
            if start_m is None:
                continue
            start = day + timedelta(minutes=start_m)
            minutes_until = (start - now).total_seconds() / 60.0
            if minutes_until <= 0:
                continue
            if minutes_until > PREHEAT_LOOKAHEAD_MAX_MIN:
                return None
            return {"start_dt": start, "minutes_until": minutes_until,
                    "temp": float(room.get("target_temp", self._default_target))}
        return None

    def _get_room_profile(self, room: dict) -> Optional[Dict[str, Any]]:
        """
        Lazily compute and cache w_per_k + tau for a room. Returns None if
        we don't have enough data (no dimensions, no telemetry, etc.).
        """
        rid = room["id"]
        cached = self._room_profile_cache.get(rid)
        now_ts = time.time()
        if cached and cached.get("expires_at", 0) > now_ts:
            return cached

        dimensions = room.get("dimensions")
        if not dimensions:
            return None
        if self._weather is None or self._telemetry_query is None:
            return None

        # Build temperature history series for the profile fit
        sensor_ieee = room.get("temperature_sensor_ieee")
        if not sensor_ieee:
            trvs = room.get("trvs") or []
            if trvs and isinstance(trvs[0], dict):
                sensor_ieee = trvs[0].get("ieee")
        if not sensor_ieee:
            return None

        try:
            from modules.thermal_profile import compute_profile
        except Exception as e:
            logger.debug(f"thermal_profile import failed: {e}")
            return None

        series: List[Dict[str, Any]] = []
        try:
            for attr in ("temperature", "local_temperature",
                         "current_temperature"):
                rows = self._telemetry_query(
                    sensor_ieee, attr, PREHEAT_TELEMETRY_HOURS
                ) or []
                if rows:
                    series = rows
                    break
        except Exception as e:
            logger.debug(f"telemetry_query failed for {sensor_ieee}: {e}")

        # Real outdoor temperature history from telemetry — beats the
        # previous constant-current-temp proxy for fits across swingy days.
        outdoor_getter = None
        try:
            from modules.telemetry_db import build_outdoor_temp_getter
            outdoor_getter = build_outdoor_temp_getter(PREHEAT_TELEMETRY_HOURS)
        except Exception as e:
            logger.debug(f"build_outdoor_temp_getter failed: {e}")

        # Fallback: if no history yet (fresh install), use current as constant
        if outdoor_getter is None:
            outdoor_now = None
            try:
                outdoor_now = self._weather.get_outdoor_temperature()
            except Exception:
                pass
            if outdoor_now is None:
                return None
            outdoor_getter = lambda _ts: outdoor_now

        try:
            profile = compute_profile(
                room_id=rid,
                dimensions=dimensions,
                insulation=self._insulation,
                temperature_series=series,
                outdoor_temp_getter=outdoor_getter,
                floor_plan=self._config_floor_plan(),
                floor_plan_ref=room.get("floor_plan_ref"),
            )
        except Exception as e:
            logger.debug(f"compute_profile failed for {rid}: {e}")
            return None

        rad_cfg = room.get("radiator") or {}
        radiator_watts = _as_float(rad_cfg.get("watts_at_dt50"), None)

        entry = {
            "w_per_k": profile.blended_w_per_k,
            "tau_seconds": profile.tau_seconds,
            "radiator_watts": radiator_watts,
            "confidence": (
                "high" if (profile.measured_confidence or 0) >= 0.7
                else "medium" if (profile.measured_confidence or 0) >= 0.3
                else "low"
            ),
            "expires_at": now_ts + PROFILE_CACHE_TTL_SEC,
        }
        self._room_profile_cache[rid] = entry
        return entry

    def _maybe_preheat_target(
            self, room: dict, current_temp: Optional[float], now: datetime
    ) -> Tuple[Optional[float], Optional[Dict[str, Any]]]:
        """
        Decide if we should pre-heat for the room's next warm period: its next
        schedule slot, or — for a room with no schedule — the start of the
        operating day. Returns (override_target, preheat_info) where
        override_target is None when no preheat is needed.
        """
        if current_temp is None:
            return None, None
        upcoming = self._next_schedule_slot(room, now) or self._next_operating_start(room, now)
        if not upcoming:
            return None, None

        upcoming_target = upcoming["temp"]
        # Already warm enough — nothing to do
        if current_temp >= upcoming_target:
            return None, None

        profile = self._get_room_profile(room)
        if not profile or not profile.get("w_per_k"):
            return None, {"reason": "no profile"}

        outdoor = None
        if self._weather is not None:
            try:
                outdoor = self._weather.get_outdoor_temperature()
            except Exception:
                pass
        if outdoor is None:
            return None, {"reason": "no outdoor reading"}

        try:
            from modules.thermal_profile import compute_preheat
            from modules.solar_gain import solar_gain_window

            # Reduces lead time on sunny mornings. Degrades to no-solar without
            # the weather service or window geometry.
            solar_gain_w: Optional[float] = None
            solar_has_orientation = False
            solar_shortwave_measured = False
            if self._weather is not None:
                try:
                    shortwave = self._weather.get_solar_irradiance()
                    cloud_frac = self._weather.get_cloud_fraction() or 0.0
                    lat = getattr(self._weather, "latitude", None)
                    lon = getattr(self._weather, "longitude", None)
                    if lat is not None and lon is not None:
                        sgw = solar_gain_window(
                            room_config=room,
                            lat=lat,
                            lon=lon,
                            duration_minutes=int(upcoming["minutes_until"]),
                            shortwave_wm2=shortwave,
                            cloud_fraction=cloud_frac,
                        )
                        solar_gain_w = sgw.average_watts
                        solar_has_orientation = sgw.has_orientation_data
                        solar_shortwave_measured = shortwave is not None
                except Exception as sg_err:
                    logger.debug(f"solar_gain_window failed for {room['id']}: {sg_err}")

            est = compute_preheat(
                room_id=room["id"],
                from_temp_c=current_temp,
                to_temp_c=upcoming_target,
                outdoor_temp_c=outdoor,
                w_per_k=profile["w_per_k"],
                tau_seconds=profile.get("tau_seconds"),
                radiator_watts_effective=profile.get("radiator_watts"),
                confidence_in=profile.get("confidence", "low"),
                max_minutes=PREHEAT_LOOKAHEAD_MAX_MIN,
                solar_gain_w=solar_gain_w,
                solar_has_orientation=solar_has_orientation,
                solar_shortwave_measured=solar_shortwave_measured,
            )
        except Exception as e:
            logger.debug(f"compute_preheat failed for {room['id']}: {e}")
            return None, {"reason": "compute failed"}

        info = {
            "upcoming_target": upcoming_target,
            "upcoming_in_minutes": round(upcoming["minutes_until"], 1),
            "minutes_needed": est.minutes_needed,
            "reachable": est.reachable,
            "confidence": est.confidence,
            "preheating": False,
            "solar_gain_w": est.solar_gain_w,
            "minutes_saved_by_solar": est.minutes_saved_by_solar,
            "solar_confidence": est.solar_confidence,
        }

        if not est.reachable or est.minutes_needed is None:
            return None, info

        # Apply safety margin — start a bit earlier than the model thinks
        margin_minutes = est.minutes_needed * PREHEAT_SAFETY_MARGIN
        if margin_minutes >= upcoming["minutes_until"]:
            info["preheating"] = True
            return float(upcoming_target), info

        return None, info

    async def _apply_receiver(self, circuit: dict, should_call: bool) -> Dict[str, Any]:
        """
        Control the receiver based on circuit config.

        receiver_command modes (from config):
          - "thermostat" : sends system_mode heat/off via 0x0201 handler
          - "switch"     : sends on/off via OnOff cluster (relay-type receivers)

        Idempotent — only sends if command differs from last sent.

        Hive receiver special case
        --------------------------
        For SLR1c/SLR1b ("Hive receivers"), the HVAC handler's
        set_target_temperature(temp) issues an atomic 4-attribute write:
            system_mode = heat
            temp_setpoint_hold = 1
            temp_setpoint_hold_duration = 0xFFFF
            occupied_heating_setpoint = temp
        """
        ieee = circuit.get("receiver_ieee")
        if not ieee:
            return {"sent": False, "reason": "no receiver configured"}

        mode = str(circuit.get("receiver_command", "thermostat")).lower()
        # Mirrors the "SLR"/"RECEIVER" check in the HVAC handler, so controller
        # and handler agree on which write protocol is in play.
        is_hive_receiver = False
        dev = None
        try:
            devs = self._snapshot_devices()
            dev = devs.get(ieee)
            if dev is not None:
                # device may be a wrapper or a dict, depending on caller
                model_str = (
                        getattr(dev, "model", None)
                        or (dev.get("model") if isinstance(dev, dict) else None)
                        or ""
                )
                model_upper = str(model_str).upper()
                is_hive_receiver = "SLR" in model_upper or "RECEIVER" in model_upper
        except Exception as e:
            logger.debug(f"hive-receiver detection failed for {ieee}: {e}")

        if mode == "thermostat":
            target_command = "system_mode"
            target_value = "heat" if should_call else "off"
            display = f"system_mode → {target_value}"
            # High setpoint when calling so the receiver's comparator fires the
            # boiler, low when standing down so it does not fight us. Override:
            # circuit.receiver_call_setpoint / _idle_setpoint
            call_sp = float(circuit.get("receiver_call_setpoint", 30.0))
            idle_sp = float(circuit.get("receiver_idle_setpoint", 7.0))
            target_setpoint = call_sp if should_call else idle_sp
        else:
            target_command = "on" if should_call else "off"
            target_value = None
            display = target_command

        endpoint = circuit.get("receiver_endpoint")

        # Receiver health (docs/heating-controller.md, "Receiver health"): a
        # Hive receiver that keeps failing is retried on a back-off instead of
        # every tick, and one that has gone quiet raises an early warning.
        if is_hive_receiver and not self.dry_run:
            health = get_receiver_health()
            health.check_silence(ieee, circuit.get("name"))
            if not health.retry_due(ieee):
                wait = max(0, int((health.next_retry_at(ieee) or 0) - time.time()))
                return {"sent": False, "reason": "receiver_backoff",
                        "command": display, "retry_in_sec": wait,
                        "health": health.snapshot(ieee)}

        # Stall recovery: a heat call never seen confirmed after
        # RECEIVER_STALL_RECOVERY_SEC gets an explicit off so the device
        # re-evaluates (bounce off->heat). Once confirmed, a later report is
        # not a stall.
        if mode == "thermostat" and should_call and dev is not None and not self.dry_run:
            prev = self._last_command.get(ieee)
            if prev and prev[0] == "system_mode" and prev[1] == "heat":
                rx_state = _device_state(dev)
                actual_mode = str(rx_state.get("system_mode", "")).lower()
                if actual_mode in HEAT_MODES:
                    self._receiver_confirmed[ieee] = True
                stall_age = time.time() - prev[2]
                if (not self._receiver_confirmed.get(ieee)
                        and stall_age > RECEIVER_STALL_RECOVERY_SEC):
                    logger.warning(
                        f"Receiver '{circuit['name']}' ({ieee}) stall: "
                        f"commanded heat {stall_age / 60:.1f} min ago, never "
                        f"confirmed (mode={actual_mode!r}). Bouncing off→heat."
                    )
                    resp = await self._throttled_send(ieee, "system_mode", "off",
                                                      endpoint_id=endpoint)
                    if not _send_ok(resp):
                        return {"sent": False, "error": _send_error(resp),
                                "command": "system_mode → off (stall bounce)"}
                    self._last_command[ieee] = ("system_mode", "off", time.time())
                    self._last_command.pop(f"{ieee}:setpoint", None)
                    return {
                        "sent": True,
                        "command": "system_mode → off (stall bounce)",
                        "stall_recovery": True,
                    }

        last = self._last_command.get(ieee)
        if last and last[0] == target_command and last[1] == target_value:
            return {"sent": False, "reason": "unchanged", "command": display}

        if self.dry_run:
            logger.info(f"[DRY-RUN] Would send receiver '{circuit['name']}' ({ieee}) → {display}")
            self._last_command[ieee] = (target_command, target_value, time.time())
            return {"sent": True, "command": display, "dry_run": True}

        # For Hive calling for heat: set_target_temperature atomically writes
        # system_mode=heat + hold=1 + duration=0xFFFF + setpoint — don't send mode separately.
        skip_mode_send = (
                mode == "thermostat"
                and should_call
                and is_hive_receiver
        )
        # Hive off: set_hvac_mode atomically writes system_mode=off + hold + frost
        # setpoint. set_target_temperature would wrongly add system_mode=heat.
        skip_setpoint_send = (
                mode == "thermostat"
                and not should_call
                and is_hive_receiver
        )

        # 1) Push setpoint first (only in thermostat mode, not Hive turn-off)
        if mode == "thermostat" and not skip_setpoint_send:
            last_sp = self._last_command.get(f"{ieee}:setpoint")
            # Hive on: the write atomically carries system_mode=heat, so it
            # must fire even when the setpoint value is unchanged.
            if not last_sp or last_sp[0] != target_setpoint or skip_mode_send:
                resp = await self._throttled_send(ieee, "temperature", target_setpoint,
                                                  endpoint_id=endpoint)
                if not _send_ok(resp):
                    err = _send_error(resp)
                    # A Hive receiver's failures are surfaced once by the
                    # receiver health alert, not as an error per retry.
                    (logger.warning if is_hive_receiver else logger.error)(
                        f"Receiver '{circuit['name']}' setpoint write failed: {err}")
                    return {"sent": False, "error": err, "command": display}
                self._last_command[f"{ieee}:setpoint"] = (target_setpoint, time.time())
                logger.info(
                    f"Receiver '{circuit['name']}' setpoint → {target_setpoint}°C"
                    + (" (atomic mode+hold included)" if skip_mode_send else "")
                )
        # 2) Then push mode / on-off — unless the atomic setpoint write
        # already handled it (Hive call-for-heat case).
        if skip_mode_send:
            self._last_command[ieee] = (target_command, target_value, time.time())
            self._receiver_confirmed.pop(ieee, None)
            logger.info(
                f"Receiver '{circuit['name']}' ({ieee}) → "
                f"{display} (sent atomically with setpoint)"
            )
            return {
                "sent": True,
                "command": display,
                "setpoint": target_setpoint,
                "atomic": True,
            }
        resp = await self._throttled_send(ieee, target_command, target_value,
                                          endpoint_id=endpoint)
        if not _send_ok(resp):
            err = _send_error(resp)
            (logger.warning if is_hive_receiver else logger.error)(
                f"Receiver command failed ({display}): {err}")
            return {"sent": False, "error": err, "command": display}
        self._last_command[ieee] = (target_command, target_value, time.time())
        self._receiver_confirmed.pop(ieee, None)
        logger.info(f"Receiver '{circuit['name']}' ({ieee}) → {display}")
        return {
            "sent": True,
            "command": display,
            "setpoint": target_setpoint if mode == "thermostat" else None,
        }

    async def _apply_trvs(self, room: dict, decision: RoomDecision,
                          circuit_calling: bool) -> List[Dict]:
        """
        Decide and apply TRV setpoints per room status:
          - cold:     setpoint = target, or target + ADVISORY_OPEN_BOOST_C when
                      an advisory external sensor is judging the room
          - ontarget: setpoint = target  (idle)
          - hot / contact_open: below the room temperature (force-close),
                      whether or not the circuit is calling
        Every setpoint is floored at the TRV's configured min_setpoint.
        """
        actions = []
        target = decision.target_temp
        if target is None:
            return actions

        # When forcing closed we use the *room* temperature (external if present);
        # that's more defensible than the TRV's own hot-pipe reading.
        room_temp = decision.current_temp
        trv_cfg = {t["ieee"]: t for t in (room.get("trvs") or []) if isinstance(t, dict)}
        boost = (decision.status == "cold"
                 and decision.temp_source == "external"
                 and room.get("external_temp_mode") == "advisory")

        for trv in decision.trvs:
            ieee = trv["ieee"]
            current_temp = trv.get("current_temp")
            current_sp = trv.get("current_setpoint")

            min_sp = _as_float(
                (trv_cfg.get(ieee) or {}).get("min_setpoint"), 5.0)
            if decision.status in ("hot", "contact_open"):
                reference = room_temp if room_temp is not None else current_temp
                if reference is None:
                    intended = round(target, 1)
                    action = "track_target"
                else:
                    # Use whichever is lower: target-margin or room-margin.
                    # Both well below current_temp so the valve definitely closes.
                    offset = FORCE_CLOSE_OFFSET
                    by_room = reference - offset
                    by_target = target - offset
                    intended = round(max(min_sp, min(by_room, by_target)), 1)
                    action = "force_close"
            elif boost:
                intended = round(min(TRV_MAX_SETPOINT,
                                     max(min_sp, target + ADVISORY_OPEN_BOOST_C)), 1)
                action = "open_boost"
            else:
                intended = round(max(min_sp, target), 1)
                action = "track_target"

            # Skip if not online
            if not trv.get("online"):
                actions.append({
                    "ieee": ieee, "action": "skip", "reason": "offline",
                    "target_setpoint": intended, "current_setpoint": current_sp,
                })
                continue

            # Skip if already close enough
            if current_sp is not None and abs(current_sp - intended) < MIN_SETPOINT_DELTA:
                actions.append({
                    "ieee": ieee, "action": "skip", "reason": "already_set",
                    "target_setpoint": intended, "current_setpoint": current_sp,
                })
                continue

            # Cooldown check
            last = self._last_command.get(ieee)
            now = time.time()
            if last and last[0] == "temperature" and last[1] == intended \
                    and (now - last[2]) < COMMAND_COOLDOWN_SEC:
                actions.append({
                    "ieee": ieee, "action": "skip", "reason": "cooldown",
                    "target_setpoint": intended, "current_setpoint": current_sp,
                })
                continue

            # Send command
            if self.dry_run:
                logger.info(
                    f"[DRY-RUN] Would set TRV {trv['name']} ({ieee}) → "
                    f"{intended}°C ({action}, room {decision.status}, "
                    f"src={decision.temp_source})"
                )
                self._last_command[ieee] = ("temperature", intended, now)
                actions.append({
                    "ieee": ieee, "action": action, "sent": True, "dry_run": True,
                    "target_setpoint": intended, "current_setpoint": current_sp,
                })
                continue

            resp = await self._throttled_send(ieee, "temperature", intended)
            if not _send_ok(resp):
                err = _send_error(resp)
                logger.error(f"TRV command failed for {ieee}: {err}")
                actions.append({
                    "ieee": ieee, "action": action, "sent": False, "error": err,
                    "target_setpoint": intended, "current_setpoint": current_sp,
                })
                continue
            self._last_command[ieee] = ("temperature", intended, now)
            logger.info(
                f"TRV {trv['name']} ({ieee}) → {intended}°C "
                f"({action}, room {decision.status}, src={decision.temp_source})"
            )
            actions.append({
                "ieee": ieee, "action": action, "sent": True,
                "target_setpoint": intended, "current_setpoint": current_sp,
            })

        return actions

    async def _apply_all_trv_config(self):
        """Apply window_detection / child_lock / valve_detection for every configured TRV."""
        for c in self.circuits:
            for r in c["rooms"]:
                for t in r["trvs"]:
                    if t["ieee"] in self._trv_config_applied:
                        continue
                    await self.apply_trv_config(t["ieee"])

    async def apply_trv_config(self, ieee: str) -> Dict[str, Any]:
        """
        Apply persistent Aqara-cluster settings for a single TRV.
        Reads current device state first; skips writes where value already matches.
        Safe to call repeatedly.
        """
        loc = self.find_trv(ieee)
        if not loc:
            return {"success": False, "error": "TRV not in controller config"}
        _, room, trv = loc

        results: Dict[str, Any] = {"ieee": ieee, "sent": {}, "skipped": {}, "failed": {}}

        # Try to read current device state first so we can skip no-op writes.
        # Falls back to state cache if direct read isn't possible (sleepy device).
        dev = (self._get_devices() or {}).get(ieee)
        current_state = _device_state(dev) if dev is not None else {}

        # Map: config key → (command name, current state key, expected-type coerce)
        config_attrs = (
            ("window_detection", "window_detection", "window_detection"),
            ("child_lock",       "child_lock",       "child_lock"),
            ("valve_detection",  "valve_detection",  "valve_detection"),
        )

        for cfg_key, command, state_key in config_attrs:
            desired = trv.get(cfg_key)
            if desired is None:
                results["skipped"][cfg_key] = "not configured"
                continue
            # A setting the valve doesn't have is not a failure to retry.
            if not _supports(dev, command):
                results["skipped"][cfg_key] = "not supported by this device"
                continue

            current = current_state.get(state_key)
            # State values may be bool, int, or None
            if current is not None and bool(current) == bool(desired):
                results["skipped"][cfg_key] = f"already {bool(desired)}"
                continue

            if self.dry_run:
                logger.info(f"[DRY-RUN] Would set TRV {ieee} {cfg_key} = {desired}")
                results["sent"][cfg_key] = {"value": bool(desired), "dry_run": True}
                continue

            resp = await self._throttled_send(ieee, command, 1 if desired else 0)
            if _send_ok(resp):
                results["sent"][cfg_key] = {"value": bool(desired)}
            else:
                logger.error(f"TRV {ieee} {cfg_key} write failed: {_send_error(resp)}")
                results["failed"][cfg_key] = _send_error(resp)

        # The TRV's sensor mode follows the room: external only while the room
        # pushes it a temperature. Left external without a feed it regulates on
        # the last value pushed, forever. An unreported mode is only ever set
        # to external — a TRV that never had the feature is left alone.
        want_external = room.get("external_temp_mode") == "push"
        current_sensor = current_state.get("sensor_type")
        is_external = current_sensor in (1, "1", "external", True)
        if not _supports(dev, "sensor_type"):
            results["skipped"]["sensor_type"] = "not supported by this device"
        elif is_external == want_external or (current_sensor is None and not want_external):
            results["skipped"]["sensor_type"] = (
                "not reported" if current_sensor is None
                else f"already {'external' if is_external else 'internal'}")
        else:
            label = "external" if want_external else "internal"
            if self.dry_run:
                logger.info(f"[DRY-RUN] Would set TRV {ieee} sensor_type = {label}")
                results["sent"]["sensor_type"] = {"value": label, "dry_run": True}
            else:
                resp = await self._throttled_send(ieee, "sensor_type", 1 if want_external else 0)
                if _send_ok(resp):
                    logger.info(f"TRV {ieee}: sensor_type → {label}")
                    results["sent"]["sensor_type"] = {"value": label}
                else:
                    logger.error(f"TRV {ieee} sensor_type write failed: {_send_error(resp)}")
                    results["failed"]["sensor_type"] = _send_error(resp)

        # Only mark as applied if nothing failed — otherwise retry next time
        if not results["failed"]:
            self._trv_config_applied.add(ieee)
        results["success"] = not results["failed"]
        return results

    async def trigger_calibration(self, ieee: str) -> Dict[str, Any]:
        """
        One-shot: kick off motor calibration on an Aqara TRV.
        Takes ~2 minutes on the device side — status lives in state['motor_calibration'].
        """
        if not self.find_trv(ieee):
            return {"success": False, "error": "TRV not in controller config"}
        if self.dry_run:
            logger.info(f"[DRY-RUN] Would start calibration on TRV {ieee}")
            return {"success": True, "dry_run": True, "ieee": ieee}
        resp = await self._throttled_send(ieee, "motor_calibration", 1)
        if not _send_ok(resp):
            logger.error(f"TRV {ieee} calibration failed: {_send_error(resp)}")
            return {"success": False, "error": _send_error(resp)}
        logger.info(f"TRV {ieee}: motor calibration started")
        return {"success": True, "ieee": ieee}

    def update_trv_settings(self, ieee: str, updates: Dict[str, Any]) -> bool:
        """
        In-memory update of a single TRV's config. Persistence is the caller's job
        (routes save to config.yaml). Returns True if TRV found and updated.
        """
        loc = self.find_trv(ieee)
        if not loc:
            return False
        _, _, trv = loc
        for k in ("window_detection", "child_lock", "valve_detection"):
            if k in updates:
                trv[k] = _as_bool(updates[k], trv.get(k))
        if "min_setpoint" in updates:
            v = _as_float(updates["min_setpoint"])
            if v is None:
                trv.pop("min_setpoint", None)
            else:
                trv["min_setpoint"] = v
        # Force re-apply on next sweep
        self._trv_config_applied.discard(ieee)
        return True

    async def _push_external_temps_once(self):
        """
        For every room in push mode, read the sensor's current temperature and
        forward it to each Aqara TRV in the room. Skips pushes that are
        redundant (same reading within EXT_TEMP_PUSH_MIN_DELTA of last push).
        """
        devices = self._snapshot_devices()
        # Same reason as _tick_body: the staleness check below is a DuckDB read
        # and this coroutine runs on the shared loop (see `_on_event_loop`).
        await prewarm_freshness(_freshness_ieees(self.circuits))
        now_ts = time.time()

        for c in self.circuits:
            for room in c["rooms"]:
                if room.get("external_temp_mode") != "push":
                    continue
                sensor_ieee = room.get("temperature_sensor_ieee")
                if not sensor_ieee:
                    continue
                sensor_dev = devices.get(sensor_ieee)
                if sensor_dev is None:
                    logger.debug(f"Room {room['id']}: sensor {sensor_ieee} not in device registry")
                    continue
                sensor_temp = _pick_temperature(_device_state(sensor_dev))
                if sensor_temp is None:
                    logger.debug(f"Room {room['id']}: sensor {sensor_ieee} has no temperature")
                    continue

                # Never forward a stale reading: a TRV in external mode regulates
                # on whatever was pushed last.
                if _query_last_report_age is not None:
                    last_report_ts = _last_temperature_ts(sensor_ieee)
                    threshold_sec = _device_freshness(room, sensor_dev, sensor_ieee)["threshold_sec"]
                    if last_report_ts is None or (now_ts - last_report_ts) > threshold_sec:
                        last_warn = _push_stale_warned.get(sensor_ieee, 0.0)
                        if (now_ts - last_warn) >= _STALE_WARN_INTERVAL_SEC:
                            _push_stale_warned[sensor_ieee] = now_ts
                            age_txt = (
                                f"last report {int((now_ts - last_report_ts) / 60)} min ago"
                                if last_report_ts is not None
                                else f"no reports in {FRESHNESS_LOOKBACK_HOURS}h"
                            )
                            logger.warning(
                                f"Room {room['id']}: skipping external-temp push — "
                                f"sensor {sensor_ieee} is stale ({age_txt}, "
                                f"threshold {int(threshold_sec / 60)} min)"
                            )
                        continue
                    elif sensor_ieee in _push_stale_warned:
                        del _push_stale_warned[sensor_ieee]

                interval = room.get("external_temp_push_interval_sec",
                                    DEFAULT_EXT_TEMP_PUSH_INTERVAL_SEC)

                for trv in room["trvs"]:
                    ieee = trv["ieee"]
                    last = self._last_ext_push.get(ieee)
                    if last is not None:
                        last_temp, last_ts = last
                        fresh_enough = (now_ts - last_ts) < interval
                        tiny_change = abs(sensor_temp - last_temp) < EXT_TEMP_PUSH_MIN_DELTA
                        if fresh_enough and tiny_change:
                            continue

                    # write_fail_streak is maintained by the device command
                    # executor; any successful write resets it.
                    trv_dev = devices.get(ieee)
                    if not _supports(trv_dev, "external_temp"):
                        continue
                    streak = getattr(trv_dev, "write_fail_streak", 0) if trv_dev is not None else 0
                    if streak >= EXT_PUSH_FAIL_STREAK_THRESHOLD:
                        backoff = min(
                            interval * (2 ** (streak - EXT_PUSH_FAIL_STREAK_THRESHOLD + 1)),
                            EXT_PUSH_BACKOFF_MAX_SEC,
                        )
                        since_attempt = now_ts - self._ext_push_attempt.get(ieee, 0.0)
                        if since_attempt < backoff:
                            continue
                        logger.info(
                            f"TRV {ieee}: retrying external-temp push after "
                            f"{int(since_attempt)}s backoff "
                            f"({streak} consecutive write failures)"
                        )

                    if self.dry_run:
                        logger.info(
                            f"[DRY-RUN] Would push external temp {sensor_temp:.2f}°C "
                            f"→ TRV {ieee} (room {room['id']})"
                        )
                        self._last_ext_push[ieee] = (sensor_temp, now_ts)
                        continue

                    try:
                        self._ext_push_attempt[ieee] = now_ts
                        resp = await self._throttled_send(ieee, "external_temp", sensor_temp)
                        succeeded = isinstance(resp, dict) and resp.get("success", False)
                        err = resp.get("error", "") if isinstance(resp, dict) else ""

                        if "NCP" in err or "ACK_TIMEOUT" in err:
                            logger.error(
                                "NCP failure detected — aborting heating tick to "
                                "allow radio recovery"
                            )
                            return  # exit _push_external_temps_once entirely

                        if succeeded:
                            self._last_ext_push[ieee] = (sensor_temp, now_ts)
                            logger.info(
                                f"TRV {ieee}: pushed external temp {sensor_temp:.2f}°C "
                                f"(room {room['id']})"
                            )
                        else:
                            err = resp.get("error", "unknown") if isinstance(resp, dict) else "no response"
                            logger.warning(
                                f"TRV {ieee}: external temp push rejected ({err})"
                            )
                            # On NCP failure, abort the rest of this cycle
                            # — radio needs time to recover, further writes will stack failures
                            if "NCP" in err or "ACK_TIMEOUT" in err:
                                logger.warning(
                                    "Aborting remaining external-temp pushes for this cycle "
                                    "— radio needs recovery time"
                                )
                                return
                    except Exception as e:
                        logger.warning(f"TRV {ieee}: external temp push failed: {e}")
                        return

                    # Small yield between TRVs so radio doesn't choke on back-to-back writes
                    await asyncio.sleep(0.5)
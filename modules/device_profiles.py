# modules/device_profiles.py
"""
Device Profiles — unified Zigbee + Matter device modelling framework.

A profile is a protocol-agnostic JSON description of a device model; the same
schema covers both. Supersedes device_overrides.py and matter_definitions.py.
Schema, storage layout and lookup precedence: docs/device-profiles.md.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("modules.device_profiles")

# Paths

DATA_DIR             = os.environ.get("ZMM_DATA_DIR", "./data")
USER_PROFILES_DIR    = os.path.join(DATA_DIR, "device_profiles")
BUNDLED_PROFILES_DIR = os.path.join(DATA_DIR, "community_profiles")
# ZMM quirk entries ship in the image, beside the code: data/ is a host mount
# and would hide anything the image put there.
ZMM_QUIRKS_DIR       = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                    "zmm_quirks")
IEEE_OVERRIDES_FILE  = os.path.join(DATA_DIR, "ieee_overrides.json")

# Legacy files — read once at startup for migration
LEGACY_OVERRIDES_FILE       = os.path.join(DATA_DIR, "device_overrides.json")
LEGACY_MATTER_DEFS_DIR      = os.path.join(DATA_DIR, "..", "config", "matter_definitions")

SCHEMA_VERSION = 1


# Canonical device types

DEVICE_TYPES: Dict[str, Dict[str, Any]] = {
    "contact_sensor":     {"label": "Contact sensor",     "capabilities": ["contact", "battery"]},
    "motion_sensor":      {"label": "Motion sensor",      "capabilities": ["motion", "battery"]},
    "temperature_sensor": {"label": "Temperature sensor", "capabilities": ["temperature", "battery"]},
    "humidity_sensor":    {"label": "Humidity sensor",    "capabilities": ["humidity", "battery"]},
    "leak_sensor":        {"label": "Leak sensor",        "capabilities": ["water_leak", "battery"]},
    "smoke_sensor":       {"label": "Smoke sensor",       "capabilities": ["smoke", "battery"]},
    "vibration_sensor":   {"label": "Vibration sensor",   "capabilities": ["vibration", "battery"]},
    "button":             {"label": "Button / remote",    "capabilities": ["button", "battery"]},
    "rotary":             {"label": "Rotary controller",  "capabilities": ["rotary", "battery"]},
    "switch":             {"label": "Switch / relay",     "capabilities": ["on_off"]},
    "dimmer":             {"label": "Dimmer",             "capabilities": ["on_off", "brightness"]},
    "light":              {"label": "Light",              "capabilities": ["on_off", "brightness", "color_temp"]},
    "color_light":        {"label": "Colour light",       "capabilities": ["on_off", "brightness", "color"]},
    "plug":               {"label": "Smart plug",         "capabilities": ["on_off", "power"]},
    "thermostat":         {"label": "Thermostat",         "capabilities": ["thermostat", "temperature"]},
    "trv":                {"label": "Radiator valve",     "capabilities": ["thermostat", "temperature", "battery"]},
    "blind":              {"label": "Blind / cover",      "capabilities": ["cover"]},
    "lock":               {"label": "Lock",               "capabilities": ["lock", "battery"]},
    "generic":            {"label": "Generic",            "capabilities": []},
}


# Mapping from a capability name to a Home Assistant MQTT discovery component.
# Used by the discovery generator. Multiple caps can map to the same component
# with different ``object_id`` values.
CAPABILITY_TO_HA = {
    "contact":     {"component": "binary_sensor"},
    "motion":      {"component": "binary_sensor"},
    "water_leak":  {"component": "binary_sensor"},
    "smoke":       {"component": "binary_sensor"},
    "vibration":   {"component": "binary_sensor"},
    "temperature": {"component": "sensor"},
    "humidity":    {"component": "sensor"},
    "battery":     {"component": "sensor"},
    "power":       {"component": "sensor"},
    "voltage":     {"component": "sensor"},
    "current":     {"component": "sensor"},
    "illuminance": {"component": "sensor"},
    "pressure":    {"component": "sensor"},
    "on_off":      {"component": "switch"},
    "brightness":  {"component": "light"},
    "color_temp":  {"component": "light"},
    "color":       {"component": "light"},
    "cover":       {"component": "cover"},
    "lock":        {"component": "lock"},
    "thermostat":  {"component": "climate"},
    "button":      {"component": "device_automation"},
    "rotary":      {"component": "device_automation"},
}


_HEX_RE = re.compile(r"^0x([0-9A-Fa-f]+)$")


def _to_int(v: Any) -> Optional[int]:
    """Accept '0x0006', '6', 6, or None and return int or None."""
    if v is None or v == "":
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str):
        s = v.strip()
        m = _HEX_RE.match(s)
        if m:
            return int(m.group(1), 16)
        try:
            return int(s, 0)
        except ValueError:
            return None
    return None


def _safe_id(s: str) -> str:
    """Filename-safe profile id."""
    return re.sub(r"[^A-Za-z0-9._-]+", "_", str(s)).strip("_")


def _now() -> int:
    return int(time.time())


# Profile validation / normalisation

def normalise_profile(p: Dict[str, Any]) -> Dict[str, Any]:
    """
    Make a profile dict canonical. Idempotent. Never raises — invalid bits
    are dropped with a debug log so the rest of the app keeps working.
    """
    out: Dict[str, Any] = {}
    out["schema_version"] = int(p.get("schema_version") or SCHEMA_VERSION)

    pid = p.get("id") or p.get("profile_id") or ""
    out["id"] = _safe_id(pid) if pid else ""

    protocol = (p.get("protocol") or "zigbee").lower()
    if protocol not in ("zigbee", "matter"):
        protocol = "zigbee"
    out["protocol"] = protocol

    # match
    match_in = p.get("match") or {}
    out["match"] = {
        "model":        str(match_in.get("model") or p.get("model") or "").strip(),
        "manufacturer": str(match_in.get("manufacturer") or p.get("manufacturer") or "").strip(),
        "vendor_id":    _to_int(match_in.get("vendor_id") or p.get("vendor_id")),
        "product_id":   match_in.get("product_id") or p.get("product_id") or None,
    }

    # device type
    dt = p.get("device_type") or "generic"
    if dt not in DEVICE_TYPES:
        logger.debug(f"Unknown device_type {dt!r} in profile {out['id']!r}, defaulting to generic")
        dt = "generic"
    out["device_type"] = dt

    # capabilities (free-form list of strings; defaults from device_type)
    caps = p.get("capabilities")
    if not isinstance(caps, list) or not caps:
        caps = list(DEVICE_TYPES[dt]["capabilities"])
    out["capabilities"] = sorted({str(c) for c in caps if c})

    # endpoints
    eps_out: Dict[str, Dict[str, Any]] = {}
    for ep_key, ep_val in (p.get("endpoints") or {}).items():
        if not isinstance(ep_val, dict):
            continue
        try:
            ep_id = int(ep_key)
        except (TypeError, ValueError):
            continue
        clusters_out: Dict[str, Dict[str, Any]] = {}
        for cl_key, cl_val in (ep_val.get("clusters") or {}).items():
            cl_id = _to_int(cl_key)
            if cl_id is None or not isinstance(cl_val, dict):
                continue
            cluster_norm: Dict[str, Any] = {"attributes": {}, "commands": {}}
            for a_key, a_val in (cl_val.get("attributes") or {}).items():
                a_id = _to_int(a_key)
                if a_id is None:
                    continue
                if isinstance(a_val, str):
                    a_val = {"name": a_val}
                if not isinstance(a_val, dict):
                    continue
                cluster_norm["attributes"][f"0x{a_id:04X}"] = _normalise_attr_mapping(a_val)
            for c_key, c_val in (cl_val.get("commands") or {}).items():
                c_id = _to_int(c_key)
                if c_id is None or not isinstance(c_val, dict):
                    continue
                cluster_norm["commands"][f"0x{c_id:02X}"] = {
                    "name":    str(c_val.get("name") or ""),
                    "args":    list(c_val.get("args") or []),
                    "expose":  bool(c_val.get("expose", False)),
                }
            clusters_out[f"0x{cl_id:04X}"] = cluster_norm
        eps_out[str(ep_id)] = {
            "role":     str(ep_val.get("role") or "primary"),
            "label":    str(ep_val.get("label") or ""),
            "group":    str(ep_val.get("group") or ""),
            "clusters": clusters_out,
        }
        if ep_val.get("kind") in ("light", "switch"):   # endpoint-classification.md
            eps_out[str(ep_id)]["kind"] = ep_val["kind"]
        if valid_metering(ep_val.get("metering")):     # device-profiles.md §7
            eps_out[str(ep_id)]["metering"] = ep_val["metering"]
        if ep_val.get("actions") == "multistate":
            eps_out[str(ep_id)]["actions"] = "multistate"
    out["endpoints"] = eps_out

    # actions
    actions_out: List[Dict[str, Any]] = []
    for a in (p.get("actions") or []):
        if not isinstance(a, dict):
            continue
        ep = _to_int(a.get("ep"))
        cl = _to_int(a.get("cluster"))
        cmd = _to_int(a.get("command"))
        writes = a.get("writes") or []
        if ep is None or cl is None:
            continue
        if cmd is None and not writes:
            continue
        norm_writes: List[Dict[str, Any]] = []
        for w in writes:
            if not isinstance(w, dict):
                continue
            w_ep = _to_int(w.get("ep")) if "ep" in w else ep
            w_cl = _to_int(w.get("cluster")) if "cluster" in w else cl
            w_attr = _to_int(w.get("attr"))
            if w_ep is None or w_cl is None or w_attr is None:
                continue
            w_mfr = _to_int(w.get("mfr"))
            norm_writes.append({
                "ep":      w_ep,
                "cluster": f"0x{w_cl:04X}",
                "attr":    f"0x{w_attr:04X}",
                "value":   w.get("value"),
                "type":    w.get("type") or None,
                **({"mfr": f"0x{w_mfr:04X}"} if w_mfr else {}),
            })
        actions_out.append({
            "id":      str(a.get("id") or f"action_{len(actions_out)}"),
            "label":   str(a.get("label") or a.get("id") or "Action"),
            "ep":      ep,
            "cluster": f"0x{cl:04X}",
            "command": f"0x{cmd:02X}" if cmd is not None else None,
            "args":    list(a.get("args") or []),
            "writes":  norm_writes,
            "atomic":  bool(a.get("atomic", len(norm_writes) > 1)),
        })
    out["actions"] = actions_out

    # reporting
    reporting_out: List[Dict[str, Any]] = []
    for r in (p.get("reporting") or []):
        if not isinstance(r, dict):
            continue
        ep = _to_int(r.get("ep"))
        cl = _to_int(r.get("cluster"))
        at = _to_int(r.get("attr"))
        if ep is None or cl is None or at is None:
            continue
        num = lambda k, default: int(r[k]) if isinstance(r.get(k), (int, float)) \
            and not isinstance(r.get(k), bool) and 0 <= r[k] <= 0xFFFF else default
        row = {
            "ep":      ep,
            "cluster": f"0x{cl:04X}",
            "attr":    f"0x{at:04X}",
            "min":     num("min", 30),       # 0 is a value: report at once
            "max":     num("max", 600),
            "delta":   r.get("delta", 1),
        }
        # A maker's attribute zigpy has no definition for: its type and code
        # are what the configure request has to carry.
        mfr = _to_int(r.get("mfr"))
        if mfr:
            row["mfr"] = f"0x{mfr:04X}"
        if r.get("type") in SETTING_TYPES:
            row["type"] = r["type"]
        reporting_out.append(row)
    out["reporting"] = reporting_out

    # Attributes read when the profile is applied (at join), because the
    # device does not send them by itself until something asks.
    reads_out: List[Dict[str, Any]] = []
    for r in (p.get("reads") or []):
        if not isinstance(r, dict):
            continue
        ep, cl, at, mfr = (_to_int(r.get(k)) for k in ("ep", "cluster", "attr", "mfr"))
        if ep is None or cl is None or at is None:
            continue
        reads_out.append({"ep": ep, "cluster": f"0x{cl:04X}", "attr": f"0x{at:04X}",
                          **({"mfr": f"0x{mfr:04X}"} if mfr else {})})
    out["reads"] = reads_out

    # Friendly names for arbitrary state keys (Tuya datapoints, derived keys),
    # keyed by the literal key. Mirrors the per-device "state:<key>" learn
    # mappings so they can be promoted to model level and shared.
    sm_out: Dict[str, Any] = {}
    for k, v in (p.get("state_mappings") or {}).items():
        if isinstance(v, str):
            v = {"name": v}
        if isinstance(v, dict) and v.get("name"):
            sm_out[str(k)] = _normalise_attr_mapping(v)
    out["state_mappings"] = sm_out

    # command_actions — map a received cluster command (optionally a specific
    # payload) to a named `action`. Keyed by "<ep>/<cluster>/<cmd>[/<disc>]".
    ca_out: Dict[str, Any] = {}
    for k, v in (p.get("command_actions") or {}).items():
        if isinstance(v, str):
            v = {"name": v}
        if isinstance(v, dict) and v.get("name"):
            ca_out[str(k)] = {"name": str(v["name"])}
    out["command_actions"] = ca_out

    zmm = _normalise_zmm(p.get("zmm"))
    if zmm:
        out["zmm"] = zmm

    # ieee_overrides — legacy per-device mappings carried inside the profile
    # are unusual but supported for migration paths. Most live in the separate
    # ieee_overrides.json file.
    out["ieee_overrides"] = p.get("ieee_overrides") or {}

    meta = p.get("meta") or {}
    out["meta"] = {
        "author":     str(meta.get("author") or ""),
        "source":     str(meta.get("source") or "user"),
        "created_at": int(meta.get("created_at") or _now()),
        "updated_at": _now(),
    }
    return out


METERING_SCOPES = ("self", "device_total", "none")
# "measures:1,3": this EP's power reading is the load of EP1 and EP3 (the
# Aqara aeu002 reports socket 1 + USB on EP2, socket 2 on EP3).
MEASURES_RE = re.compile(r"measures:\d{1,3}(,\d{1,3}){0,7}")


def valid_metering(v: Any) -> bool:
    return v in METERING_SCOPES or (isinstance(v, str) and bool(MEASURES_RE.fullmatch(v)))


def measured_endpoints(v: Any) -> Optional[List[int]]:
    """The EPs a "measures:..." scope names, else None."""
    if isinstance(v, str) and MEASURES_RE.fullmatch(v):
        return sorted({int(x) for x in v.split(":", 1)[1].split(",")})
    return None
SETTING_TYPES = {"bool": 0x10, "uint8": 0x20, "uint16": 0x21, "uint32": 0x23, "int8": 0x28,
                 "int16": 0x29, "enum8": 0x30}
# An octet string whose last `bits` bits are on/off zones; the bytes before them
# are kept as the device last gave them (device-profiles.md §4, "Zones").
ZONES = "zones"


def _normalise_zmm(z: Any) -> Dict[str, Any]:
    """The ZMM entry block (docs/device-profiles.md §4). Facts only; anything
    malformed is dropped, never guessed."""
    if not isinstance(z, dict):
        return {}
    out: Dict[str, Any] = {}
    corrections = {str(k): str(v) for k, v in (z.get("corrections") or {}).items()
                   if k == "device_type" and v == "ignore"}
    if corrections:
        out["corrections"] = corrections
    if z.get("battery") == "voltage":       # reported % is useless: derive it
        out["battery"] = "voltage"

    measurements: Dict[str, Any] = {}
    for name, m in (z.get("measurements") or {}).items():
        if m is None:
            measurements[str(name)] = None          # known absent: never configure
            continue
        if not isinstance(m, dict):
            continue
        cl, at = _to_int(m.get("cluster")), _to_int(m.get("attr"))
        if cl is None or at is None:
            continue
        entry = {"cluster": f"0x{cl:04X}", "attr": f"0x{at:04X}"}
        if _to_int(m.get("ep")) is not None:
            entry["ep"] = _to_int(m.get("ep"))
        for k in ("multiplier", "divisor"):
            v = _to_int(m.get(k))
            if v:
                entry[k] = v
        for k in ("min", "max"):         # physical limits: measurement_sanity
            if isinstance(m.get(k), (int, float)) and not isinstance(m.get(k), bool):
                entry[k] = float(m[k])
        measurements[str(name)] = entry
    if measurements:
        out["measurements"] = measurements

    settings: List[Dict[str, Any]] = []
    for st in (z.get("settings") or []):
        if not isinstance(st, dict):
            continue
        sid, typ = str(st.get("id") or ""), str(st.get("type") or "")
        cl, at, mfr = _to_int(st.get("cluster")), _to_int(st.get("attr")), _to_int(st.get("mfr"))
        ep = st.get("ep")
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,39}", sid) or (typ not in SETTING_TYPES and typ != ZONES) \
                or cl is None or at is None or not (ep == "each" or _to_int(ep) is not None):
            continue
        bits = st.get("bits")
        # 48: the mask travels as a browser number, exact only to 2**53.
        if typ == ZONES and not (isinstance(bits, int) and not isinstance(bits, bool) and 1 <= bits <= 48):
            continue
        values = {str(k): str(v) for k, v in (st.get("values") or {}).items()
                  if _to_int(k) is not None}
        setting = {
            "id": sid, "label": str(st.get("label") or sid), "type": typ,
            "ep": "each" if ep == "each" else _to_int(ep),
            "cluster": f"0x{cl:04X}", "attr": f"0x{at:04X}",
            "mfr": f"0x{mfr:04X}" if mfr else None,
            "values": values, "description": str(st.get("description") or ""),
        }
        # A number the device stores scaled: 7.0 °C written as 700 is scale 100.
        for k in ("scale", "min", "max", "step"):
            v = st.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and (k != "scale" or v > 0):
                setting[k] = v
        if st.get("unit"):
            setting["unit"] = str(st["unit"])[:8]
        # Shown by name, never written: a control would be unsafe or mislead.
        if st.get("read_only") is True:
            setting["read_only"] = True
        # Which reading's report cadence this setting governs (device-profiles.md §4).
        for k in ("report_interval", "report_mode"):
            if re.fullmatch(r"[a-z][a-z_]{0,31}", str(st.get(k) or "")):
                setting[k] = st[k]
        if setting.get("report_mode"):
            setting["timed_values"] = [str(v) for v in (st.get("timed_values") or [])
                                       if _to_int(v) is not None]
        if typ == ZONES:
            setting["bits"] = bits
            for k in ("scale", "min", "max", "step", "unit"):
                setting.pop(k, None)
            setting["values"] = {}
        settings.append(setting)
    if settings:
        out["settings"] = settings

    tags: Dict[str, Any] = {}
    for key, spec in (z.get("struct_tags") or {}).items():      # Aqara 0xF7/0xDF blob tags
        # "0x05" is that tag in every blob; "0x00F7/0x05" in that blob only, for
        # a model whose blobs use one tag number for different things.
        blob, _, part = str(key).rpartition("/")
        tag, blob_id = _to_int(part), _to_int(blob) if blob else None
        if tag is None or not 0 <= tag <= 0xFFFF or (blob and blob_id is None):
            continue
        key = f"0x{blob_id:04X}/0x{tag:02X}" if blob else f"0x{tag:02X}"
        if spec is None:
            tags[key] = None
        elif isinstance(spec, dict) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", str(spec.get("name") or "")):
            scale = spec.get("scale", 1)
            tags[key] = {"name": spec["name"],
                                    "scale": scale if isinstance(scale, (int, float))
                                    and not isinstance(scale, bool) else 1}
    if tags:
        out["struct_tags"] = tags

    presses = {str(_to_int(k)): str(v) for k, v in (z.get("press_names") or {}).items()
               if _to_int(k) is not None and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", str(v))}
    if presses:
        out["press_names"] = presses          # button value -> action name, per model

    if z.get("reporting_only") is True:
        out["reporting_only"] = True        # the entry's rows are the whole setup (device-profiles.md §4)

    ev = z.get("evidence") or {}
    evidence = {k: [str(x) for x in ev.get(k) or [] if x] for k in ("probes", "verified_fw")
                if isinstance(ev.get(k), list)}
    if any(evidence.values()):
        out["evidence"] = evidence
    return out


def _normalise_attr_mapping(a: Dict[str, Any]) -> Dict[str, Any]:
    out = {"name": str(a.get("name") or "")}
    if "scale" in a:        out["scale"]        = a["scale"]
    if "unit" in a:         out["unit"]         = str(a.get("unit") or "")
    if "device_class" in a: out["device_class"] = str(a.get("device_class") or "")
    if "invert" in a:       out["invert"]       = bool(a.get("invert"))
    if "value_map" in a:    out["value_map"]    = dict(a.get("value_map") or {})
    if "state_topic" in a:  out["state_topic"]  = str(a.get("state_topic") or "")
    if "capability" in a:   out["capability"]   = str(a.get("capability") or "")
    return out


# Profile store

# Values the normaliser fills in when a profile says nothing: an overlay that
# holds one has not decided it, so the entry beneath it stands.
_UNSET = ("", None, "primary", "generic")


def _merge_by(base: List[Dict[str, Any]], top: List[Dict[str, Any]], key: str) -> List[Dict[str, Any]]:
    out = {x.get(key): x for x in base if isinstance(x, dict)}
    out.update({x.get(key): x for x in top if isinstance(x, dict)})
    return list(out.values())


def overlay_profile(base: Dict[str, Any], top: Dict[str, Any], _path: str = "") -> Dict[str, Any]:
    """`top` (a user's edit) laid over `base` (the shipped entry it was made
    from): what the user set wins, what they left unset keeps the entry's
    value. Settings and actions merge by id; a blob tag's null is a value (drop
    it), not unset."""
    out = dict(base)
    for k, v in top.items():
        path = f"{_path}.{k}" if _path else k
        if k not in base:
            out[k] = v
        elif isinstance(v, dict) and isinstance(base[k], dict):
            out[k] = dict(v) if _path.endswith("struct_tags") else overlay_profile(base[k], v, path)
        elif path == "zmm.settings" or path == "actions":
            out[k] = _merge_by(base[k] or [], v or [], "id")
        elif path == "capabilities":
            out[k] = sorted(set(base[k] or []) | set(v or []))
        elif isinstance(v, list):
            out[k] = v or base[k]
        elif _path.endswith("struct_tags") or v not in _UNSET:
            out[k] = v
    return out


class ProfileStore:
    """
    File-backed registry of device profiles.

    Thread-safe (one RLock guards all mutating operations).
    """

    def __init__(
            self,
            user_dir: str = USER_PROFILES_DIR,
            bundled_dir: str = BUNDLED_PROFILES_DIR,
            ieee_overrides_file: str = IEEE_OVERRIDES_FILE,
            zmm_dir: str = ZMM_QUIRKS_DIR,
    ):
        self._user_dir = user_dir
        self._bundled_dir = bundled_dir
        self._zmm_dir = zmm_dir
        self._ieee_file = ieee_overrides_file
        self._lock = threading.RLock()

        # In-memory caches
        self._profiles_user: Dict[str, Dict[str, Any]] = {}
        self._profiles_bundled: Dict[str, Dict[str, Any]] = {}
        self._ieee_pins: Dict[str, str] = {}            # ieee → profile_id
        self._ieee_mappings: Dict[str, Dict[str, Any]] = {}  # ieee → {cluster_mappings: {...}}

        os.makedirs(self._user_dir, exist_ok=True)
        os.makedirs(self._bundled_dir, exist_ok=True)

        self._load_all()
        self._maybe_migrate_legacy()

    # Disk I/O

    def _load_all(self):
        with self._lock:
            self._profiles_user    = self._load_dir(self._user_dir,    "user")
            self._profiles_bundled = self._load_dir(self._bundled_dir, "bundled")
            # Curated ZMM entries win over community ones; a user's own still wins.
            self._profiles_bundled.update(self._load_dir(self._zmm_dir, "zmm"))
            self._load_ieee_overrides()
        logger.info(
            f"ProfileStore loaded: {len(self._profiles_user)} user, "
            f"{len(self._profiles_bundled)} bundled (incl. ZMM entries), "
            f"{len(self._ieee_pins)} IEEE pins, "
            f"{len(self._ieee_mappings)} IEEE mappings"
        )

    def _load_dir(self, path: str, source: str) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        if not os.path.isdir(path):
            return out
        for name in os.listdir(path):
            if not name.endswith(".json"):
                continue
            full = os.path.join(path, name)
            try:
                with open(full, "r") as f:
                    raw = json.load(f)
                norm = normalise_profile(raw)
                norm["meta"]["source"] = source
                if not norm["id"]:
                    norm["id"] = _safe_id(os.path.splitext(name)[0])
                out[norm["id"]] = norm
            except Exception as e:
                logger.warning(f"Failed to load profile {full}: {e}")
        return out

    def _load_ieee_overrides(self):
        self._ieee_pins = {}
        self._ieee_mappings = {}
        if not os.path.exists(self._ieee_file):
            return
        try:
            with open(self._ieee_file, "r") as f:
                data = json.load(f)
            self._ieee_pins     = dict(data.get("pins") or {})
            self._ieee_mappings = dict(data.get("mappings") or {})
        except Exception as e:
            logger.error(f"Failed to load {self._ieee_file}: {e}")

    def _save_ieee_overrides(self):
        try:
            os.makedirs(os.path.dirname(self._ieee_file), exist_ok=True)
            tmp = self._ieee_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump({
                    "pins":     self._ieee_pins,
                    "mappings": self._ieee_mappings,
                }, f, indent=2)
            os.replace(tmp, self._ieee_file)
        except Exception as e:
            logger.error(f"Failed to save {self._ieee_file}: {e}")

    def _save_profile(self, profile: Dict[str, Any]):
        pid = profile["id"]
        path = os.path.join(self._user_dir, f"{pid}.json")
        tmp = path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(profile, f, indent=2, sort_keys=False)
            os.replace(tmp, path)
        except Exception as e:
            logger.error(f"Failed to save profile {pid}: {e}")

    # History: every overwrite or delete of a user profile keeps the version it
    # replaced, so a learned or imported entry can be rolled back.

    def _history_dir(self, profile_id: str) -> str:
        return os.path.join(self._user_dir, ".history", _safe_id(profile_id))

    def _archive(self, profile_id: str) -> None:
        old = self._profiles_user.get(profile_id)
        if old is None:
            return
        d = self._history_dir(profile_id)
        try:
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, f"{int(time.time() * 1000)}.json"), "w") as f:
                json.dump(old, f, indent=2)
        except Exception as e:
            logger.error(f"Failed to archive profile {profile_id}: {e}")

    def history(self, profile_id: str) -> List[Dict[str, Any]]:
        """Archived versions of a user profile, newest first."""
        d = self._history_dir(profile_id)
        if not os.path.isdir(d):
            return []
        stamps = sorted((int(n[:-5]) for n in os.listdir(d) if n.endswith(".json") and n[:-5].isdigit()),
                        reverse=True)
        return [{"version": ts, "saved_at": ts / 1000} for ts in stamps]

    def rollback(self, profile_id: str) -> Optional[Dict[str, Any]]:
        """Restore the version before the current one, or with none archived,
        drop the user profile so the shipped entry applies again."""
        with self._lock:
            versions = self.history(profile_id)
            if not versions:
                if profile_id in self._profiles_user:
                    del self._profiles_user[profile_id]
                    path = os.path.join(self._user_dir, f"{profile_id}.json")
                    if os.path.exists(path):
                        os.remove(path)
                return None
            path = os.path.join(self._history_dir(profile_id), f"{versions[0]['version']}.json")
            with open(path) as f:
                restored = normalise_profile(json.load(f))
            restored["meta"]["source"] = "user"
            self._profiles_user[restored["id"]] = restored
            self._save_profile(restored)
            os.remove(path)
        logger.info(f"Profile rolled back: {profile_id}")
        return restored

    # Legacy migration

    def _maybe_migrate_legacy(self):
        """
        Convert old data/device_overrides.json into new-style profiles +
        ieee_overrides.json the first time the new store loads. Safe to
        run repeatedly — only writes files that don't already exist.
        """
        if not os.path.exists(LEGACY_OVERRIDES_FILE):
            return
        try:
            with open(LEGACY_OVERRIDES_FILE, "r") as f:
                legacy = json.load(f)
        except Exception as e:
            logger.warning(f"Could not read legacy overrides: {e}")
            return

        legacy_defs = legacy.get("definitions") or {}
        legacy_ieee = legacy.get("ieee_overrides") or {}

        migrated_profiles = 0
        with self._lock:
            for key, defn in legacy_defs.items():
                # key was "model|manufacturer"
                parts = (key or "").split("|", 1)
                model = parts[0] if parts else ""
                manuf = parts[1] if len(parts) > 1 else ""
                pid = _safe_id(model) or _safe_id(key)
                if not pid or pid in self._profiles_user:
                    continue
                p = normalise_profile({
                    "id":           pid,
                    "protocol":     "zigbee",
                    "match":        {"model": model, "manufacturer": manuf},
                    "device_type":  "generic",
                    "endpoints":    {"1": {"clusters": defn.get("clusters") or {}}},
                    "meta":         {"source": "user", "author": "migrated"},
                })
                self._profiles_user[pid] = p
                self._save_profile(p)
                migrated_profiles += 1

            for ieee, payload in legacy_ieee.items():
                if ieee in self._ieee_mappings:
                    continue
                cm = payload.get("cluster_mappings") if isinstance(payload, dict) else None
                if cm:
                    self._ieee_mappings[ieee] = {"cluster_mappings": cm}

            if migrated_profiles or legacy_ieee:
                self._save_ieee_overrides()

        if migrated_profiles:
            logger.info(f"Migrated {migrated_profiles} legacy device_overrides definitions")

        # Migrate matter_definitions/*.json one-shot
        try:
            if os.path.isdir(LEGACY_MATTER_DEFS_DIR):
                for name in os.listdir(LEGACY_MATTER_DEFS_DIR):
                    if not name.endswith(".json"):
                        continue
                    full = os.path.join(LEGACY_MATTER_DEFS_DIR, name)
                    try:
                        with open(full, "r") as f:
                            raw = json.load(f)
                    except Exception:
                        continue
                    pid = _safe_id(raw.get("product_id") or raw.get("model") or os.path.splitext(name)[0])
                    if not pid or pid in self._profiles_user:
                        continue
                    p = normalise_profile({
                        "id":           pid,
                        "protocol":     "matter",
                        "match":        {
                            "vendor_id":    raw.get("vendor_id"),
                            "product_id":   raw.get("product_id"),
                            "model":        raw.get("model"),
                            "manufacturer": raw.get("manufacturer"),
                        },
                        "device_type":  raw.get("device_type") or "generic",
                        "endpoints":    raw.get("endpoints") or {},
                        "capabilities": raw.get("capabilities") or [],
                        "meta":         {"source": "user", "author": "migrated"},
                    })
                    with self._lock:
                        self._profiles_user[pid] = p
                        self._save_profile(p)
        except Exception as e:
            logger.debug(f"Matter legacy migration skipped: {e}")

    # Lookup

    def list_profiles(self, source: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock:
            out: List[Dict[str, Any]] = []
            if source in (None, "user"):
                out.extend(self._profiles_user.values())
            if source in (None, "bundled"):
                # Don't return bundled profile when a user profile of same id exists
                for pid, p in self._profiles_bundled.items():
                    if pid not in self._profiles_user:
                        out.append(p)
            return [dict(p) for p in out]

    def _effective(self, p: Dict[str, Any]) -> Dict[str, Any]:
        """A user profile saved over a shipped one (same id) is an edit of it:
        laid over it, so what the user's tools did not carry is not lost."""
        base = self._profiles_bundled.get(p.get("id"))
        if p.get("meta", {}).get("source") != "user" or base is None:
            return dict(p)
        return overlay_profile(base, p)

    def get_profile(self, profile_id: str) -> Optional[Dict[str, Any]]:
        if not profile_id:
            return None
        with self._lock:
            p = self._profiles_user.get(profile_id) or self._profiles_bundled.get(profile_id)
            return self._effective(p) if p else None

    def get_profile_for_device(
            self,
            *,
            ieee: str = "",
            protocol: str = "zigbee",
            model: str = "",
            manufacturer: str = "",
            vendor_id: Optional[int] = None,
            product_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Resolve which profile (if any) applies to a device. Lookup order:

        1. IEEE pin
        2. user profile (exact match)
        3. bundled profile (exact match)
        4. fuzzy match (model only)
        """
        with self._lock:
            # 1. Pin
            pid = self._ieee_pins.get(ieee)
            if pid:
                p = self._profiles_user.get(pid) or self._profiles_bundled.get(pid)
                if p:
                    return self._effective(p)

            for table in (self._profiles_user, self._profiles_bundled):
                # 2/3. Exact match
                for p in table.values():
                    if p["protocol"] != protocol:
                        continue
                    m = p["match"]
                    if protocol == "zigbee":
                        if (model and m["model"] == model
                                and (not m["manufacturer"] or m["manufacturer"] == manufacturer)):
                            return self._effective(p)
                    else:  # matter
                        if (vendor_id is not None and m["vendor_id"] == vendor_id
                                and product_id and m["product_id"] == product_id):
                            return self._effective(p)
                # 4. Model-only fuzzy fallback (Zigbee). Never for a ZMM entry
                # that names its maker: generic models (Tuya TS0601) are shared
                # by unrelated devices, and an entry decides what a device is.
                if protocol == "zigbee" and model:
                    for p in table.values():
                        if p["protocol"] == "zigbee" and p["match"]["model"] == model \
                                and not (p["meta"].get("source") == "zmm" and p["match"]["manufacturer"]):
                            return self._effective(p)
        return None

    # CRUD — profiles

    def upsert_profile(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        norm = normalise_profile(raw)
        if not norm["id"]:
            # Derive id from match data
            base = (norm["match"]["model"]
                    or (str(norm["match"].get("product_id") or "") if norm["protocol"] == "matter" else "")
                    or "profile")
            norm["id"] = _safe_id(base)
        # Saved profiles are the user's: only the shipped dirs are bundled or zmm
        if norm["meta"]["source"] in ("bundled", "zmm"):
            norm["meta"]["source"] = "user"
        with self._lock:
            self._archive(norm["id"])
            self._profiles_user[norm["id"]] = norm
            self._save_profile(norm)
        logger.info(f"Profile saved: {norm['id']} ({norm['protocol']})")
        return norm

    def delete_profile(self, profile_id: str) -> bool:
        with self._lock:
            if profile_id not in self._profiles_user:
                return False
            self._archive(profile_id)
            del self._profiles_user[profile_id]
            path = os.path.join(self._user_dir, f"{profile_id}.json")
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception as e:
                    logger.warning(f"Could not delete {path}: {e}")
            # Drop any pins that referenced it
            stale = [i for i, pid in self._ieee_pins.items() if pid == profile_id]
            for i in stale:
                del self._ieee_pins[i]
            if stale:
                self._save_ieee_overrides()
        return True

    # IEEE pins + per-device mappings

    def pin_ieee(self, ieee: str, profile_id: str) -> bool:
        with self._lock:
            if profile_id not in self._profiles_user and profile_id not in self._profiles_bundled:
                return False
            self._ieee_pins[ieee] = profile_id
            self._save_ieee_overrides()
        return True

    def unpin_ieee(self, ieee: str) -> bool:
        with self._lock:
            if ieee in self._ieee_pins:
                del self._ieee_pins[ieee]
                self._save_ieee_overrides()
                return True
        return False

    def get_ieee_pin(self, ieee: str) -> Optional[str]:
        with self._lock:
            return self._ieee_pins.get(ieee)

    def set_ieee_mapping(
            self, ieee: str, raw_key: str, friendly_name: str,
            scale: float = 1, unit: str = "", device_class: str = "",
            invert: bool = False,
    ) -> bool:
        with self._lock:
            if ieee not in self._ieee_mappings:
                self._ieee_mappings[ieee] = {"cluster_mappings": {}}
            mapping: Dict[str, Any] = {"name": friendly_name}
            if scale != 1:        mapping["scale"]        = scale
            if unit:              mapping["unit"]         = unit
            if device_class:      mapping["device_class"] = device_class
            if invert:            mapping["invert"]       = True
            self._ieee_mappings[ieee]["cluster_mappings"][raw_key] = mapping
            self._save_ieee_overrides()
        return True

    def remove_ieee_mapping(self, ieee: str, raw_key: str) -> bool:
        with self._lock:
            if ieee in self._ieee_mappings:
                cm = self._ieee_mappings[ieee].get("cluster_mappings", {})
                if raw_key in cm:
                    del cm[raw_key]
                    if not cm:
                        del self._ieee_mappings[ieee]
                    self._save_ieee_overrides()
                    return True
        return False

    def get_ieee_mappings(self, ieee: str) -> Dict[str, Any]:
        with self._lock:
            return dict(self._ieee_mappings.get(ieee, {}).get("cluster_mappings", {}))

    def has_ieee_mappings(self, ieee: str) -> bool:
        """Cheap presence check (no copy) for the live-update hot path."""
        with self._lock:
            return bool(self._ieee_mappings.get(ieee, {}).get("cluster_mappings"))

    def get_ieee_mapping(self, ieee: str, raw_key: str) -> Optional[Dict[str, Any]]:
        """Return a single mapping by raw_key without copying the whole set."""
        with self._lock:
            m = self._ieee_mappings.get(ieee, {}).get("cluster_mappings", {}).get(raw_key)
            return dict(m) if isinstance(m, dict) else ({"name": str(m)} if m else None)

    def list_ieee_state(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "pins":     dict(self._ieee_pins),
                "mappings": dict(self._ieee_mappings),
            }

    # Attribute lookup (used by handlers / discovery / state formatter)

    def get_attribute_mapping(
            self, *, ieee: str, model: str, manufacturer: str,
            cluster_id: int, attr_id: int,
            protocol: str = "zigbee",
            vendor_id: Optional[int] = None, product_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Return the friendly mapping dict for an attribute, checking the
        IEEE-specific mappings first, then any matching profile.
        """
        raw_key = f"cluster_{cluster_id:04x}_attr_{attr_id:04x}"
        cluster_hex = f"0x{cluster_id:04X}"
        attr_hex    = f"0x{attr_id:04X}"

        with self._lock:
            # 1. IEEE-level
            ieee_cm = self._ieee_mappings.get(ieee, {}).get("cluster_mappings", {})
            m = ieee_cm.get(raw_key)
            if m:
                return dict(m) if isinstance(m, dict) else {"name": str(m)}

        # 2. Profile
        p = self.get_profile_for_device(
            ieee=ieee, protocol=protocol, model=model, manufacturer=manufacturer,
            vendor_id=vendor_id, product_id=product_id,
        )
        if not p:
            return None
        for ep in p["endpoints"].values():
            cl = ep.get("clusters", {}).get(cluster_hex)
            if not cl:
                continue
            attr = cl.get("attributes", {}).get(attr_hex)
            if attr:
                return dict(attr)
        return None


# Singleton accessor

_store: Optional[ProfileStore] = None


def profile_for_device(device) -> Optional[Dict[str, Any]]:
    """The profile that describes this exact device, or None: pinned to it, or
    matching its model and (when the profile names one) its manufacturer.
    Stricter than the store's fuzzy lookup, because decisions follow it."""
    try:
        store = get_profile_store()
        ieee = str(getattr(device, "ieee", "") or "")
        z = getattr(device, "zigpy_dev", None)
        manufacturer = str(getattr(z, "manufacturer", "") or "")
        p = store.get_profile_for_device(ieee=ieee, model=str(getattr(z, "model", "") or ""),
                                         manufacturer=manufacturer)
    except Exception:
        return None
    if not p:
        return None
    pinned = getattr(store, "get_ieee_pin", lambda _: None)(ieee) == p.get("id")
    maker = (p.get("match") or {}).get("manufacturer")
    return p if pinned or not maker or maker == manufacturer else None


# ZCL attributes a reading is reported on, for the profile's `reporting` rows.
REPORT_ATTRS = {"temperature": {(0x0402, 0x0000), (0x0201, 0x0000)}}
REPORTING_DELETE = 0xFFFF


def _shown_value(st: Dict[str, Any], v: Any) -> Optional[str]:
    """A select setting's state value as its raw key: state holds the raw
    number, a handler may hold the label."""
    if v is None:
        return None
    for raw, label in (st.get("values") or {}).items():
        if str(v).strip().lower() == str(label).lower():
            return raw
    n = _to_int(v) if not isinstance(v, float) else int(v)
    return None if n is None else str(n)


def report_cadence(device, reading: str, requested_max: Optional[float] = None) -> Dict[str, Any]:
    """How often `device` should report `reading`, from what it is configured
    to do (device-profiles.md §4, "Report cadence").

    {"interval_sec", "source", "change_only", "unread"}: `source` is setting,
    setting_max (the setting is not read yet; its slowest value), requested
    (the modal's reporting max), reporting (the entry's ZCL row) or None;
    `unread` names settings to read when the device next wakes. No interval
    and not change_only means nothing is known.
    """
    out: Dict[str, Any] = {"interval_sec": None, "source": None,
                           "change_only": False, "unread": []}
    p = profile_for_device(device) or {}
    state = (device.get("state") if isinstance(device, dict) else getattr(device, "state", None)) or {}
    settings = (p.get("zmm") or {}).get("settings") or []
    mode_st = next((s for s in settings if s.get("report_mode") == reading), None)
    every_st = next((s for s in settings if s.get("report_interval") == reading), None)

    if mode_st:
        mode = _shown_value(mode_st, state.get(mode_st["id"]))
        if mode is None:
            out["unread"].append(mode_st["id"])
        elif mode not in (mode_st.get("timed_values") or []):
            out["change_only"] = True
            return out
    if every_st:
        v = state.get(every_st["id"])
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            out.update(interval_sec=float(v), source="setting")
            return out
        out["unread"].append(every_st["id"])
        if isinstance(every_st.get("max"), (int, float)):
            out.update(interval_sec=float(every_st["max"]), source="setting_max")
            return out
    if requested_max and 0 < requested_max < REPORTING_DELETE:
        out.update(interval_sec=float(requested_max), source="requested")
        return out
    attrs = REPORT_ATTRS.get(reading) or set()
    for r in p.get("reporting") or []:
        if (_to_int(r.get("cluster")), _to_int(r.get("attr"))) in attrs \
                and 0 < int(r.get("max") or 0) < REPORTING_DELETE:
            out.update(interval_sec=float(r["max"]), source="reporting")
            return out
    return out


def get_profile_store() -> ProfileStore:
    global _store
    if _store is None:
        _store = ProfileStore()
    return _store


# Preserves the old DeviceOverrideManager API so existing imports of
# ``from modules.device_overrides import get_override_manager`` keep working.

class _LegacyOverrideManagerShim:
    """Adapter that exposes the old API on top of ProfileStore."""

    def __init__(self, store: ProfileStore):
        self._s = store

    def get_attribute_mapping(self, ieee, model, manufacturer, cluster_id, attr_id):
        return self._s.get_attribute_mapping(
            ieee=ieee, model=model, manufacturer=manufacturer,
            cluster_id=cluster_id, attr_id=attr_id,
        )

    def get_command_mapping(self, ieee, model, manufacturer, cluster_id, command_id):
        p = self._s.get_profile_for_device(
            ieee=ieee, protocol="zigbee", model=model, manufacturer=manufacturer,
        )
        if not p:
            return None
        cluster_hex = f"0x{cluster_id:04X}"
        cmd_hex     = f"0x{command_id:02X}"
        for ep in p["endpoints"].values():
            cl = ep.get("clusters", {}).get(cluster_hex)
            if cl and cmd_hex in cl.get("commands", {}):
                return dict(cl["commands"][cmd_hex])
        return None

    def get_definition(self, model, manufacturer):
        return self._s.get_profile_for_device(
            protocol="zigbee", model=model, manufacturer=manufacturer,
        )

    def get_ieee_override(self, ieee):
        if ieee in self._s.list_ieee_state()["mappings"]:
            return self._s.list_ieee_state()["mappings"][ieee]
        return None

    def add_definition(self, model, manufacturer, definition):
        return self._s.upsert_profile({
            "protocol":  "zigbee",
            "match":     {"model": model, "manufacturer": manufacturer},
            "endpoints": {"1": {"clusters": definition.get("clusters") or {}}},
        })

    def remove_definition(self, model, manufacturer):
        for p in self._s.list_profiles("user"):
            if (p["protocol"] == "zigbee"
                    and p["match"]["model"] == model
                    and (not manufacturer or p["match"]["manufacturer"] == manufacturer)):
                return self._s.delete_profile(p["id"])
        return False

    def list_definitions(self):
        return {
            f"{p['match']['model']}|{p['match']['manufacturer']}": p
            for p in self._s.list_profiles()
            if p["protocol"] == "zigbee"
        }

    def set_ieee_mapping(self, ieee, raw_key, friendly_name, scale=1, unit="", device_class=""):
        return self._s.set_ieee_mapping(
            ieee=ieee, raw_key=raw_key, friendly_name=friendly_name,
            scale=scale, unit=unit, device_class=device_class,
        )

    def remove_ieee_mapping(self, ieee, raw_key):
        return self._s.remove_ieee_mapping(ieee, raw_key)

    def get_ieee_mappings(self, ieee):
        return self._s.get_ieee_mappings(ieee)

    def list_ieee_overrides(self):
        return self._s.list_ieee_state()["mappings"]


def get_legacy_override_manager() -> _LegacyOverrideManagerShim:
    """For modules that still import the old API."""
    return _LegacyOverrideManagerShim(get_profile_store())
"""
Path → scope table. Deny by default: an unmapped `/api/` path needs `admin`.

Standard library only — the coverage test imports this on a box with none of
the app's dependencies (AGENTS.md §The dev box). Model: auth.md §Scopes.
"""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

#: Any principal. These routes resolve "me" and scope their own results, so
#: a scope gate would lock users out of their own data.
AUTHENTICATED = "@authenticated"

#: Scope demanded by an `/api/` path that matches no prefix below.
UNMAPPED_SCOPE = "admin"

#: Methods that only read. Everything else is treated as a write.
READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Prefix → {METHOD: scope}; "*" is the method fallback. Longest prefix wins,
# so "/api/device_overrides" resolves ahead of "/api/device".
PATH_SCOPES: List[Tuple[str, Dict[str, str]]] = [
    # Self-service. Finer gates stay as per-route require_scope dependencies.
    ("/api/auth",              {"*": AUTHENTICATED}),
    ("/api/messages",          {"*": AUTHENTICATED}),
    ("/api/push",              {"*": AUTHENTICATED}),
    ("/api/notification-rules", {"*": AUTHENTICATED}),
    ("/api/notify-channels",   {"*": AUTHENTICATED}),
    ("/api/notify-channels/hub", {"*": "admin"}),

    # House mode is a worker value (device:write to set, as for any worker);
    # the alarm sits with locks under security:*.
    ("/api/house",             {"GET": "device:read", "*": "device:write"}),
    ("/api/house/mode/config", {"*": "admin"}),
    ("/api/alarm",             {"GET": "security:read", "*": "security:write"}),
    ("/api/alarm/config",      {"*": "admin"}),
    # Setting your own PIN is security:write; clearing someone's is admin.
    ("/api/alarm/pin",         {"POST": "security:write", "*": "admin"}),

    # Cameras: watching is camera:read; adding, editing, discovery and the
    # go2rtc sidecar are admin. The stream websocket checks camera:read itself.
    ("/api/cameras",           {"GET": "camera:read", "*": "admin"}),
    ("/api/cameras/go2rtc",    {"*": "admin"}),
    ("/api/cameras/vision",    {"*": "admin"}),
    # Faces are biometric: their own grant, held by no built-in group.
    ("/api/vision/faces",      {"*": "vision:enrol"}),
    # Recordings: watching is camera:read; deleting and the space limit are admin.
    ("/api/recordings",        {"GET": "camera:read", "*": "admin"}),

    # Shelly / ESPHome / Hue Sync setup; using the devices is /api/device/* (device:*).
    ("/api/logbook",           {"GET": "system:read", "*": "admin"}),
    ("/api/shelly",            {"*": "admin"}),
    ("/api/esphome",           {"*": "admin"}),
    ("/api/huesync",           {"*": "admin"}),
    # Restarts and reflashes hardware; backups hold Wi-Fi credentials.
    ("/api/esp-serial",        {"*": "admin"}),
    ("/api/wiki",              {"*": AUTHENTICATED}),
    ("/api/therapy",           {"*": AUTHENTICATED}),
    # Anonymous in practice (ANONYMOUS_PATHS); mapped so coverage sees intent.
    ("/api/csp",               {"*": AUTHENTICATED}),

    # Code execution and system state.
    ("/api/editor",            {"*": "admin"}),
    ("/api/setup",             {"*": "admin"}),
    ("/api/upgrade",           {"GET": "system:read", "*": "admin"}),
    ("/api/backup",            {"GET": "system:read", "*": "system:write"}),
    ("/api/config",            {"GET": "system:read", "*": "system:write"}),
    ("/api/location",          {"GET": "system:read", "*": "system:write"}),
    ("/api/system",            {"GET": "system:read", "*": "system:write"}),
    ("/api/debug",             {"GET": "system:read", "*": "system:write"}),
    ("/api/resilience",        {"GET": "system:read", "*": "system:write"}),
    ("/api/performance",       {"GET": "system:read", "*": "system:write"}),
    ("/api/error_stats",       {"GET": "system:read", "*": "system:write"}),
    ("/api/routes",            {"GET": "system:read", "*": "admin"}),
    ("/api/ha",                {"GET": "system:read", "*": "system:write"}),
    ("/api/signals",           {"GET": "system:read", "*": "system:write"}),
    ("/api/remote-access",     {"GET": "system:read", "*": "admin"}),

    # Network plumbing: the mesh, the broker, the border router.
    ("/api/network",           {"GET": "system:read", "*": "system:write"}),
    ("/api/mqtt",              {"GET": "system:read", "*": "system:write"}),
    ("/api/mqtt_explorer",     {"GET": "system:read", "*": "system:write"}),
    ("/api/otbr",              {"GET": "system:read", "*": "system:write"}),
    ("/api/multipan",          {"GET": "system:read", "*": "system:write"}),
    ("/api/adblock",           {"GET": "system:read", "*": "system:write"}),
    ("/api/ban",               {"*": "system:write"}),
    ("/api/banned",            {"GET": "system:read", "*": "system:write"}),
    ("/api/unban",             {"*": "system:write"}),
    ("/api/alerts",            {"GET": "system:read", "*": "system:write"}),

    # Devices and the Zigbee mesh.
    ("/api/device",            {"GET": "device:read", "*": "device:write"}),
    ("/api/devices",           {"GET": "device:read", "*": "device:write"}),
    ("/api/device_overrides",  {"GET": "device:read", "*": "device:write"}),
    ("/api/profiles",          {"GET": "device:read", "*": "device:write"}),
    ("/api/zigbee",            {"GET": "device:read", "*": "device:write"}),
    ("/api/ota",               {"GET": "device:read", "*": "device:write"}),
    ("/api/join_history",      {"GET": "device:read", "*": "device:write"}),
    ("/api/permit_join",       {"GET": "device:read", "*": "device:write"}),
    ("/api/touchlink",         {"*": "device:write"}),
    ("/api/blueair",           {"GET": "device:read", "*": "device:write"}),
    ("/api/homekit",           {"GET": "device:read", "*": "device:write"}),
    ("/api/tabs",              {"GET": "device:read", "*": "device:write"}),
    ("/api/chambers",          {"GET": "device:read", "*": "device:write"}),
    ("/api/frames",            {"GET": "device:read", "*": "device:write"}),

    ("/api/groups",            {"GET": "group:read", "*": "group:write"}),
    ("/api/matter",            {"GET": "matter:read", "*": "matter:write"}),

    # Automation. Registered in modules/*_api.py, not routes/.
    ("/api/workers",           {"GET": "automation:read", "*": "automation:write"}),
    ("/api/rotary-bindings",   {"GET": "automation:read", "*": "automation:write"}),
    ("/api/automations",       {"GET": "automation:read", "*": "automation:write"}),
    ("/api/swarm",             {"GET": "automation:read", "*": "automation:write"}),

    # Writes automations, so it sits with them. The provider endpoints
    # install software on the host, which is admin work regardless.
    ("/api/ai",                {"GET": "automation:read", "*": "automation:write"}),
    ("/api/ai/config",         {"GET": "system:read", "*": "admin"}),
    ("/api/ai/host",           {"GET": "system:read", "*": "admin"}),
    ("/api/ai/ollama",         {"GET": "system:read", "*": "admin"}),
    ("/api/ai/sglang",         {"GET": "system:read", "*": "admin"}),

    # /db/prune destroys history, so it is not a system:write matter.
    ("/api/telemetry",         {"GET": "system:read", "*": "system:write"}),
    ("/api/telemetry/db",      {"GET": "system:read", "*": "admin"}),

    # Zigbee zone calibration: router aggressiveness, keyed by ieee.
    ("/api/zones",             {"GET": "device:read", "*": "device:write"}),

    # Climate.
    ("/api/heating",           {"GET": "heating:read", "*": "heating:write"}),
    # One plan, two owners: device:* for structure and positions, heating:*
    # for radiators and sensors. The routes check which part a save changes.
    ("/api/floor-plan",        {"*": AUTHENTICATED}),
    ("/api/heating/floor-plan", {"*": AUTHENTICATED}),
    ("/api/ac",                {"GET": "heating:read", "*": "heating:write"}),

    # Media.
    ("/api/media",             {"GET": "media:read", "*": "media:write"}),
    ("/api/tts",               {"GET": "media:read", "*": "media:write"}),

    # Energy and tariffs.
    ("/api/octopus",           {"GET": "energy:read", "*": "energy:write"}),

    # Separate from device:* on purpose — see KNOWN_SCOPES.
    ("/api/security",          {"GET": "security:read", "*": "security:write"}),

    ("/api/presence",          {"GET": "presence:read", "*": "presence:write"}),
    # Routes here check presence:{read,write}:<user_id> themselves, which a
    # prefix cannot express. They are the gate; one added without its own
    # check is open to any principal.
    ("/api/presence/users",    {"*": AUTHENTICATED}),
    # GET checks its own scope: presence:read, or the phone's presence:write:<user>,
    # which needs the list to arm its geofences (routes/place_routes.py).
    ("/api/places",            {"GET": AUTHENTICATED, "*": "admin"}),
    ("/api/journeys",          {"GET": "presence:read", "*": "admin"}),

    # Ambient read-only data.
    ("/api/sun",               {"GET": "system:read", "*": "system:write"}),
    ("/api/weather",           {"GET": "system:read", "*": "system:write"}),
    # Fuel prices are public open data, and the phone's car screen reads them
    # with a presence-scoped token that has no system:read. Every read route
    # carries require_authenticated and every write require_scope("admin"),
    # so the gate is on the routes; writes stay admin here as well.
    ("/api/fuel",              {"GET": AUTHENTICATED, "*": "admin"}),
    ("/api/map",               {"GET": "system:read", "*": "admin"}),
    ("/api/geocode",           {"GET": "system:read", "*": "admin"}),
]

# Longest prefix first, resolved once at import.
_SORTED: List[Tuple[str, Dict[str, str]]] = sorted(
    PATH_SCOPES, key=lambda kv: len(kv[0]), reverse=True
)


def scope_for_path(path: str, method: str) -> Optional[str]:
    """Scope `method path` requires; None if it is not an API path.

    An `/api/` path matching no prefix returns UNMAPPED_SCOPE, never None.
    """
    if not path.startswith("/api/") and path != "/api":
        return None
    method = method.upper()
    for prefix, methods in _SORTED:
        if path == prefix or path.startswith(prefix + "/"):
            if method in methods:
                return methods[method]
            if method in READ_METHODS and "GET" in methods:
                return methods["GET"]
            return methods.get("*", UNMAPPED_SCOPE)
    return UNMAPPED_SCOPE

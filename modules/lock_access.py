"""
Which command targets are door locks, for routes that name the device in the body.

The path table (modules/auth_scopes.py) can't tell a lock from a lamp there, so
the route asks here and requires security:write on top (docs/auth.md).
"""
from typing import Any

DOOR_LOCK_CLUSTER = 0x0101

MATTER_LOCK_VERBS = frozenset({"lock", "unlock", "unlatch"})


def is_matter_lock(dev: Any) -> bool:
    return dev.get_type() == "Lock" or "locked" in dev.state


def is_zigbee_lock(dev: Any) -> bool:
    endpoints = getattr(getattr(dev, "zigpy_dev", None), "endpoints", None) or {}
    return any(DOOR_LOCK_CLUSTER in (getattr(ep, "in_clusters", None) or {})
               for ep_id, ep in endpoints.items() if ep_id != 0)


def targets_lock(ieee: str, command: str, matter_bridge: Any, zigbee_service: Any) -> bool:
    """True if this command would reach a door lock."""
    if ieee.startswith("nuki_"):
        return True
    if ieee.startswith("matter_"):
        # The verbs count by themselves: a node not in the registry yet, or an id
        # spelled differently (matter_07), still reaches the lock.
        if command in MATTER_LOCK_VERBS:
            return True
        try:
            key = f"matter_{int(ieee.replace('matter_', ''))}"
        except ValueError:
            return False
        dev = (getattr(matter_bridge, "devices", None) or {}).get(key)
        return dev is not None and is_matter_lock(dev)
    dev = (getattr(zigbee_service, "devices", None) or {}).get(ieee)
    return dev is not None and is_zigbee_lock(dev)

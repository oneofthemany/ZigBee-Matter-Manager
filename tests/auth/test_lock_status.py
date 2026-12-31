"""
The Nuki and Yale status routes answer whatever the Matter bridge is doing. The
bridge is the real class, so its is_connected stays the property it ships as.

Needs FastAPI, so run_all skips it on a bare host.
"""

from __future__ import annotations

from types import SimpleNamespace as NS

from harness import Checker

from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.matter_bridge import MatterBridge
from routes import security_routes


def _lock(node_id, manufacturer):
    return NS(node_id=node_id, manufacturer=manufacturer, model="stand-in",
              friendly_name=f"Lock {node_id}", state={"locked": True},
              get_type=lambda: "Lock", is_available=lambda: True)


def _bridge(connected):
    # Skips __init__, which sets up the server connection.
    bridge = MatterBridge.__new__(MatterBridge)
    bridge._connected = connected
    bridge.devices = {"matter_1": _lock(1, "Nuki"), "matter_2": _lock(2, "Nuki"),
                      "matter_3": _lock(3, "Yale")}
    return bridge


class _NukiClient:
    configured = True

    def __init__(self, cfg):
        pass

    async def info(self):
        return {"versions": {"firmwareVersion": "2.18.0"}, "serverConnected": True, "uptime": 60}


def _checks(c: Checker) -> None:
    for name, bridge, ok, nuki, yale in (
            ("connected", _bridge(True), True, 2, 1),
            ("disconnected", _bridge(False), False, 2, 1),
            ("absent", None, False, 0, 0)):
        app = FastAPI()
        security_routes.register_security_routes(app, lambda b=bridge: b, lambda: None)
        client = TestClient(app, raise_server_exceptions=False)

        c.section(f"Matter bridge {name}")
        for provider, locks in (("nuki", nuki), ("yale", yale)):
            r = client.get(f"/api/security/{provider}/status")
            c.check(f"{provider} answers", r.status_code == 200, (r.status_code, r.text))
            matter = r.json()["matter"] if r.status_code == 200 else None
            c.check(f"{provider}: connected and the lock count are right",
                    matter == {"ok": ok, "locks": locks}, matter)
            if provider == "nuki":
                own = r.json()["bridge"] if r.status_code == 200 else None
                c.check("nuki: its own bridge's result is there too",
                        bool(own) and own["ok"] and own["firmware"] == "2.18.0", own)


def run() -> Checker:
    c = Checker("lock_status")
    names = ("_load_nuki_cfg", "_load_yale_cfg", "NukiBridgeClient")
    before = {n: getattr(security_routes, n) for n in names}
    security_routes._load_nuki_cfg = security_routes._load_yale_cfg = lambda: {"enabled": True}
    security_routes.NukiBridgeClient = _NukiClient
    try:
        _checks(c)
    finally:
        for n, value in before.items():
            setattr(security_routes, n, value)
    return c


if __name__ == "__main__":
    import sys
    sys.exit(1 if run().failures else 0)

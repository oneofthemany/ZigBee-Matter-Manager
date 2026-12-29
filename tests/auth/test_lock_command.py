"""
A command to a door lock needs security:write on top of device:write. The real
command route behind the real middleware, with stand-in bridges that record what
reaches them.

Needs FastAPI, so run_all skips it on a bare host.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS

from harness import Checker

from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.auth import AuthManager, DEFAULT_GROUPS, Group
from modules.auth_middleware import (
    AuthMiddleware,
    _derive_session_secret,
    issue_session_cookie,
)
from routes import security_routes
from routes.device_routes import register_device_routes


class _MatterDevice:
    manufacturer, model = "Yale", "stand-in"

    def __init__(self, node_id, kind, state):
        self.node_id, self.kind, self.state = node_id, kind, state
        self.friendly_name = f"{kind} {node_id}"

    def get_type(self):
        return self.kind

    def is_available(self):
        return True


class _MatterBridge:
    is_connected = True

    def __init__(self, sent):
        self.sent = sent
        self.devices = {f"matter_{d.node_id}": d for d in (
            _MatterDevice(1, "Lock", {}), _MatterDevice(2, "Sensor", {"locked": True}),
            _MatterDevice(3, "Light", {"on": False}))}

    async def send_command(self, node_id, command, value=None):
        self.sent.append((f"matter_{node_id}", command))
        return {"success": True}


def _zigbee_device(*clusters):
    return NS(zigpy_dev=NS(endpoints={0: object(), 1: NS(in_clusters={c: None for c in clusters})}))


class _Zigbee:
    def __init__(self, sent):
        self.sent = sent
        self.devices = {"zb-lock": _zigbee_device(0x0000, 0x0101),
                        "zb-valve": _zigbee_device(0x0000, 0x0201)}

    async def send_command(self, ieee, command, value=None, endpoint_id=None):
        self.sent.append((ieee, command))
        return {"success": True}


def _build(tmp: Path):
    auth = AuthManager(config_path=tmp / "auth.yaml")
    auth.load()
    for name, scopes in DEFAULT_GROUPS.items():
        auth.groups[name] = Group(name=name, scopes=list(scopes))
    auth.groups["lamps"] = Group(name="lamps", scopes=["device:read", "device:write"])

    async def setup():
        for user, group in (("boss", "admins"), ("resident", "users"), ("guest", "lamps")):
            await auth.create_user(user, "correct-horse", groups=[group])
        return {
            "narrow": (await auth.issue_token("resident", "lamps", scopes=["device:write"]))[0],
            "wide": (await auth.issue_token(
                "resident", "doors", scopes=["device:write", "security:write"]))[0],
            "doors": (await auth.issue_token(
                "resident", "doors only", scopes=["security:write"]))[0],
        }

    tokens = asyncio.new_event_loop().run_until_complete(setup())
    secret = _derive_session_secret(str(auth.config_path))
    sent: list = []
    matter, zigbee = _MatterBridge(sent), _Zigbee(sent)
    app = FastAPI()
    security_routes.register_security_routes(app, lambda: matter, lambda: zigbee)

    async def nuki(ieee, command):
        sent.append((ieee, command))
        return {"success": True}

    app.state.nuki_send_command = nuki
    register_device_routes(app, lambda: zigbee, lambda: matter)
    app.add_middleware(AuthMiddleware, auth_manager=auth, enforce=True)

    def call(who, method, url, body=None):
        client = TestClient(app, raise_server_exceptions=False)
        headers = {}
        if who in tokens:
            headers["Authorization"] = f"Bearer {tokens[who]}"
        else:
            client.cookies.set("zmm_session", issue_session_cookie(who, secret))
        return client.request(method, url, headers=headers, json=body)

    def send(who, ieee, command):
        return call(who, "POST", "/api/device/command", {"ieee": ieee, "command": command})

    return call, send, sent


LOCKS = ("nuki_42", "matter_1", "matter_2", "zb-lock")


def _checks(c: Checker, tmp: Path) -> None:
    call, send, sent = _build(tmp)

    c.section("device:write alone can't work a lock")
    for who in ("guest", "narrow"):
        for ieee in LOCKS:
            for command in ("lock", "unlock", "unlatch"):
                r = send(who, ieee, command)
                c.check(f"{who}: {command} {ieee} is refused, naming the permission",
                        r.status_code == 403 and "security:write" in r.text, r.text)
    c.check("nothing reached a lock", sent == [], sent)

    c.section("no other command or spelling gets round it")
    for ieee, command in (("matter_1", "toggle"), ("matter_2", "off"), ("nuki_42", "lock_n_go"),
                          ("zb-lock", "off"), ("matter_01", "off"), ("matter_ 1", "off"),
                          ("matter_matter_1", "off"), ("matter_99", "unlock")):
        r = send("narrow", ieee, command)
        c.check(f"{command} to {ieee!r} is refused", r.status_code == 403, r.text)
    c.check("still nothing sent", sent == [], sent)

    c.section("everything else still needs only device:write")
    for ieee, command in (("matter_3", "on"), ("zb-valve", "child_lock")):
        for who in ("guest", "narrow"):
            sent.clear()
            r = send(who, ieee, command)
            c.check(f"{who}: {command} to {ieee}",
                    r.status_code == 200 and sent == [(ieee, command)], (r.text, sent))

    c.section("with security:write it works as before")
    for who in ("boss", "resident", "wide"):
        for ieee in LOCKS:
            sent.clear()
            r = send(who, ieee, "unlock")
            c.check(f"{who} unlocks {ieee}",
                    r.status_code == 200 and sent == [(ieee, "unlock")], (r.text, sent))
    sent.clear()
    c.check("security:write without device:write isn't enough on this route",
            send("doors", "nuki_42", "unlock").status_code == 403 and sent == [], sent)

    c.section("the Security pages")
    locks = call("doors", "GET", "/api/security/yale/locks")
    c.check("reading the list still needs security:read", locks.status_code == 403, locks.text)
    locks = call("resident", "GET", "/api/security/yale/locks").json()["locks"]
    c.check("they list the same Matter locks the route guards",
            [x["node_id"] for x in locks] == [1, 2], locks)
    r = call("doors", "POST", "/api/security/yale/locks/matter:1/action", {"action": "unlock"})
    c.check("security:write alone still unlocks there",
            r.status_code == 200 and sent == [("matter_1", "unlock")], (r.text, sent))


def run() -> Checker:
    c = Checker("lock_command")
    loaders = security_routes._load_nuki_cfg, security_routes._load_yale_cfg
    security_routes._load_nuki_cfg = lambda: {}
    security_routes._load_yale_cfg = lambda: {"enabled": True}
    try:
        with tempfile.TemporaryDirectory() as td:
            _checks(c, Path(td))
    finally:
        security_routes._load_nuki_cfg, security_routes._load_yale_cfg = loaders
    return c


if __name__ == "__main__":
    import sys
    sys.exit(1 if run().failures else 0)

"""
A bearer token can't manage credentials: only a browser sign-in creates, lists
or revokes tokens, or replaces MFA recovery codes. The real routes behind the
real middleware.

Needs FastAPI, so run_all skips it on a bare host.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import struct
import tempfile
import time
from pathlib import Path

from harness import Checker

from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.auth import AuthManager, DEFAULT_GROUPS, Group
from modules.auth_middleware import (
    AuthMiddleware,
    _derive_session_secret,
    issue_session_cookie,
)
from modules.auth_secure import SecureAuthManager
from routes.auth_routes import register_auth_routes

TOKENS = "/api/auth/tokens"
RECOVERY = "/api/auth/mfa/recovery-codes/regenerate"


def _totp(secret: str) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack(">Q", int(time.time()) // 30), hashlib.sha1).digest()
    at = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[at:at + 4])[0] & 0x7FFFFFFF) % 10 ** 6:06d}"


def _build(tmp: Path):
    auth = AuthManager(config_path=tmp / "auth.yaml")
    auth.load()
    for name, scopes in DEFAULT_GROUPS.items():
        auth.groups[name] = Group(name=name, scopes=list(scopes))
    sec = SecureAuthManager(auth)

    async def setup():
        await auth.create_user("boss", "correct-horse", groups=["admins"])
        await auth.create_user("resident", "correct-horse", groups=["users"])
        secret, _ = await sec.begin_enrolment("resident")
        await sec.finish_enrolment("resident", _totp(secret))
        return {
            "narrow": (await auth.issue_token("resident", "reader", scopes=["device:read"]))[0],
            "resident": (await auth.issue_token("resident", "full"))[0],
            "boss": (await auth.issue_token("boss", "admin"))[0],
        }

    tokens = asyncio.new_event_loop().run_until_complete(setup())
    secret = _derive_session_secret(str(auth.config_path))
    app = FastAPI()
    register_auth_routes(app, lambda: auth, lambda: sec, lambda: None, lambda: secret)
    app.get("/api/devices")(lambda: {"ran": True})
    app.add_middleware(AuthMiddleware, auth_manager=auth, enforce=True)

    def web(user):
        client = TestClient(app, raise_server_exceptions=False)
        client.cookies.set("zmm_session", issue_session_cookie(user, secret))
        return client

    return auth, sec, TestClient(app, raise_server_exceptions=False), web, tokens


def run() -> Checker:
    c = Checker("token_routes")
    with tempfile.TemporaryDirectory() as td:
        auth, sec, bare, web, tok = _build(Path(td))
        before = set(auth.tokens)
        codes = list(sec.mfa["resident"].recovery_code_hashes)

        c.section("a token can't manage credentials")
        for who in ("narrow", "resident", "boss"):
            h = {"Authorization": f"Bearer {tok[who]}"}
            r = bare.post(TOKENS, json={"label": "more"}, headers=h)
            c.check(f"the {who} token can't create one, scopes left out", r.status_code == 403, r.text)
            r = bare.post(TOKENS, json={"label": "more", "scopes": ["device:read"]}, headers=h)
            c.check(f"the {who} token can't create a narrow one either", r.status_code == 403, r.text)
            c.check(f"the {who} token can't list them",
                    bare.get(TOKENS, headers=h).status_code == 403)
            victim = next(iter(before))[:12]
            c.check(f"the {who} token can't revoke one",
                    bare.delete(f"{TOKENS}/{victim}", headers=h).status_code == 403)
            c.check(f"the {who} token can't replace recovery codes",
                    bare.post(RECOVERY, headers=h).status_code == 403)
        c.check("nothing was created, revoked or replaced",
                set(auth.tokens) == before
                and sec.mfa["resident"].recovery_code_hashes == codes)

        c.section("existing tokens keep working")
        for who in ("narrow", "resident", "boss"):
            c.check(f"the {who} token still reads devices", bare.get(
                "/api/devices", headers={"Authorization": f"Bearer {tok[who]}"}).status_code == 200)

        c.section("a browser sign-in still can")
        me = web("resident")
        r = me.post(TOKENS, json={"label": "phone", "scopes": ["device:read"]})
        made = r.json()
        c.check("create", r.status_code == 200 and made["record"]["scopes"] == ["device:read"], r.text)
        c.check("use what was created", bare.get(
            "/api/devices", headers={"Authorization": f"Bearer {made['token']}"}).status_code == 200)
        listed = me.get(TOKENS).json()["tokens"]
        c.check("list only your own", len(listed) == 3 and {t["user"] for t in listed} == {"resident"}, listed)
        new_id = next(h for h in auth.tokens if h not in before)
        c.check("revoke", me.delete(f"{TOKENS}/{new_id[:12]}").status_code == 200
                and set(auth.tokens) == before)
        boss_id = next(h for h, t in auth.tokens.items() if t.user == "boss")
        c.check("but not someone else's", me.delete(f"{TOKENS}/{boss_id[:12]}").status_code == 403)
        r = me.post(RECOVERY)
        c.check("replace your recovery codes", r.status_code == 200 and len(r.json()["recovery_codes"]) == 10
                and sec.mfa["resident"].recovery_code_hashes != codes, r.text)
        admin = web("boss")
        r = admin.post(TOKENS, json={"label": "for them", "username": "resident", "scopes": ["device:read"]})
        c.check("an admin creates one for another account", r.status_code == 200, r.text)
        c.check("and lists everyone's", len(admin.get(TOKENS).json()["tokens"]) == 4)
    return c


if __name__ == "__main__":
    import sys
    sys.exit(1 if run().failures else 0)

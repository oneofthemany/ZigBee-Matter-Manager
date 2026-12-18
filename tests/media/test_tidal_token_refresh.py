"""
Tidal login renewal: a 401 from any TIDAL call renews the access token and
retries once, a renewed token is written back to the user's file, and a
refused renewal leaves the account reported logged out with its file kept.

No tidalapi and no network: the session is a fake with the attributes
TidalAccount reads, and its request object fails on cue.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import threading

from harness import Checker, TempSessions

from modules.media.sources import tidal as T
from modules.media.sources.tidal import TidalAccount


class FakeResponse:
    def __init__(self, code):
        self.status_code = code


class FakeHTTPError(Exception):
    """Shaped like requests.HTTPError: the response rides on the error."""

    def __init__(self, code):
        super().__init__(f"{code} Client Error")
        self.response = FakeResponse(code)


class WrappedError(Exception):
    """Like a tidalapi error raised `from` the HTTPError."""


class FakeRequests:
    """Fails with ``codes`` in turn, then answers; records every call."""

    def __init__(self, session, codes=(), wrap=False):
        self.session = session
        self.codes = list(codes)
        self.wrap = wrap
        self.calls = []

    def request(self, method, path, *a, **kw):
        self.calls.append((path, self.session.access_token))
        if self.codes:
            err = FakeHTTPError(self.codes.pop(0))
            if self.wrap:
                raise WrappedError("wrapped") from err
            raise err
        return {"ok": path}


class FakeSession:
    def __init__(self, codes=(), refresh="renew", wrap=False):
        self.token_type = "Bearer"
        self.access_token = "old"
        self.refresh_token = "r1"
        self.expiry_time = 1234.0
        # "renew": succeeds; "false": returns False; "raise": raises.
        self.refresh = refresh
        self.refreshes = 0
        self.request = FakeRequests(self, codes, wrap)

    def token_refresh(self, refresh_token):
        self.refreshes += 1
        if self.refresh == "raise":
            raise RuntimeError("invalid_grant: token revoked")
        if self.refresh == "false":
            return False
        self.access_token = f"new{self.refreshes}"
        return True

    def check_login(self):
        return True


def _account(tmp, session) -> TidalAccount:
    acct = TidalAccount("alice", available=True)
    acct._session = session
    acct._persisted_token = "old"     # as if loaded from its file
    acct._guard_requests()
    return acct


def _saved(acct) -> dict:
    try:
        with open(acct.session_path) as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


class Warnings(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


def _status_detection(c: Checker) -> None:
    c.section("401 detection")
    c.check("status on the error", T._http_status(FakeHTTPError(401)) == 401)
    try:
        try:
            raise FakeHTTPError(401)
        except FakeHTTPError as e:
            raise WrappedError("x") from e
    except WrappedError as w:
        c.check("status down the cause chain", T._http_status(w) == 401)
    c.check("none for a plain error", T._http_status(ValueError("x")) is None)


def _renews_and_retries(c: Checker) -> None:
    c.section("a 401 renews and retries once (a1)")
    with TempSessions(T) as tmp:
        s = FakeSession(codes=[401])
        acct = _account(tmp, s)
        out = s.request.request("GET", "tracks/363039306")
        c.check("the call succeeds", out == {"ok": "tracks/363039306"}, out)
        c.check("one renewal", s.refreshes == 1, s.refreshes)
        c.check("retried once, with the new token",
                s.request.calls == [("tracks/363039306", "old"),
                                    ("tracks/363039306", "new1")], s.request.calls)

    with TempSessions(T) as tmp:
        s = FakeSession(codes=[401], wrap=True)
        acct = _account(tmp, s)
        out = s.request.request("GET", "search")
        c.check("a 401 tidalapi re-raised as its own error is renewed too",
                out == {"ok": "search"} and s.refreshes == 1, (out, s.refreshes))

    with TempSessions(T) as tmp:
        s = FakeSession(codes=[401, 401])
        acct = _account(tmp, s)
        try:
            s.request.request("GET", "tracks/1")
            raised = None
        except FakeHTTPError as e:
            raised = e
        c.check("a second 401 is raised, not retried again",
                raised is not None and len(s.request.calls) == 2
                and s.refreshes == 1, (raised, s.request.calls, s.refreshes))

    with TempSessions(T) as tmp:
        s = FakeSession(codes=[404])
        acct = _account(tmp, s)
        try:
            s.request.request("GET", "tracks/1")
            raised = None
        except FakeHTTPError as e:
            raised = e
        c.check("any other error passes through untouched",
                raised is not None and s.refreshes == 0 and len(s.request.calls) == 1)

    with TempSessions(T) as tmp:
        s = FakeSession()
        acct = _account(tmp, s)
        acct._guard_requests()
        s.request.codes = [401]
        s.request.request("GET", "tracks/1")
        c.check("guarding twice does not stack wrappers",
                s.refreshes == 1 and len(s.request.calls) == 2, s.request.calls)

    with TempSessions(T) as tmp:
        s = FakeSession()
        acct = _account(tmp, s)
        s.access_token = "other-thread"
        c.check("a token renewed meanwhile by another call is reused",
                acct._renew_login("old") is True and s.refreshes == 0)


def _persists(c: Checker) -> None:
    c.section("a changed token is written back (a2)")
    with TempSessions(T) as tmp:
        s = FakeSession(codes=[401])
        acct = _account(tmp, s)
        s.request.request("GET", "tracks/1")
        saved = _saved(acct)
        c.check("renewal by ZMM rewrites the file",
                saved.get("access_token") == "new1" and saved.get("refresh_token") == "r1",
                saved)
        mode = stat.S_IMODE(os.stat(acct.session_path).st_mode)
        c.check("still owner-only", mode == 0o600, oct(mode))

    with TempSessions(T) as tmp:
        s = FakeSession()
        acct = _account(tmp, s)
        s.request.request("GET", "tracks/1")
        c.check("an unchanged token writes nothing", not os.path.exists(acct.session_path))
        # tidalapi renewing by itself, inside the call.
        s.access_token, s.refresh_token = "lib-renewed", "r2"
        s.request.request("GET", "tracks/2")
        saved = _saved(acct)
        c.check("renewal by tidalapi itself is written back too",
                saved.get("access_token") == "lib-renewed"
                and saved.get("refresh_token") == "r2", saved)


def _refused(c: Checker) -> None:
    c.section("a refused renewal (a3)")
    for mode in ("false", "raise"):
        with TempSessions(T) as tmp:
            tmp.write_account("alice", token="old")
            s = FakeSession(codes=[401, 401, 401], refresh=mode)
            acct = _account(tmp, s)
            catch = Warnings()
            T.logger.addHandler(catch)
            try:
                errors = 0
                for _ in range(2):
                    try:
                        s.request.request("GET", "tracks/1")
                    except FakeHTTPError:
                        errors += 1
            finally:
                T.logger.removeHandler(catch)
            c.check(f"[{mode}] the call fails as before, no retry loop",
                    errors == 2 and len(s.request.calls) == 2, s.request.calls)
            renew = [l for l in catch.lines if "fresh login is needed" in l]
            c.check(f"[{mode}] one warning naming the user",
                    len(renew) == 1 and "alice" in renew[0], catch.lines)
            status = asyncio.run(acct.status())
            c.check(f"[{mode}] status reports logged out",
                    status == {"state": "logged_out"}, status)
            c.check(f"[{mode}] the session file is kept",
                    os.path.exists(acct.session_path))

            # A fresh login clears it.
            s.access_token = "after-login"
            acct._persist_session()
            status = asyncio.run(acct.status())
            c.check(f"[{mode}] a new login clears the logged-out state",
                    status.get("state") == "logged_in", status)


def _concurrent(c: Checker) -> None:
    c.section("concurrent 401s renew once")
    with TempSessions(T) as tmp:
        s = FakeSession()
        acct = _account(tmp, s)
        gate = threading.Barrier(4)
        inner = s.request

        def fail_once(method, path, *a, **kw):
            token = s.access_token
            inner.calls.append((path, token))
            if token == "old":
                gate.wait(timeout=5)
                raise FakeHTTPError(401)
            return {"ok": path}

        inner.request = fail_once
        acct._guard_requests()
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            inner.request("GET", "tracks/1"))) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        c.check("all four succeed", len(results) == 4, results)
        c.check("with a single renewal", s.refreshes == 1, s.refreshes)


def run() -> Checker:
    c = Checker("tidal-token-refresh")
    for part in (_status_detection, _renews_and_retries, _persists, _refused,
                 _concurrent):
        part(c)
    return c


if __name__ == "__main__":
    import sys
    sys.exit(1 if run().failures else 0)

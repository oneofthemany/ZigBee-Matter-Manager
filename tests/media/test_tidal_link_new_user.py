"""
Linking Tidal for a user with no saved session: the account made by the login
route has never been loaded, so login_start must build its session, and a login
that cannot start must say why rather than claim tidalapi is missing.

tidalapi is replaced by a fake module for the duration; nothing logs in.
"""

from __future__ import annotations

import ast
import asyncio
import sys
import types
from concurrent.futures import Future

from harness import REPO, Checker, TempSessions

from modules.media.sources import tidal as T
from modules.media.sources.tidal import TidalLoginError, TidalSource


class _Quality:
    high = "HIGH"


class _Login:
    verification_uri_complete = "link.tidal.com/ABCDE"


class _Session:
    """What _build_session and login_start touch on a tidalapi.Session."""

    refuse = False      # login_oauth raises, as TIDAL being unreachable does

    def __init__(self):
        self.audio_quality = None
        self.futures = []

    def login_oauth(self):
        if _Session.refuse:
            raise ConnectionError("auth.tidal.com unreachable")
        fut = Future()
        self.futures.append(fut)
        return _Login(), fut

    def check_login(self):
        return False


class _BrokenSession(_Session):
    def __init__(self):
        raise RuntimeError("session init blew up")


def _fake_tidalapi(session_cls) -> types.ModuleType:
    mod = types.ModuleType("tidalapi")
    mod.Session = session_cls
    mod.Quality = _Quality
    return mod


class _FakeTidalapi:
    def __init__(self, session_cls=_Session):
        self.mod = _fake_tidalapi(session_cls)

    def __enter__(self):
        self.saved = sys.modules.get("tidalapi")
        sys.modules["tidalapi"] = self.mod
        return self

    def __exit__(self, *exc):
        if self.saved is None:
            sys.modules.pop("tidalapi", None)
        else:
            sys.modules["tidalapi"] = self.saved
        _Session.refuse = False
        return False


def _source() -> TidalSource:
    src = TidalSource(enabled=True)
    src._available = True
    return src


async def _start(acct):
    """login_start, then settle the background wait it spawns."""
    try:
        return await acct.login_start(), None
    except TidalLoginError as e:
        return None, str(e)
    finally:
        for f in getattr(acct._session, "futures", []):
            if not f.done():
                f.set_result(None)
        await asyncio.sleep(0)


def _new_user(c: Checker) -> None:
    c.section("a user with no session file links")
    with TempSessions(T) as tmp, _FakeTidalapi():
        src = _source()
        acct = src.account("alice", create=True)
        c.check("no file on disk", tmp.names() == [], tmp.names())
        link, err = asyncio.run(_start(acct))
        c.check("login_start returns a link",
                link == "https://link.tidal.com/ABCDE", (link, err))
        c.check("the session was built", acct._session is not None)


def _failures(c: Checker) -> None:
    c.section("a login that cannot start says why")
    with TempSessions(T), _FakeTidalapi():
        _Session.refuse = True
        acct = _source().account("bob", create=True)
        link, err = asyncio.run(_start(acct))
        c.check("TIDAL refusing is reported",
                link is None and err and "unreachable" in err, err)
        c.check("and not as a missing install",
                err and "not installed" not in err, err)

    with TempSessions(T), _FakeTidalapi(_BrokenSession):
        acct = _source().account("carol", create=True)
        link, err = asyncio.run(_start(acct))
        c.check("a session that cannot be built is reported",
                link is None and err and "session" in err.lower(), err)

    with TempSessions(T):
        src = TidalSource(enabled=True)        # tidalapi not importable
        acct = src.account("dave", create=True)
        link, err = asyncio.run(_start(acct))
        c.check("only a real missing install says so",
                link is None and err and "not installed" in err, err)


def _route(c: Checker) -> None:
    c.section("the login route passes the reason on")
    path = REPO / "routes" / "media_routes.py"
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next((n for n in ast.walk(tree)
               if isinstance(n, ast.AsyncFunctionDef) and n.name == "tidal_login"), None)
    c.check("tidal_login exists", fn is not None)
    if fn is None:
        return
    body = ast.get_source_segment(src, fn) or ""
    c.check("no blanket 'not installed/enabled'",
            "not installed/enabled" not in body, body[:300])
    c.check("it catches TidalLoginError", "TidalLoginError" in body, body[:300])


def run() -> Checker:
    c = Checker("tidal-link-new-user")
    for part in (_new_user, _failures, _route):
        part(c)
    return c


if __name__ == "__main__":
    sys.exit(1 if run().failures else 0)

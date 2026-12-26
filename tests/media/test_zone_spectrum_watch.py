"""
The zone spectrum is computed and sent only while a socket watches it
(open-zone.md §A.1): ConnectionManager's watch protocol and the engine gate.
"""

from __future__ import annotations

import asyncio
import json

from harness import Checker, REPO  # noqa: F401  (REPO sets sys.path)

from routes.websocket_routes import ConnectionManager, WATCHABLE
from modules.media import cast_sync


class _WS:
    def __init__(self, fail: bool = False):
        self.sent, self.fail = [], fail

    async def accept(self):
        pass

    async def send_text(self, text: str):
        if self.fail:
            raise ConnectionError("gone")
        self.sent.append(json.loads(text))


def _watch(topic: str, on: bool) -> str:
    return json.dumps({"type": "watch", "topic": topic, "on": on})


def run() -> Checker:
    c = Checker("zone_spectrum_watch")
    asyncio.run(_protocol(c))
    asyncio.run(_engine_gate(c))
    return c


async def _protocol(c: Checker) -> None:
    c.section("a feed goes only to the sockets that watch it")
    m = ConnectionManager()
    a, b = _WS(), _WS()
    await m.connect(a)
    await m.connect(b)
    c.check("nobody watches at first", not m.watching("zone_spectrum"))
    c.check("the spectrum is a watchable feed", "zone_spectrum" in WATCHABLE)

    m.handle_message(a, _watch("zone_spectrum", True))
    c.check("a watch turns it on", m.watching("zone_spectrum"))
    await m.send_topic("zone_spectrum", {"type": "zone_spectrum", "payload": {}})
    c.check("the watcher gets the frame", len(a.sent) == 1, a.sent)
    c.check("the other socket does not", b.sent == [], b.sent)

    m.handle_message(a, _watch("zone_spectrum", False))
    c.check("withdrawing turns it off", not m.watching("zone_spectrum"))

    m.handle_message(a, _watch("device_updated", True))
    m.handle_message(a, "not json")
    m.handle_message(a, json.dumps(["watch"]))
    c.check("unknown feeds and junk are ignored", m._watches.get(a) == set(),
            m._watches.get(a))

    c.check("a ping is answered, so a page can tell its socket is alive",
            m.handle_message(a, json.dumps({"type": "ping"})) == {"type": "pong"})
    c.check("nothing else is", m.handle_message(a, _watch("zone_spectrum", False)) is None
            and m.handle_message(a, "not json") is None)

    m.handle_message(b, _watch("zone_spectrum", True))
    m.disconnect(b)
    c.check("a closed socket stops watching", not m.watching("zone_spectrum"))

    stranger = _WS()
    m.handle_message(stranger, _watch("zone_spectrum", True))
    c.check("an unaccepted socket cannot watch", not m.watching("zone_spectrum"))

    dead = _WS(fail=True)
    await m.connect(dead)
    m.handle_message(dead, _watch("zone_spectrum", True))
    await m.send_topic("zone_spectrum", {"type": "zone_spectrum", "payload": {}})
    c.check("a socket that fails a send is dropped",
            dead not in m.active_connections and not m.watching("zone_spectrum"))


async def _engine_gate(c: Checker) -> None:
    c.section("the engine asks the websocket layer, not the connection count")
    import routes.websocket_routes as wr
    saved = wr.manager
    try:
        wr.manager = ConnectionManager()
        ws = _WS()
        await wr.manager.connect(ws)
        c.check("a connected but unwatching page costs no FFT",
                not cast_sync._spectrum_watched())
        wr.manager.handle_message(ws, _watch("zone_spectrum", True))
        c.check("a watching page does", cast_sync._spectrum_watched())
        await cast_sync._broadcast_spectrum({"bands": [1, 2]})
        c.check("and receives the frame as a zone_spectrum event",
                ws.sent == [{"type": "zone_spectrum",
                             "payload": {"bands": [1, 2]}}], ws.sent)
    finally:
        wr.manager = saved

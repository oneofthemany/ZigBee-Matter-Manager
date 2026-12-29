"""The zone a Hue gradient strip follows: /api/device/{ieee}/music, like any device control (docs/hue-sync.md)."""

from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import FastAPI, HTTPException

from modules.light_shows import DEFAULT, FIELDS


def register_hue_music_routes(app: FastAPI, get_music: Callable[[], Any]) -> None:
    def _music():
        m = get_music()
        if m is None:
            raise HTTPException(503, "Music sync not initialised")
        return m

    @app.get("/api/device/{ieee}/music")
    async def read_music(ieee: str):
        return _music().status(ieee)

    @app.put("/api/device/{ieee}/music")
    async def follow_music(ieee: str, body: Dict[str, Any]):
        m = _music()
        try:
            show = m.library.show(body["show"]) if body.get("show") else {k: body[k] for k in DEFAULT if k in body}
            await m.set(ieee, str(body.get("zone") or ""), str(show.get("preset") or body.get("preset") or ""), int(body.get("offset_ms") or 0),
                        str(body.get("look") or "disco"), show)
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e))
        return m.status(ieee)

    @app.post("/api/device/{ieee}/music/tempo")
    async def correct_tempo(ieee: str, body: Dict[str, Any]):
        m = _music()
        try:
            m.correct(ieee, float(body.get("times") or 0))
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e))
        return m.status(ieee)

    # Colour sets and shows belong to the house; the strip in the path is only the one being looked at.
    @app.put("/api/device/{ieee}/music/{kind}")
    async def keep(ieee: str, kind: str, body: Dict[str, Any]):
        m = _music()
        try:
            if kind == "sets":
                saved = m.library.save_set(body.get("name"), body.get("colours"), body.get("id"))
            elif kind == "shows":
                now = m.status(ieee)
                saved = m.library.save_show(body.get("name"), {k: body.get(k, now[k]) for k in FIELDS}, body.get("id"))
            else:
                raise HTTPException(404, "Not found")
        except (TypeError, ValueError) as e:
            raise HTTPException(400, str(e))
        return {**m.status(ieee), "saved": saved}

    @app.delete("/api/device/{ieee}/music/{kind}/{key}")
    async def drop(ieee: str, kind: str, key: str):
        m = _music()
        try:
            {"sets": m.delete_set, "shows": m.library.delete_show}[kind](key)
        except KeyError:
            raise HTTPException(404, "Not found")
        except ValueError as e:
            raise HTTPException(400, str(e))
        return m.status(ieee)

    @app.get("/api/device/{ieee}/music/dj")
    async def read_dj(ieee: str):
        return _music().dj_seen(ieee)

    @app.get("/api/device/{ieee}/music/dj/live")
    async def live_dj(ieee: str):
        return _music().dj_live(ieee)

    @app.post("/api/device/{ieee}/music/dj")
    async def dj(ieee: str, body: Dict[str, Any]):
        m = _music()
        try:
            said = m.dj(ieee, body)
        except (AttributeError, TypeError, ValueError) as e:
            raise HTTPException(400, str(e))
        return {**m.status(ieee), **said}

    @app.delete("/api/device/{ieee}/music")
    async def forget_music(ieee: str):
        m = _music()
        await m.forget(ieee)
        return m.status(ieee)

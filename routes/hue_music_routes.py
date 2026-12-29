"""The zone a Hue gradient strip follows: /api/device/{ieee}/music, like any device control (docs/hue-sync.md)."""

from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import FastAPI, HTTPException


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
            await m.set(ieee, str(body.get("zone") or ""), str(body.get("preset") or ""), int(body.get("offset_ms") or 0),
                        str(body.get("look") or "disco"))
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

    @app.delete("/api/device/{ieee}/music")
    async def forget_music(ieee: str):
        m = _music()
        await m.forget(ieee)
        return m.status(ieee)

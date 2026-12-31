"""A Hue gradient strip's colour presets: /api/device/{ieee}/preset, like any device control (docs/hue-sync.md)."""

from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import FastAPI, HTTPException


def register_hue_preset_routes(app: FastAPI, get_presets: Callable[[], Any]) -> None:
    def _presets():
        p = get_presets()
        if p is None:
            raise HTTPException(503, "Presets not initialised")
        return p

    @app.get("/api/device/{ieee}/preset")
    async def read_preset(ieee: str):
        return _presets().status(ieee)

    @app.put("/api/device/{ieee}/preset")
    async def play_preset(ieee: str, body: Dict[str, Any]):
        p = _presets()
        try:
            await p.start(ieee, str(body.get("preset") or ""), body.get("motion") is not False, str(body.get("speed") or "medium"))
        except (ValueError, RuntimeError, OSError, TimeoutError) as e:
            raise HTTPException(400, str(e) or "The strip isn't answering")
        return p.status(ieee)

    @app.delete("/api/device/{ieee}/preset")
    async def stop_preset(ieee: str):
        p = _presets()
        try:
            await p.stop(ieee)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return p.status(ieee)

"""ZMM in the Hue bridge's place: /api/huesync/bridge, admin-only (docs/hue-sync.md)."""

from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import Depends, FastAPI, HTTPException

from modules.auth_middleware import require_scope


def register_hue_bridge_routes(app: FastAPI, get_bridge: Callable[[], Any]) -> None:
    """Register before the Hue Sync setup routes, whose /{dev_id} would take these paths."""

    def _bridge():
        b = get_bridge()
        if b is None:
            raise HTTPException(503, "Hue Sync not initialised")
        return b

    @app.get("/api/huesync/bridge")
    async def read_bridge(_=Depends(require_scope("admin"))):
        return await _bridge().status()

    @app.put("/api/huesync/bridge")
    async def move_box(body: Dict[str, Any], _=Depends(require_scope("admin"))):
        try:
            _bridge().move(str(body.get("to") or ""))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"moving": body["to"]}

    @app.post("/api/huesync/bridge/way-back")
    async def save_way_back(_=Depends(require_scope("admin"))):
        try:
            return await _bridge().save_way_back()
        except ValueError as e:
            raise HTTPException(400, str(e))

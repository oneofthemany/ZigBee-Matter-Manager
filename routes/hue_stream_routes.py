"""The Hue strip speed test: /api/huesync/strip-test, admin-only (docs/hue-sync.md)."""

from __future__ import annotations

from typing import Any, Callable, Dict

from fastapi import Depends, FastAPI, HTTPException

from modules import hue_stream
from modules.hue_bridge import get_hue_bridge
from modules.hue_music import get_hue_music
from modules.hue_presets import get_hue_presets
from modules.auth_middleware import require_scope


def register_hue_stream_routes(app: FastAPI, get_zigbee_service: Callable[[], Any]) -> None:
    """Register before the Hue Sync setup routes, whose /{dev_id} would take this path."""

    def view() -> Dict[str, Any]:
        return {**hue_stream.test_status(), "strips": hue_stream.strips(get_zigbee_service())}

    @app.get("/api/huesync/strip-test")
    async def read_strip_test(_=Depends(require_scope("admin"))):
        return view()

    @app.post("/api/huesync/strip-test")
    async def start_strip_test(body: Dict[str, Any], _=Depends(require_scope("admin"))):
        bridge = get_hue_bridge()
        if bridge is not None and bridge.sender is not None and bridge.sender.streaming.is_set():
            raise HTTPException(400, "The strip is following the TV. Switch light sync off first")
        presets = get_hue_presets()
        if presets is not None and str(body.get("ieee") or "") in presets.players:
            raise HTTPException(400, "The strip is playing a preset. Stop it first")
        music = get_hue_music()
        if music is not None and str(body.get("ieee") or "") in music.followers:
            raise HTTPException(400, "The strip is following music. Stop that first")
        try:
            hue_stream.start_test(get_zigbee_service(), str(body.get("ieee") or ""))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return view()

    @app.delete("/api/huesync/strip-test")
    async def stop_strip_test(_=Depends(require_scope("admin"))):
        await hue_stream.stop_test()
        return view()

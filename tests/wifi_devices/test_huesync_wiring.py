"""
What surrounds the sync box: ZMM without the Rust wheel, the setup routes, Wi-Fi
devices in Frames and chambers through their real routes, and the image build.
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
import tempfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

from harness import REPO, Checker

import test_shelly as T

from modules import huesync as H
from modules import lan_devices as L
from modules import shelly as S

WHEEL = SimpleNamespace(MODES=["video", "music", "game"], INTENSITIES=["subtle", "moderate", "high", "intense"])
BOX, TWO, BLIND = "huesync::box", "shelly::two", "shelly::blind"


def _device(hub, dev_id, state, controls, caps):
    dev = L.LanDevice(hub, {"id": dev_id, "name": dev_id.title(), "host": "10.0.0.9", "port": 443})
    dev.state, dev.controls, dev.caps, dev.online = state, controls, caps, True
    hub.devices[dev_id] = dev
    return dev


def _hubs(tmp: Path):
    shelly, hue = S.ShellyHub(path=tmp / "s.json"), H.HueSyncHub(path=tmp / "h.json")
    hue.enabled = True
    for dev_id, status in (("two", T.PLUS_2PM), ("blind", T.PLUS_2PM_COVER)):
        state, controls, caps, _ = S.gen2_normalise(status)
        _device(shelly, dev_id, state, controls, caps)
    _device(hue, "box", {"on": True, "mode": "video"}, H.controls_for({"input1": "Player", "input2": "Console"}), ["switch"])
    return shelly, hue


def _without_wheel(c: Checker, tmp: Path) -> None:
    c.section("without the Rust wheel")
    real = sys.modules.get("zmm_huesync")
    sys.modules["zmm_huesync"] = ModuleType("zmm_huesync")
    try:
        spec = importlib.util.spec_from_file_location("huesync_bare", H.__file__)
        bare = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(bare)
        c.check("the crate's source folder isn't taken for the wheel", bare.zmm_huesync is None)
    finally:
        sys.modules.pop("zmm_huesync")
        if real:
            sys.modules["zmm_huesync"] = real
    path = tmp / "none.json"
    path.write_text('{"enabled": true, "devices": [{"id": "box", "name": "Box", "host": "10.0.0.9", "port": 443}]}')
    hub = H.HueSyncHub(path=path)

    async def go():
        await hub.start()
        c.check("ZMM starts, with the box waiting", hub.enabled and hub.devices["box"].session is None)
        c.check("and says it isn't in this build", hub.status()["built"] is False and "isn't in this build" in hub.status()["error"])
        r = await hub.devices["box"].send_command("on")
        c.check("a command fails plainly", r["success"] is False, r)
        for what in (hub.set_enabled(True), hub.add({"host": "10.0.0.9"})):
            try:
                await what
                c.check("nothing can be switched on or paired", False)
            except ValueError as e:
                c.check("nothing can be switched on or paired", str(e) == H.NOT_BUILT, e)
        c.check("it can still be removed", await hub.delete("box") and not hub.devices)
        await hub.stop()
    asyncio.run(go())


def _routes(c: Checker, tmp: Path) -> None:
    try:
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
    except ImportError:
        print("\n  routes skipped (fastapi not installed)")
        return
    import routes.chamber_routes as chambers
    import routes.frame_routes as frames
    from modules.auth import User
    from modules.auth_middleware import Principal
    from routes.lan_device_routes import register_lan_device_routes

    shelly, hue = _hubs(tmp)
    zigbee = {"ieee": "aa", "friendly_name": "Lamp", "capability_list": ["light", "on_off"], "settings": {},
              "capabilities": [{"id": 1, "inputs": [{"id": 6}], "outputs": []}]}

    async def device_list():
        return [zigbee]
    svc = SimpleNamespace(devices={"aa": object()}, device_settings={}, get_device_list_async=device_list,
                          _save_json=lambda *a: None)
    app = FastAPI()
    app.state.lan_hubs = [shelly, hue]

    @app.middleware("http")
    async def sign_in(request: Request, call_next):
        user = request.headers.get("X-User", "root")
        scopes = {"admin"} if user == "root" else {"device:read", "device:write"}
        request.state.principal = Principal(User(username=user), scopes, auth_method="cookie")
        return await call_next(request)

    saved = chambers._load_config, frames._load_config
    chambers._load_config = frames._load_config = lambda: {"chambers": [{"id": "lounge", "name": "Lounge"}]}
    try:
        register_lan_device_routes(app, "huesync", lambda: hue, switchable=True)
        register_lan_device_routes(app, "shelly", lambda: shelly)
        chambers.register_chamber_routes(app, lambda: svc, lambda: None)
        frames.register_frame_routes(app, lambda: svc)
        api = TestClient(app)

        c.section("setup routes")
        alex = {"X-User": "alex"}
        c.check("only an admin sees or changes it", all(r.status_code == 403 for r in (
            api.get("/api/huesync/config", headers=alex), api.put("/api/huesync/config", headers=alex, json={}),
            api.post("/api/huesync", headers=alex, json={}))))
        c.check("the switch reads back", api.get("/api/huesync/config").json()["enabled"] is True)
        c.check("Shelly has no such switch", api.put("/api/shelly/config", json={"enabled": False}).status_code == 404)
        r = api.put("/api/huesync/box", json={"name": "TV", "token": "planted"})
        c.check("renamed, and a key from a browser is ignored", r.json()["name"] == "TV" and hue.creds("box") == {}, r.text)

        def cells(url="/api/frames/auto"):
            r = api.get(url).json()
            groups = r.get("groups") or [r]
            return {x["ieee"]: {**x, "group": g.get("key")} for g in groups for x in g["cells"]}

        c.section("Frames and chambers")
        got = cells()
        c.check("Wi-Fi devices have tiles beside Zigbee ones", set(got) == {"aa", BOX, TWO, BLIND}, list(got))
        ep = got[BOX]["endpoints"][0]
        c.check("the box: power, brightness and four drop-downs", ep["features"] == ["toggle", "brightness"]
                and [s["command"] for s in ep["selects"]] == ["light_sync", "mode", "intensity", "input"], ep)
        c.check("inputs by name", [o["label"] for o in ep["selects"][3]["options"]] == ["Player", "Console"])
        c.check("two relays: two switches", [e["features"] for e in got[TWO]["endpoints"]] == [["toggle"], ["toggle"]])
        c.check("a blind is a blind", got[BLIND]["kind"] == "cover" and set(got[BLIND]["features"]) == {
            "open", "close", "stop", "position"}, got[BLIND])
        c.check("they are in the frame builder too", set(cells("/api/frames/cells")) == set(got))
        r = api.post("/api/chambers/assign", json={"ieee": BOX, "chamber": "lounge"}).json()
        c.check("the box goes in a room", r["success"] and cells()[BOX]["group"] == "lounge", (r, cells()[BOX]["group"]))
        r = api.post("/api/chambers/assign/bulk", json={"ieees": [TWO, "shelly::gone"], "chamber": "lounge"}).json()
        c.check("so do several; an unknown one is skipped", r["assigned"] == [TWO] and r["skipped"] == ["shelly::gone"], r)
        api.post("/api/frames/hidden", json={"ieee": BOX, "hidden": True})
        c.check("it can be hidden", BOX not in cells() and svc.device_settings[BOX]["chamber"] == "lounge")
        hue.enabled = False
        c.check("switched off, it is nowhere", BOX not in cells("/api/frames/cells"))
        hue.enabled = True
    finally:
        chambers._load_config, frames._load_config = saved


def _rules(c: Checker, tmp: Path) -> None:
    c.section("rules")
    _, hue = _hubs(tmp)
    box = hue.devices["box"]
    c.check("a reading offers its values", box.value_options("mode") == ["video", "music", "game"]
            and box.value_options("input") == ["input1", "input2"] and box.value_options("state") == ["ON", "OFF"]
            and box.value_options("level") is None)
    c.check("every control is a command", {x["command"] for x in box.get_control_commands()} == {
        "on", "off", "toggle", "light_sync", "mode", "intensity", "brightness", "input"})


def _image(c: Checker, tmp: Path) -> None:
    c.section("image build")

    def containerfile(settings: str) -> str:
        r = subprocess.run(["bash", "-c", f"set +u; source ./build.sh >/dev/null 2>&1; CLONE_DIR='{tmp}' {settings} "
                            "write_containerfile >/dev/null"], cwd=REPO, capture_output=True, text=True, timeout=30)
        out = tmp / "Containerfile"
        text = out.read_text() if out.exists() else r.stderr
        out.unlink(missing_ok=True)
        return text

    def has(settings):
        text = containerfile(settings)
        return "AS wheel-huesync" in text, "zmm_huesync-*.whl" in text, "AS rust-toolchain" in text

    c.check("an older updater builds it with the appender", has("WITH_APPENDER=true WITH_EQ=true") == (True, True, True))
    c.check("it can be left out", has("WITH_APPENDER=true WITH_HUESYNC=false") == (False, False, True))
    c.check("or be the only crate", has("WITH_APPENDER=false WITH_HUESYNC=true") == (True, True, True))
    c.check("with no Rust there is no toolchain", has("WITH_APPENDER=false") == (False, False, False))


def run() -> Checker:
    c = Checker("huesync_wiring")
    saved_wheel, saved_secrets = H.zmm_huesync, L.SECRETS_FILE
    with tempfile.TemporaryDirectory() as folder:
        tmp = Path(folder)
        L.SECRETS_FILE = str(tmp / "secrets.yaml")
        try:
            H.zmm_huesync = None
            _without_wheel(c, tmp)
            H.zmm_huesync = saved_wheel or WHEEL
            _routes(c, tmp)
            _rules(c, tmp)
            _image(c, tmp)
        finally:
            H.zmm_huesync, L.SECRETS_FILE = saved_wheel, saved_secrets
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

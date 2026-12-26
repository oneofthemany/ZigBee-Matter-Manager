"""
The flash confirmation (the speaker's ZMM name, else its MAC tail) and the
server side of the browser path: restarts admitted by chip MAC, the boot
report, uploaded backups and the flash check.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from harness import Checker, fake_sysfs

from modules import esp_serial as S

MAC = "A0:85:E3:E8:8A:58"


def _manager(root: Path, names=None) -> S.EspSerialManager:
    sysfs = fake_sysfs(root, {"ttyACM0": ("303a", MAC)})
    (root / "dev").mkdir()
    (root / "dev" / "ttyACM0").touch()
    return S.EspSerialManager(lambda: None, sysfs=str(sysfs), dev_root=str(root / "dev"), root=root / "data",
                              names=names or (lambda: {}))


def _refused(c: Checker, label: str, fn, exc=ValueError, needle: str = "") -> None:
    try:
        fn()
        c.check(label, False, "not refused")
    except exc as e:
        c.check(label, needle in str(e), e)


def _confirm(c: Checker) -> None:
    c.section("confirm by name (a5)")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        m = _manager(root, names=lambda: {MAC: "Kitchen speaker"})
        img = m.save_image(b"\xe9" + b"\x00" * 4095, "factory.bin")
        meta = {"id": "b1", "kind": "backup", "port_key": f"usb:{MAC}", "mac": MAC}
        (root / "data" / "backups").mkdir(parents=True)
        (root / "data" / "backups" / "b1.json").write_text(json.dumps(meta))
        _refused(c, "a named speaker refuses its MAC tail",
                 lambda: m.flash_precheck("ttyACM0", f"image:{img['id']}", "E88A58", True, False),
                 needle="Kitchen speaker")
        m.flash_precheck("ttyACM0", f"image:{img['id']}", "  kitchen  SPEAKER ", True, False)
        c.check("and takes its name, case and spacing aside", True)

        m2 = _manager(root / "u", names=lambda: {})
        img2 = m2.save_image(b"\xe9" + b"\x00" * 4095, "factory.bin")
        (root / "u" / "data" / "backups").mkdir(parents=True)
        (root / "u" / "data" / "backups" / "b1.json").write_text(json.dumps(meta))
        _refused(c, "an unnamed speaker refuses a name",
                 lambda: m2.flash_precheck("ttyACM0", f"image:{img2['id']}", "Kitchen speaker", True, False),
                 needle="E88A58")
        m2.flash_precheck("ttyACM0", f"image:{img2['id']}", "e88a58", True, False)
        c.check("and takes the end of its MAC", True)

    with tempfile.TemporaryDirectory() as tmp:
        from modules import esphome
        reg = Path(tmp) / "esphome_devices.json"
        reg.write_text(json.dumps({"devices": [
            {"id": "home-assistant-voice-090899", "name": "Kitchen speaker", "host": "192.168.1.170",
             "port": 6053, "mac": "a0:85:e3:e8:8a:58"},
            {"id": "plug", "name": "Plug", "host": "192.168.1.9", "port": 6053}]}))
        before = esphome.get_esphome_hub()
        esphome.set_esphome_hub(esphome.ESPHomeHub(path=reg))
        try:
            c.check("the name comes from ZMM's ESPHome registry, by MAC",
                    S.esphome_names() == {MAC: "Kitchen speaker"}, S.esphome_names())
        finally:
            esphome.set_esphome_hub(before)
        c.check("no ESPHome hub, no names", before is not None or S.esphome_names() == {})


def _server(c: Checker) -> None:
    import hashlib
    c.section("browser path, server side (a8)")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        m = _manager(root, names=lambda: {MAC: "Kitchen speaker"})
        _refused(c, "a restart without acknowledgement is refused",
                 lambda: m.browser_admit(MAC, None, False), needle="safe mode")
        _refused(c, "a malformed MAC is refused", lambda: m.browser_admit("nope", True, False), needle="MAC")
        r = m.browser_admit("a0-85-e3-e8-8a-58", True, False)
        c.check("a first restart is admitted and keyed as the hub keys it",
                r["cooldown_violated_s"] == 0 and m.ledger.remaining(f"usb:{MAC}") > 0, r)
        c.check("so the hub's port sees the same cooldown", m.ports()["ports"][0]["cooldown_s"] > 0)
        _refused(c, "a second inside 2 minutes is refused", lambda: m.browser_admit(MAC, True, False), S.CooldownError)
        r = m.browser_admit(MAC, True, False, connected=True)
        c.check("one learnt only by connecting is recorded and reported as breaking the cooldown",
                100 < r["cooldown_violated_s"] <= 120 and r["previous_restart_at"], r)
        boot = m.browser_boot(MAC, "rst:0x15 (USB_UART_CHIP_RESET),boot:0x8 (SPI_FAST_FLASH_BOOT)\r\n"
                                    "[C][safe_mode:084]: Unsuccessful boot attempts: 2\r\n")
        ledger = json.loads((root / "data" / "restarts.json").read_text())
        c.check("the boot the browser heard is read and recorded like the hub's",
                boot["boot_attempts"] == 2 and boot["booted_from_flash"] is True
                and ledger["devices"][f"usb:{MAC}"]["last_boot_attempts"] == 2, (boot, ledger))

        data = b"\xff" * (1024 * 1024)
        sha = hashlib.sha256(data).hexdigest()
        _refused(c, "a backup that is not a whole flash is refused",
                 lambda: m.save_browser_backup(data[:1000], MAC, "ESP32-S3", hashlib.sha256(data[:1000]).hexdigest()),
                 needle="whole flash")
        _refused(c, "a backup whose digest does not match is refused",
                 lambda: m.save_browser_backup(data, MAC, "ESP32-S3", "0" * 64), needle="damaged")
        img = m.save_image(b"\xe9" + b"\x00" * 4095, "factory.bin")
        m.ledger.path.unlink()
        _refused(c, "flashing before any backup is refused",
                 lambda: m.browser_flash(MAC, f"image:{img['id']}", "Kitchen speaker", True, False), needle="Back up")
        meta = m.save_browser_backup(data, MAC, "ESP32-S3", sha)
        stored = root / "data" / "backups" / f"{meta['id']}.bin"
        c.check("a backup is stored under data/esp_serial/backups, keyed by MAC, digest kept",
                stored.read_bytes() == data and meta["port_key"] == f"usb:{MAC}" and meta["sha256"] == sha
                and meta["source"] == "browser", meta)
        c.check("and counts as this speaker's backup on the hub too",
                any(b["id"] == meta["id"] for b in m.library()["backups"]) and m.browser_speaker(MAC)["backups"] == 1)
        _refused(c, "flashing needs the speaker's name typed",
                 lambda: m.browser_flash(MAC, f"image:{img['id']}", "E88A58", True, False), needle="Kitchen speaker")
        _refused(c, "and the acknowledgement",
                 lambda: m.browser_flash(MAC, f"image:{img['id']}", "Kitchen speaker", False, False), needle="safe mode")
        c.check("no refused check recorded a restart", m.ledger.remaining(f"usb:{MAC}") == 0)
        ok = m.browser_flash(MAC, f"image:{img['id']}", "kitchen speaker", True, False)
        c.check("a passing check returns the image digest and records the restart",
                ok["source"]["sha256"] == img["sha256"] and m.ledger.remaining(f"usb:{MAC}") > 0, ok)
        _refused(c, "a second flash inside the cooldown is refused",
                 lambda: m.browser_flash(MAC, f"image:{img['id']}", "Kitchen speaker", True, False), S.CooldownError)
        c.check("the hub flash precheck accepts a browser-made backup",
                m.flash_precheck("ttyACM0", f"image:{img['id']}", "Kitchen speaker", True, True)["key"] == f"usb:{MAC}")


def _routes(c: Checker) -> None:
    c.section("browser routes")
    try:
        from fastapi import FastAPI, Request
        from fastapi.testclient import TestClient
    except ImportError:
        print("\n  skipped (fastapi not installed)")
        return
    import hashlib

    from modules.auth import User
    from modules.auth_middleware import Principal
    from modules.auth_scopes import scope_for_path
    from routes.esp_serial_routes import register_esp_serial_routes

    paths = (("/api/esp-serial/browser/admit", "POST"), ("/api/esp-serial/browser/boot", "POST"),
             ("/api/esp-serial/browser/backups", "POST"), ("/api/esp-serial/browser/flash", "POST"),
             (f"/api/esp-serial/browser/speakers/{MAC}", "GET"), ("/api/esp-serial/images/x/download", "GET"))
    c.check("every browser route is admin in the scope table", all(scope_for_path(p, v) == "admin" for p, v in paths))
    with tempfile.TemporaryDirectory() as tmp:
        m = _manager(Path(tmp))
        app = FastAPI()

        @app.middleware("http")
        async def sign_in(request: Request, call_next):
            user = request.headers.get("X-User")
            if user:
                scopes = {"admin"} if user == "root" else {"device:read", "device:write"}
                request.state.principal = Principal(User(username=user), scopes, auth_method="cookie")
            return await call_next(request)

        register_esp_serial_routes(app, lambda: m)
        api = TestClient(app)
        root_h, alex = {"X-User": "root"}, {"X-User": "alex"}
        data = b"\xff" * (1024 * 1024)
        up = f"/api/esp-serial/browser/backups?mac={MAC}&chip=ESP32-S3"
        hdr = {"Content-Type": "application/octet-stream", "X-Content-SHA256": hashlib.sha256(data).hexdigest()}
        c.check("a household member can't upload a backup",
                api.post(up, headers={**alex, **hdr}, content=data).status_code == 403)
        c.check("a household member can't admit a restart",
                api.post("/api/esp-serial/browser/admit", headers=alex,
                         json={"mac": MAC, "acknowledge_restart": True}).status_code == 403)
        r = api.post("/api/esp-serial/browser/admit", headers=root_h, json={"mac": MAC})
        c.check("without acknowledgement it is a 400 that says why", r.status_code == 400 and "safe mode" in r.text, r.text)
        r = api.post("/api/esp-serial/browser/admit", headers=root_h, json={"mac": MAC, "acknowledge_restart": True})
        c.check("an admin's acknowledged restart is admitted", r.status_code == 200, r.text)
        r = api.post("/api/esp-serial/browser/admit", headers=root_h, json={"mac": MAC, "acknowledge_restart": True})
        c.check("the next inside the cooldown is a 429 with Retry-After",
                r.status_code == 429 and int(r.headers.get("retry-after", "0")) > 0, r.text)
        r = api.post(up, headers={**root_h, **hdr}, content=data)
        c.check("an admin uploads a backup", r.status_code == 200 and r.json()["port_key"] == f"usb:{MAC}", r.text)
        r = api.post(up, headers={**root_h, **hdr, "X-Content-SHA256": "0" * 64}, content=data)
        c.check("a damaged upload is a 400", r.status_code == 400, r.text)
        sp = api.get(f"/api/esp-serial/browser/speakers/{MAC}", headers=root_h).json()
        c.check("the speaker lookup gives the confirm text and its backups",
                sp["confirm"] == "E88A58" and sp["backups"] == 1 and sp["cooldown_s"] > 0, sp)
        img = m.save_image(b"\xe9" + b"\x00" * 4095, "factory.bin")
        r = api.get(f"/api/esp-serial/images/{img['id']}/download", headers=root_h)
        c.check("an admin can fetch an image for the browser to write", r.status_code == 200 and r.content[:1] == b"\xe9")
        r = api.post("/api/esp-serial/browser/flash", headers=root_h,
                     json={"mac": MAC, "source": f"image:{img['id']}", "confirm": "E88A58", "acknowledge_restart": True})
        c.check("a browser flash inside the cooldown is a 429", r.status_code == 429, r.text)


def _vendored(c: Checker) -> None:
    import hashlib
    c.section("vendored esptool-js")
    bundle = Path(__file__).resolve().parents[2] / "static" / "vendor" / "esptool-js"
    c.check("bundle.js is the pinned esptool-js 0.8.0 build",
            hashlib.sha256((bundle / "bundle.js").read_bytes()).hexdigest()
            == "63ad69922748e250fda9b1949609a96179c5bf6ede150988cfd5e6c3230bb852")
    c.check("its licence ships with it", "Apache License" in (bundle / "LICENSE").read_text())


def run() -> Checker:
    c = Checker("browser")
    _confirm(c)
    _server(c)
    _routes(c)
    _vendored(c)
    return c

# Speakers on USB serial

**Settings → APIs → Speakers** (add it under *Add API*). Local control and
recovery for ESP32 speakers such as the Home Assistant Voice PE, over USB:
read the log, set Wi-Fi, read device facts, back up, flash and restore.

| File | |
|---|---|
| `modules/esp_serial.py` | ports, cooldown ledger, raw serial, log, Improv, images and backups, jobs |
| `modules/esp_esptool.py` | esptool sessions; parsers for esptool, partition tables and boot logs |
| `routes/esp_serial_routes.py` | `/api/esp-serial/*`, admin |
| `static/js/esp-serial-settings.js` | the sub-tabbed panel; Web Serial for a speaker on this computer |
| `static/js/esp-serial-browser.js` | info, backup and flash from this computer, through esptool-js |
| `static/vendor/esptool-js/` | esptool-js, vendored (see below) |
| `data/esp_serial/` | `restarts.json`, `backups/`, `images/` |
| `tests/esp_serial/` | a pty plays the speaker; esptool is a recording fake |

## Ports and the Zigbee radio

Only USB serial ports whose USB vendor is Espressif (`303a`) are offered, and
never the one `zigbee.port` resolves to — checked again on every request, so
a port named by hand is refused just the same. The container gets every
`/dev/ttyACM*` and `/dev/ttyUSB*` present at start, the radio among them. A
speaker plugged in later appears without a restart: `build.sh` binds the
host's `/dev` and adds `--device-cgroup-rule 'c 166:* rmw'`, so a new
`ttyACM` node shows up and can be opened. The rule covers ttyACM (major 166)
only, the class Espressif's USB-Serial/JTAG enumerates as; other device nodes
are visible by name but cannot be opened. Takes effect once the container is
recreated with the new `build.sh`.

## Resets

On Espressif's USB-Serial/JTAG the modem lines are the reset wires:

- RTS high with DTR low resets the chip;
- an RTS pulse with DTR high restarts it into the ROM download mode, where
  it waits, silent, instead of running its firmware.

So reading (log, Improv, the boot capture) opens the tty with `os.open`, raw,
without echo and with HUPCL off, and never sets DTR or RTS. pyserial's open
with `dtr=False, rts=False` walks the lines through a reset — don't.

An esptool session connects once (`--after no-reset-stub`), runs its steps
in that stub (`--before no-reset-no-sync`), and leaves through a fresh
`--before default-reset --after hard-reset` connection, whose reset sequence
lowers both lines first and so boots from flash. A hard reset straight from
the kept stub leaves the chip in the stub. A failed step still runs the exit.

## Cooldown and safe mode

ESPHome counts boots that end before 60 s of uptime and starts in safe mode —
no voice or audio, waiting for an update — after 10. One session is one
counted restart; ZMM allows one per speaker per 120 s, persisted by USB
serial (on these chips, the MAC), and records it before the reset since a
failure can reset too. Restarting requests need `acknowledge_restart: true`
(the panel's checkbox); `override_cooldown` is for a speaker already failing.

The port is opened before the final reset and the boot is read for 6 s:
`boot_attempts` (ESPHome's count), `safe_mode_active`, and `booted_from_flash`
from the ROM banner. `false` there means the speaker is in download mode:
unplug and replug it.

## Wi-Fi

Improv over serial (`improv_serial:` in the firmware): the current state and
device info, and sending SSID and password. The password goes to the speaker
only; ZMM neither logs nor stores it.

## Backup, flash, restore

A backup reads the whole detected flash (esptool's stub checks each block
against an MD5 the chip computes) into `data/esp_serial/backups/` with its
SHA-256. It holds the speaker's saved settings, Wi-Fi password included.

Flashing writes a factory or full-flash image (first byte `0xE9`, the
bootloader header) at offset 0, or a backup to restore. It is refused unless
that speaker has a backup, and needs the speaker's name typed to confirm —
the name it was given when added under ESPHome (matched by MAC), or the last
six characters of its MAC when it has none there. Case and spacing don't
matter. App-only update images belong to the speaker's own update.

## On this computer

With the speaker plugged into the PC running the browser (Chrome or Edge,
over HTTPS), Web Serial reads the log and does Improv, and esptool-js does
info, backup and flash — under the hub's rules, which the server keeps:

- The speaker is keyed by its chip MAC as `usb:<MAC>`, the key the hub path
  gets from the USB serial, so its cooldown and backups are the same on
  either side.
- Web Serial doesn't expose the USB serial, so the MAC is known only once
  esptool-js has connected — which already stops the firmware. With the MAC
  known from an earlier step on this connection, `browser/admit` is asked
  before the port is touched. Without it, the restart is recorded right
  after connecting; inside the cooldown the browser then does nothing but
  reset out, and says how long to wait.
- Flashing needs the MAC known first (device info or a backup on this
  connection). `browser/flash` checks the acknowledgement, the cooldown, the
  source, a backup of `usb:<MAC>` and the typed name, and records the
  restart, all before any reset; the image's SHA-256 is checked before that,
  and a different chip on the port gets nothing written.
- A backup is read with the stub's MD5 check and uploaded with its SHA-256
  to `browser/backups`, stored under `data/esp_serial/backups/` like the
  hub's (`"source": "browser"`).
- Every session leaves by a hard reset (DTR low, an RTS pulse: it boots
  from flash), listens 6 s on the still-open port and posts what it heard to
  `browser/boot`, which reads it as the hub path does.

The routes are `/api/esp-serial/browser/*` and
`/api/esp-serial/images/{id}/download`, admin like the rest.

### esptool-js

Vendored from the npm registry: esptool-js **0.8.0** (tarball sha1
`de300ad07bb421fa411b04da985baf3de1a1b713`, as the registry lists it), its
self-contained `bundle.js` (sha256
`63ad69922748e250fda9b1949609a96179c5bf6ede150988cfd5e6c3230bb852`) and its
Apache-2.0 `LICENSE`. It imports and fetches nothing, and loads only when a
restarting operation runs from this computer. `tests/esp_serial/test_browser.py`
checks the digest, so an update means a new pin here.

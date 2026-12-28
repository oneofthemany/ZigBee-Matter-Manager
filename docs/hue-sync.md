# Hue Sync

The Philips Hue Play HDMI Sync Box on your own network: power, light sync, mode,
intensity, brightness and HDMI input, with no cloud and no account.

It replaces a Home Assistant integration, not the Hue bridge. **The box sends its
light effects through the bridge it was set up with, so the bridge has to stay.**

| Path | Role |
|---|---|
| `zmm_huesync/` (Rust) | the controller: connection, trust, pairing, polling, commands |
| `modules/huesync.py` | the box as a ZMM device; switching Hue Sync on and off |
| `modules/lan_devices.py`, `routes/lan_device_routes.py` | shared with [Shelly and ESPHome](wifi-devices.md) |
| `static/js/lan-devices-settings.js`, `static/js/modal/lan-device-modal.js` | setup, the box's window |
| `modules/hue_stream.py`, `static/js/hue-stream-test.js` | the [strip speed test](#strip-speed-test) |
| `data/huesync_devices.json` | on or off, and the boxes |
| `config/secrets.yaml` → `huesync` | each box's access key (0600) |

## Setting it up

1. **Settings → APIs → Add API → Hue Sync**, and switch **Enable** on.
2. **Find devices**, with the box switched on, or type its address.
3. Press **Pair**. If the lights are syncing, stop that first. Then hold the button
   on the box for about 3 seconds, until its light blinks green, and let go.

The page asks the box once a second for up to a minute. Pairing a box that is
already listed renews its key and keeps its name, room and rules.

**Off** hides the box from the device list, Frames and rules and stops contacting
it. It stays paired, so switching on again needs no button. Removing the API tab
switches it off too. **Remove** on the box itself also makes the box forget ZMM.

## Using it

The box is `huesync::<id>`, a switch with choices, in the device list, Frames,
rooms and rules.

| Command | Value | Reported as |
|---|---|---|
| `on`, `off`, `toggle` | — | `state`, `on` |
| `light_sync` | `ON`, `OFF` | `light_sync` |
| `mode` | `video`, `music`, `game` | `mode` |
| `intensity` | `subtle`, `moderate`, `high`, `intense` | `intensity` |
| `brightness` | 0-100 | `level` (%), `brightness` (0-254) |
| `input` | `input1` to `input4` | `input` |

Inputs are shown by the names set on the box and stored by number, so renaming one
leaves rules working.

The box has no way to announce a change, so it is asked every 3 seconds: a change
made in the Hue app or on the box shows within about 5 seconds.

Only one app can stream to an entertainment area. When another one is, the box
refuses, and ZMM says which app and which area.

## Trust

The box's certificate is signed by Philips Hue's own authority and names the box's
id, not its address. The controller carries that authority's certificate and accepts
a box only if the chain holds and the id is the expected one; the access key is
never sent to anything else. The key is kept in `config/secrets.yaml`, and never
logged or sent to a browser.

## When the box doesn't answer

The controller runs on its own thread, so a silent box never holds up the rest of
ZMM. It gives a connection 4 seconds and an answer 8, retries a command once on a
dropped connection, and marks the box unavailable. A command to a silent box can
take 25 seconds to fail.

## The Rust part

`zmm_huesync` is built into the image with the other Rust parts. `build.sh` includes
it whenever the telemetry appender is; `--with-huesync` and `--no-huesync` choose
otherwise, and upgrades keep the choice ([markers](upgrades.md#rust-component-build-markers)).
Without it ZMM runs normally, and the settings page says Hue Sync isn't in this build.

```sh
cd zmm_huesync && cargo test
python3 tests/wifi_devices/run_all.py    # the box tests need the wheel installed
```

The tests run against a stand-in box with its own certificates, never a real one.

## Strip speed test

Finds out how fast this hub's Zigbee radio can stream colours to a Hue Play gradient
strip (LCX001 to LCX003), which decides whether ZMM could ever take the bridge's place.
It appears on the Hue Sync page once such a strip has joined ZMM, and does nothing
until an admin starts it.

**While the strip is on ZMM it does not follow the TV:** the box still sends its
colours to the bridge.

### Moving the strip to ZMM

1. Note the strip's 6-character serial number: it is printed on its controller, and shown in the
   Hue app under the light's settings. It is what brings the strip back.
2. In ZMM, open the network to new devices (Permit join).
3. In the Hue app, delete the strip. That resets it, and it looks for a new network.
   If it doesn't appear in ZMM within a minute or two, switch it off at the wall for ten seconds.
4. Open **Settings → APIs → Hue Sync**: the test is at the bottom.

### Moving it back

1. In ZMM, remove the strip.
2. In the Hue app, add a light and enter the serial number.
3. Deleting the strip took it out of the TV area, so set the entertainment area up again,
   and choose it for the sync box in the app.

Source for deleting and re-adding by serial number:
[Zigbee2MQTT's notes on Philips lights](https://www.zigbee2mqtt.io/devices/929002994901.html#pairing).

### What it does

It times ordinary messages for 30 seconds, then streams a moving rainbow at 5, 10, 15 and 25
colours a second for a minute each. A small read from another mains-powered device every
2 seconds shows what the streaming does to everything else. All zones go in one message, straight
to the radio library at low priority, unacknowledged, one at a time; colours due while one is
still going out are dropped, never queued.

It stops by itself after 5 failures in a row, or when over half of 5 seconds' colours were
dropped, and skips the faster speeds. However it ends, the strip gets back its colour,
brightness and on/off. The results stay on the page until ZMM restarts.

**Others** is how long another device took to answer: compare it with the Quiet row.
**Colours** is how long the radio took to send one colour message and confirm it. That is not proof that the
strip showed it: watch it for smoothness.

## Not included

Choosing the entertainment area or the box's bridge, firmware updates, and its
Wi-Fi, Bluetooth and remote-control settings: use the Hue app.

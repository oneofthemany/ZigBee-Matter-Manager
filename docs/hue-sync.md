# Hue Sync

The Philips Hue Play HDMI Sync Box on your own network: power, light sync, mode,
intensity, brightness and HDMI input, with no cloud and no account.

The box sends its light effects through the Hue bridge it was set up with. **The bridge
has to stay, unless the lights are one Play gradient strip: then
[ZMM can take its place](#without-the-hue-bridge).**

| Path | Role |
|---|---|
| `zmm_huesync/` (Rust) | the controller: connection, trust, pairing, polling, commands |
| `modules/huesync.py` | the box as a ZMM device; switching Hue Sync on and off |
| `modules/lan_devices.py`, `routes/lan_device_routes.py` | shared with [Shelly and ESPHome](wifi-devices.md) |
| `static/js/lan-devices-settings.js`, `static/js/modal/lan-device-modal.js` | setup, the box's window |
| `modules/hue_bridge.py`, `zmm_huesync/src/bridge.rs`, `static/js/hue-bridge.js` | ZMM [in the bridge's place](#without-the-hue-bridge) |
| `config/secrets.yaml` → `hue_bridge` | that bridge's keys and certificate, and the key for going back |
| `data/hue_bridge.json` | which box and strip it serves |
| `modules/hue_presets.py`, `static/js/hue-presets.js` | the strip's [colour presets](#colour-presets) |
| `data/hue_presets.json` | the preset that is playing, and how the strip was before it |
| `modules/hue_music.py`, `static/js/hue-music.js` | the strip [following music](#following-music) |
| `modules/beat_tracker.py` | [finding the beat](#finding-the-beat) |
| `modules/light_shows.py` | patterns, your own colour sets and saved [shows](#light-shows) |
| `modules/light_desk.py`, `static/js/hue-dj.js` | plays a show on the beat; [DJ mode](#dj-mode); the flash limit |
| `data/light_shows.json` | your colour sets and shows, for the whole house |
| `data/hue_music.json` | the zone, look, timing and show of each strip |
| `modules/hue_stream.py`, `static/js/hue-stream-test.js` | the [strip speed test](#strip-speed-test) |
| `data/huesync_devices.json` | on or off, and the boxes |
| `config/secrets.yaml` → `huesync` | each box's access key (0600) |

## Setting it up

1. **Settings → API → Add API → Hue Sync**, and switch **Enable** on.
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

## Without the Hue bridge

The box can use ZMM instead of a Hue bridge, for **one Hue Play gradient strip joined to
ZMM** ([how to move it](#moving-the-strip-to-zmm)). The Hue app, Hue scenes and other
lights are not covered.

### Moving the box to ZMM

1. The box must reach the hub on **TCP 443** and **UDP 2100**; it can't use other ports. If the
   hub has a firewall, let the box in, with the box's address in place of `192.168.1.60`:
   - firewalld:
     ```
     sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=192.168.1.60 port port=443 protocol=tcp accept'
     sudo firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=192.168.1.60 port port=2100 protocol=udp accept'
     sudo firewall-cmd --reload
     ```
   - ufw: `sudo ufw allow from 192.168.1.60 to any port 443 proto tcp` and
     `sudo ufw allow from 192.168.1.60 to any port 2100 proto udp`

   Give the box a fixed address in the router, or the rule stops matching.
2. With the Hue bridge plugged in, open **Settings → API → Hue Sync** and press **Save the way
   back**, then the round button on the bridge. ZMM asks the bridge for a key of its own and
   signs in with it. The box won't be moved without it.
3. Leave the Hue bridge plugged in and press **Move the box to ZMM**. A box that doesn't accept
   ZMM within a minute is put back on the Hue bridge, and the page says why. ZMM's certificate is
   laid out like a real bridge's, with ZMM's own id in capitals, but ZMM signs it itself.
4. Switch **Light sync** on.

**Move the box back to the Hue bridge** moves only the box, as does ZMM when it puts the box back
after a failed move. The strip can follow the TV only when both are on the same side, so for TV
lighting through the Hue bridge the strip has to [move back](#moving-it-back) too. Keep the bridge
until you are happy with ZMM.

### How it works

While the box is on ZMM, ZMM announces a Hue bridge on the network, with an id made from the
hub's network card. It answers only the box's address, and only what the box asks for: who it
is, its one TV area of seven zones, and starting or stopping it. The colours arrive over DTLS
with a shared key; a stream without that key is refused. The box is reported to use the older
CBC-SHA encryption, so it is allowed here.

ZMM keeps only the newest colours and sends them to the strip at most 15 times a second, each
fading until the next is due. Colours that arrive in between are skipped, never queued. A strip
that stops answering is set up again when it is back; its zones are also resent every minute,
because a strip that lost power forgets them without saying so. When sync stops, the strip gets
its colour, brightness and on/off back.

After a restart ZMM opens the bridge again by itself. A hub whose ports 443 or 2100 are used by
something else can't do this; the page says which.

### If something is wrong

The page shows how many colours arrived, were sent and were skipped, how long other devices take
to answer while syncing and not, and **What the box asked ZMM**: the requests it made, without
keys. Nothing there means the box never reached the hub: check the firewall.

## Colour presets

A Hue Play gradient strip joined to ZMM (LCX001 to LCX003) has **Colour presets** on its
**Control** tab, under **Light**: Rainbow, Halloween, New Year, Sparkle, Christmas, Fire, Ocean, Sunset and Party.
[Colour sets of your own](#your-own-colours) are there too. Anyone who may control the strip can use
them; no sync box is needed.

- **Motion** on: the colours travel round the strip, once in 60, 20 or 7 seconds (slow, medium,
  fast), and some presets shimmer. Off: the same colours, still.
- **Brightness** is the strip's ordinary slider.
- **Stop** puts the strip back as it was before the preset.

A preset plays until it is stopped, the strip is switched off, or an ordinary command sets its
colour or white, from ZMM, a group, an automation or MQTT. It comes back when ZMM restarts, unless
the strip was switched off meanwhile. **TV sync goes first:** the preset waits and comes back when
sync ends. It gives way to [music](#following-music) in the same way. It can't start during either,
or during the speed test.

A moving preset sends five messages a second for as long as it plays, each fading until the next is
due. The card shows how long other Zigbee devices took to answer before and while it plays. A
still one is a single message that the strip keeps by itself, repeated each minute because a strip
that lost power forgets it. No preset flashes faster than once in four seconds.

The gradient message follows
[bifrost's description](https://github.com/chrivers/bifrost/blob/master/doc/hue-zigbee-format.md).

## Following music

A strip can follow the music of an [OpenZone](open-zone.md) zone, whatever the zone plays. A zone
can be a single speaker; music cast straight to a speaker, outside a zone, isn't followed. Choose
the zone on the strip's **Control** tab, under **Music**. From then on the strip follows whenever
that zone plays, and goes back to how it was, off included, when the zone stops or pauses. If the
strip was off, the music switches it on.

- **Look** is Disco or Pulse.
  - **Disco**: rays in neighbouring colours that change place on the beat, nearly dark between them,
    or waves of light that flow. How is up to its [show](#light-shows).
  - **Pulse**: the whole strip brightens with the bass, and the colours travel round it faster when
    the music is fuller: once a minute at the calmest, once in 7 seconds at the most.
- **BPM** is what ZMM found for the track being heard. **Half** and **Double** correct it until the
  track ends: a beat finder can't always tell 70 from 140.
- **Colours** are those of any preset or of [your own](#your-own-colours). The strip's ordinary **brightness** slider sets the most it
  reaches.
- **Timing** makes the lights earlier or later in steps of 25 ms, up to 500. ZMM already allows for
  how long the radio takes, so change it only if the lights look out.
- **Nothing** stops following.

Switching the strip off, or giving it a colour or white from anywhere in ZMM, ends following until
the zone next starts; pressing the zone starts it again at once.

**TV sync goes first, then music, then a preset.** Each comes back when the one above it ends, if
it is still wanted.

No part of the strip flashes more than three times in a second, whatever is set or pressed; a slow
rise in brightness counts too. Between beats Pulse dims the strip
but never to dark. Loudness is judged against the last half minute, so a quiet passage is calm.
The strip gets at most 15 messages a second; when the radio is slow, late ones are dropped, not
queued. The card shows how long other Zigbee devices take to answer meanwhile.

OpenZone only copies a short piece of the sound it is playing, on its own thread, and only while a
strip follows; everything else happens outside it ([open-zone.md A.1](open-zone.md#a1-threading)).

### Light shows

With Disco, the Music tab also sets the show:

- **Flashes**: **Flow** never flashes: waves of light go round the strip every 8 beats, a little
  brighter on the beat and with the bass, and the colours follow every 16. Saved shows hold it under
  its older name, `glide`.
  Otherwise the rays change place every 4 beats, every 2 or every beat; above 180 BPM never more than
  every second beat. **Auto** goes by the music, from the start of a bar: it flows below 90 BPM or
  while the music is under half of its loudest in the last 90 seconds, flashes every 2 beats up to
  120, and every beat above that once the music is at three quarters. It flows until the tempo is
  sure, about 12 beats into a track.
- **Drops**: with Auto, and in Autopilot, when full music thins out the light closes in on the middle
  and dims over 8 beats, then bursts across the strip at the start of the bar the music comes back
  on. With no drop within 32 beats it opens out again. A break without drums for over 10 seconds
  loses the beat, and then there is no burst.
- **Beats before the pattern changes**: 1, 2, 4, 8, 16, 32 or never.
- **Patterns**: swap, burst (from the middle), chase and sweep; comet, a bright head with a tail that
  is at an end of the strip on each flash; collide, two comets that meet and burst in the middle;
  ripple, rings from a new place each time; fireworks, small ones and a big one at the start of each
  bar; and meter, which fills with the loudness and leaves a peak that falls slowly. A show saved
  before a pattern existed doesn't use it until you tick it. Untick those you don't want; the
  arrows set their order, and **Shuffle** mixes them.
- **Shows**: **Save this as a show** keeps flashes, beats, patterns and colours under a name, and one
  press brings them back. A show doesn't hold the zone or the timing.

Without a beat, Auto flows, and flashes set by hand become a pulse with the bass. Without the
`zmm_eq` wheel the strip always pulses.

### Your own colours

**New colours** or **Copy** under Colours opens an editor: a name and 2 to 7 colours. The set appears
beside the presets, with music and without. Renaming one changes it everywhere. A set that a strip or
show uses can't be deleted. Black isn't accepted: a light can't show it. Sets and shows are shared by
the whole house, 50 of each at most, and are in the backup.

### DJ mode

**DJ mode** on the Music tab opens a full-screen desk while the zone plays. It changes nothing that
is saved: **Leave** goes back to the strip's own show.

The top of the page stays in view. It shows the strip as ZMM last lit it, about four times a second;
**Next up**, with what is waiting and the beats left; and a line saying what your last press did, or
why it was refused. Every control lights up when pressed, and shows a small ring until the hub has
answered.

- **Autopilot**, which it opens in, runs the show from the music: patterns in turn, pace as in Auto,
  and new colours every 16 bars, from your own sets and Party, Rainbow, Sunset, Ocean and Fire. A pad
  you press takes over for at least four bars, or for as long as **Hold** is on.
- **Manual** changes nothing until you press a pad.
- **Pads** for every pattern, colour set and show. A pressed one is outlined, waits, and starts on
  the first beat of the next bar, or at once with **Start now**. Press it again, or **Cancel**, to
  take it back. With no beat known it starts at once. A cued change flashes for its first bar, even
  while the strip flows, so you can see it start. **Next pattern** cues the one after.
- **1 2 3 4** count the bar. ZMM works out where it starts from the kick, the snare and the bass.
  When it is wrong, press **This is 1** on the first beat; it holds for that track.
- **Tap tempo**: four taps or more. Each one fills a dot, shows the tempo so far and blinks the strip
  (at most three times a second). Near the tempo ZMM found, or its half or double, they choose between
  those; otherwise the lights follow your taps until the track ends. The page says which. Uneven taps
  are refused.
- **Build-up**: from the next bar, four bars that flash faster and climb from 35% to full
  brightness.
- **Blackout**, **Flashes** and **Brightness** act at once. The Flashes fader goes from Flow to a
  flash every beat; the button beside it hands flashes back to the pace.

If the page is closed or loses the hub for 15 seconds, a blackout or build-up ends.

### Finding the beat

ZMM's own equaliser (`zmm_eq`) isolates it, on private copies of the sound: the zone's EQ, which
shapes what the speakers play, is never touched. Each copy goes through the equaliser twice with
every band but the ones it listens to cut by 24 dB:

1. the kick, at 62 and 125 Hz;
2. 250, 500 and 1000 Hz in turn, where a muddy kick may stand out more;
3. the snare, at 2000 and 4000 Hz, when the kick is buried or off the beat.

The band whose hits are steadiest leads, the kick when in doubt, and the others confirm it. The
spacing of the hits over the last 8 seconds gives the tempo, from 60 to 200 BPM. A grid of beats is
laid on them and nudged twice a second, so it doesn't drift; it runs on for 10 seconds through a
break without drums. Each track is measured afresh. When nothing is struck on every other beat, the
music is felt at half that tempo and is counted so, down to 30; **Half** and **Double** overrule it.

The start of the bar is where kicks fall, snares don't, and the bass changes. In rock drumming the
first and third beats can be alike, and then it can be half a bar out. It settles in the first 16
beats and then moves only when another beat has clearly been the better start for four bars, so a cue
has a steady bar to land on.

ZMM listens to sound already sent to the speakers but not yet heard, so a beat is usually known
before it is due and the colours leave early enough to land on it. The strip has seven zones and
takes at most 15 messages a second: rays are broad, and a beat can be up to about a fifteenth of a
second out.

`tests/wifi_devices/test_beat_tracker.py` and `test_light_shows.py` generate their own drum tracks of
known tempo. Those parts need the `zmm_eq` wheel, and are skipped without it.

## Strip speed test

Finds out how fast this hub's Zigbee radio can stream colours to a Hue Play gradient
strip (LCX001 to LCX003), which shows whether ZMM can [take the bridge's place](#without-the-hue-bridge).
It appears on the Hue Sync page once such a strip has joined ZMM, and does nothing
until an admin starts it.

**The strip follows the TV again once the box is moved to ZMM too**; until then the box
still sends its colours to the bridge.

### Moving the strip to ZMM

1. Note the strip's 6-character serial number: it is printed on its controller, and shown in the
   Hue app under the light's settings. It is what brings the strip back.
2. In ZMM, open the network to new devices (Permit join).
3. In the Hue app, delete the strip. That resets it, and it looks for a new network.
   If it doesn't appear in ZMM within a minute or two, switch it off at the wall for ten seconds.
4. Open **Settings → API → Hue Sync**: the test is at the bottom.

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

Choosing among entertainment areas, firmware updates, and its
Wi-Fi, Bluetooth and remote-control settings: use the Hue app.

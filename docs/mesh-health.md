# Mesh health

How ZMM keeps battery devices on the mesh when the router they talk through
goes away, and what it records so a device that went silent can be explained.

A battery (sleepy) end device talks through one parent router. When that
parent stops answering (switched off at the wall, a socket bar turned off),
the device should rejoin through another router: an encrypted rejoin with the
network key it holds, which the coordinator accepts. It can still end up
stranded:

- no router in range has a free child slot;
- its firmware gives up: Aqara devices tend to wait for their old parent, and
  some Hue firmware does a full leave after failed rejoins, deleting the key;
- the coordinator refuses it (below).

## 1. Every join verdict on record

The EZSP radio reports each join, rejoin and leave it handles to bellows'
`_handle_tc_join_handler`, which drops a refused one silently.
`modules/join_audit.py` wraps that callback when the network starts, so each
event is logged and put in the logbook (category `connection`) before bellows
sees it:

    [ieee] (name) <join | secured rejoin | unsecured rejoin | leave> via <parent> as <nwk>: accepted | REFUSED by the coordinator (<decision>)

A refusal is a warning. *Secured rejoin via a new parent* is the mesh healing
itself; *unsecured rejoin … REFUSED* is a device that lost its key being
turned away; neither line at all means the device never tried. Only EZSP
radios report these; other radio libraries are left alone.

`logs/zigbee.log` rotates at 10 MB with 5 backups, about two days on a busy
hub. ZMM Manager lists and streams the rotations (`zigbee.log.1` …).

## 2. The coordinator's rules for sleeping children

- **Child timeout.** The coordinator drops a sleeping child it has not heard
  from within `CONFIG_END_DEVICE_POLL_TIMEOUT`. bellows defaults it to 8
  (2^8 = 256 minutes); ZMM sets 14 (2^14 minutes, about 11 days), the radio's
  longest (`core/config_builder.EZSP_DEFAULTS`). A `CONFIG_*` key under the
  zigbee config's `ezsp: config:` overrides it. A router parent applies its
  own timeout.
- **Rejoin policy.** bellows runs trust-center policy `0x01`: joins are allowed
  (only while joining is open) and unsecured rejoins are refused, except
  during a permit-join window (bellows adds `ALLOW_UNSECURED_REJOINS` for its
  length) and for 90 s after start for rejoins using the well-known key. An
  unsecured rejoin asks for the network key in the clear under the device's
  claimed address, and the key goes back encrypted only with the public
  default link key most devices use, so allowing it always would hand the key
  to anything in range that claims a known address. ZMM keeps the default.

Sections 3 to 6 are `modules/mesh_watch.py`, checked once a minute. Alerts
appear in the notification centre and every event in the logbook (category
`connection`).

**After a start.** Nothing is heard while the hub is down, so silence counts only
from when ZMM started listening: a battery device needs its whole limit (§3)
again, a router its 25 hours, before a new alert. Alerts already open carry over,
and clear if the device was heard since. No rescue runs in the first 30 minutes.
Known parents and rescue counts are held in memory and start afresh.

## 3. A battery device that dropped off

A battery device is **lost** once it has been silent for three times the
shortest interval it is known to keep (its reporting interval or its Poll
Control check-in), and never sooner than 2 hours. With no known interval the
limit is 6 hours. A device that has never been heard is unknown, not lost. The
alert names its last-known parent and clears on the device's next frame, or when
the device is removed from ZMM.

## 4. A router that went away

A router ZMM counts as unavailable raises one alert listing the devices last
known to talk through it. It clears when the router is heard again.

A device's parent comes from the routers' neighbour tables and from accepted
joins and rejoins (§1). The newest word wins: a router goes on listing a child
long after it moved, so an unchanged table row never overrides a later rejoin.

## 5. Switched and weak parents

Mark a router **On a switched supply** when a wall switch or socket bar can cut
its power: in the device's Overview (Mesh card), or in the mesh view's **Mesh
health** tab. The mark is `switched` in `data/device_settings.json`, keyed on
the router's IEEE address, so renaming it changes nothing.

A battery device is flagged, with advice, when its parent is marked switched or
the link between them has an LQI below 60 (the worse direction, where both are
known).

| Request | Does |
|---|---|
| `GET /api/network/mesh-health` | lost devices, weak parents, routers with their children, the last 50 rescues, the open window |
| `POST /api/network/mesh-health/switched` `{ieee, switched}` | sets or clears the mark; needs `system:write` |

The device list carries each Zigbee device's part of this as `mesh`.

## 6. The rescue window

A lost device may have dropped its key or found no router with room. ZMM opens
joining for 120 s on its last parent and the routers next to that parent, those
of them that answer, or on the coordinator when none does. One window runs at a
time, at most once per device in 30 minutes and 6 times in 24 hours.

- **No stranger stays.** Any device ZMM did not know when the window opened is
  sent away through the ban manager (`add_rule`), without going on the ban list.
  Each router counts its own 120 s from when its request arrives, so strangers
  are refused until 5 s after the last of them has closed. A device counts from
  when the radio lets it in (§1), however late it announces itself.
- **A stranger stays refused.** A leave request can fail, so a refused device is
  sent away again each time it returns, across restarts. To add it, open joining
  yourself and pair it again. The refused devices, and when an open rescue ends,
  are in `data/rescue_refused.json`.
- **Your own pairing wins.** No rescue starts while you have joining open, and
  opening or closing joining ends a rescue at once, so the device you are
  pairing is not sent away. Once your joining is over, strangers are refused
  again until the routers the rescue opened have closed.

The start, the result (back or still lost) and every device sent away are
logged. ZMM cannot choose which router a device joins through, and a device that
has stopped trying still needs re-pairing by hand.

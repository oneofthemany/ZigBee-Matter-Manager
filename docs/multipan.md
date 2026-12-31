# MultiPAN RCP — Concurrent Zigbee + Thread

## Overview

ZigBee Matter Manager automatically supports **MultiPAN RCP firmware** on Silicon Labs coordinators (Sonoff MG24, SkyConnect, etc.). When the Dongle Jedi detects RCP firmware, it transparently starts the CPC daemon stack and redirects bellows to communicate via a socket instead of direct serial — no manual configuration required.

### How It Works

```
ZigBee Matter Manager (one container)
├── FastAPI / WebSocket UI              (port 8000)
├── MultiPanManager                     (managed subprocess orchestrator)
│   ├── cpcd                            (CPC daemon — serial multiplexer)
│   │   └── /dev/ttyACM0               (RCP firmware dongle)
│   ├── PTY bridge                      (PTY → TCP, inside the app)
│   │   └── TCP :9999                   (EZSP/ASH over TCP)
│   ├── zigbeed                         (host-side Zigbee EmberZNet stack)
│   └── otbr-agent                      (OpenThread Border Router)
│       └── Thread mesh + border routing
├── ZigbeeService                       (zigpy/bellows → socket://localhost:9999)
│   └── Zigbee mesh devices             (unchanged from NCP mode)
├── MatterServerManager                 (managed subprocess, optional)
│   └── WiFi + Thread Matter devices
└── MatterBridge                        (ws://localhost:5580/ws)
    └── Unified device list
```

### Architecture Comparison

| Component        | NCP Mode (standard)          | MultiPAN RCP Mode                       |
|:-----------------|:-----------------------------|:----------------------------------------|
| Radio firmware   | EmberZNet NCP (EZSP)         | MultiPAN RCP (802.15.4)                 |
| Serial owner     | bellows (direct)             | cpcd (multiplexer)                      |
| Zigbee stack     | On-chip (EFR32)              | zigbeed (host daemon)                   |
| bellows connects | `/dev/ttyACM0`               | `socket://localhost:9999`               |
| Thread support   | None                         | otbr-agent via cpcd                     |
| Detection        | Jedi → "EZSP (Ember)"       | Jedi → "CPC Multi-PAN (RCP)"           |
| Config needed    | None                         | None (auto-detected)                    |

### Zero Overhead When Not Detected

If the dongle has standard NCP firmware, the MultiPAN stack never runs. The `MultiPanManager` is only instantiated when Dongle Jedi detects CPC Multi-PAN firmware: otherwise there are no daemons and no socket redirection.

---

## Automatic Detection

The Dongle Jedi already includes a `CPCMultiPANProbe` class that detects RCP firmware by sending CPC protocol frames. When detected, the startup flow changes:

```
Standard NCP:                          MultiPAN RCP:
                                       
Jedi → EZSP (Ember)                   Jedi → CPC Multi-PAN (RCP)
  ↓                                      ↓
probe_result.radio_type = "EZSP"       probe_result.adapter_family = "...CPC..."
  ↓                                      ↓
bellows → /dev/ttyACM0                 MultiPanManager.start()
  ↓                                      ├── cpcd → /dev/ttyACM0
Done                                     ├── PTY bridge → TCP :9999
                                         ├── zigbeed → cpcd
                                         └── otbr-agent → cpcd (Thread)
                                           ↓
                                         self.port = socket://localhost:9999
                                           ↓
                                         bellows → socket://localhost:9999
                                           ↓
                                         Done (everything else unchanged)
```

---

## Prerequisites

### Software

Nothing to install: the ZMM image includes `cpcd`, `zigbeed`, `otbr-agent` and `ot-ctl`. Don't run them on the host as well, or they will compete for the radio.

### RCP Firmware

The coordinator must be flashed with MultiPAN RCP firmware:

```bash
# Using universal-silabs-flasher
pip install universal-silabs-flasher --break-system-packages
universal-silabs-flasher --device /dev/ttyACM0 flash \
    --firmware rcp-uart-802154-your-board.gbl
```

RCP firmware images are available from:
- [NabuCasa firmware repository](https://github.com/NabuCasa/silabs-firmware)
- Silicon Labs Simplicity Studio

---

## Configuration (Optional)

MultiPAN activates automatically — no configuration is needed for default setups. Add a `multipan` section to `config.yaml` only to override defaults:

```yaml
# MultiPAN RCP overrides (auto-detected — only add to customise)
multipan:
  cpcd:
    # serial_port auto-detected from zigbee.port
    # baudrate and flow_control: what Dongle Jedi detected wins over these
    baudrate: 115200
    flow_control: none
  zigbeed:
    ezsp_port: 9999       # TCP port for bellows connection
  otbr:
    enabled: true          # Set false to disable Thread
    thread_interface: wpan0
    backbone_interface: eth0   # default: the interface of the host's default route
```

---

## Migration from NCP

1. Download a backup: **Settings → Configuration → Backup** ([backups.md](backups.md))
2. Stop the service: `sudo systemctl stop zigbee-matter-manager`
3. Flash RCP MultiPAN firmware onto the coordinator
4. Start the service — detection is automatic

Flashing replaces the firmware that held the Zigbee network, so ZMM forms the network again from the key and IDs in `config.yaml`. Devices that don't come back by themselves need pairing again.

---

## Troubleshooting

### cpcd won't start: "Failed to open serial port"

Another process is holding the serial port. Check:
```bash
sudo lsof /dev/ttyACM0
# Kill any process holding it, or check if a previous cpcd is still running
sudo systemctl stop cpcd  # If installed as a system service
```

### zigbeed won't start: "CPC endpoint not available"

cpcd hasn't fully initialised. The MultiPanManager waits for cpcd to log "Daemon startup was successful" before it starts zigbeed: check the cpcd lines in the log for that message, or for what stopped it.

### bellows can't connect to socket

Verify the bridge is running (`bridge` in `GET /api/multipan/status`) and the TCP port is accepting connections:
```bash
nc -zv 127.0.0.1 9999
```

### Thread not working but Zigbee is fine

otbr-agent failure is non-blocking — Zigbee continues working. Check:
```bash
# Check otbr-agent logs
grep "otbr-agent" /opt/.zigbee-matter-manager/logs/zigbee.log

# Verify Thread interface
sudo podman exec zigbee-matter-manager ot-ctl state
```

### Log Inspection

All MultiPAN daemon logs are prefixed and routed through the application logger:
```bash
# All MultiPAN logs
grep -E "\[(cpcd|zigbeed|otbr-agent)\]" /opt/.zigbee-matter-manager/logs/zigbee.log

# Just cpcd
grep "\[cpcd\]" /opt/.zigbee-matter-manager/logs/zigbee.log
```

---

## API

| Endpoint                | Method | Description                    |
|:------------------------|:-------|:-------------------------------|
| `/api/multipan/status`  | GET    | MultiPAN stack status + daemon PIDs |

Response example:
```json
{
  "enabled": true,
  "running": true,
  "ezsp_socket": "socket://127.0.0.1:9999",
  "prerequisites": {
    "cpcd": true,
    "zigbeed": true,
    "socat": true,
    "otbr_agent": true,
    "core_available": true,
    "all_available": true
  },
  "daemons": {
    "cpcd": {"name": "cpcd", "running": true, "pid": 1234, "restart_count": 0},
    "zigbeed": {"name": "zigbeed", "running": true, "pid": 1235, "restart_count": 0},
    "otbr-agent": {"name": "otbr-agent", "running": true, "pid": 1236, "restart_count": 0}
  }
}
```

`bridge`, beside these, reports the PTY bridge. `socat` is still among the prerequisites, though the bridge does its job now.

---

## Future — Phase 2 (Python-Native RCP with Rust Hot Path)

Phase 1 uses Silicon Labs' cpcd/zigbeed daemons as managed subprocesses. Phase 2 would replace them with a Python + Rust hybrid:

- **Rust native module** (via PyO3): Owns serial port, handles HDLC framing, Spinel encode/decode, and the TX drain loop on a dedicated OS thread. Sub-millisecond latency on the radio hot path.
- **Python scheduler**: Application-aware TDM scheduling — can boost Zigbee priority during TRV calibrations, protect OTA transfers, batch same-channel frames.
- **Frame classifier**: Routes received 802.15.4 frames to Zigbee or Thread stacks based on PAN ID and NWK header inspection.

This removes the dependency on proprietary cpcd/zigbeed binaries and enables scheduling decisions informed by application-layer knowledge.

## Implementation

`modules/multipan.py` orchestrates the Silicon Labs CPC stack daemons as managed
subprocesses, following the same pattern as `MatterServerManager`.

**Startup order is critical:**

1. `cpcd` — owns the serial port, speaks CPC to the RCP firmware
2. the PTY bridge — gives zigbeed a serial port and bellows a TCP socket
3. `zigbeed` — connects to cpcd, runs the EmberZNet stack host-side
4. `otbr-agent` — connects to cpcd, runs OpenThread plus border routing

bellows/zigpy then connects to the bridge's TCP socket
(`socket://localhost:{port}`).

### It does not touch the existing Zigbee startup path

When MultiPAN is active, the only visible change in `core/service.py` is that
`self.port` becomes `socket://localhost:9999` instead of `/dev/ttyACM0`.
Everything downstream — `_probe_radio_type()`, `_build_ezsp_config()`,
`ControllerApplication.new()` — works unchanged, because they already handle
socket paths.

The integration point is `ZigbeeService.start()` in `core/service.py`: Dongle
Jedi detects CPC_MULTIPAN firmware, `_probe_radio_type()` returns a probe result
carrying `adapter_family`, `start()` launches `MultiPanManager` *before*
building the bellows config, `self.port` is overridden to the zigbeed EZSP
socket, and the rest of startup proceeds unchanged.

### PTY ↔ TCP bridge

`modules/pty_bridge.py` is an in-process asyncio replacement for socat in the
MultiPAN stack, replacing:

```
socat PTY,link=/tmp/ttyZigbeeNCP,raw,echo=0,mode=660  TCP-LISTEN:9999,reuseaddr,fork
```

It creates a PTY pair, symlinks the slave to the configured path so `zigbeed` can
open it, listens on a TCP port so bellows can connect, and relays data
bidirectionally.

Advantages over socat: no external binary dependency, per-frame logging and byte
counters for diagnostics, a lifecycle tied cleanly to `MultiPanManager`, and room
for future frame inspection to give TDM scheduling hints.

The TCP relay adds roughly 50–100 µs per hop via asyncio — well within bellows'
500 ms+ ASH retransmit timers.

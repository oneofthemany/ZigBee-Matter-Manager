# Matter Integration

## Overview

ZigBee Matter Manager supports **Matter** devices alongside Zigbee, in one device list. Matter devices are controlled via [python-matter-server](https://github.com/home-assistant-libs/python-matter-server), which ZMM runs as a managed subprocess inside its own container. It is part of the image: there is nothing extra to install.

### How It Works

```
ZigBee Matter Manager (one container)
├── FastAPI / WebSocket UI          (port 8000)
├── ZigbeeService                   (zigpy → the Zigbee coordinator)
│   └── Zigbee mesh devices
├── MatterServerManager             (managed subprocess)
│   └── python-matter-server        (CHIP SDK, port 5580)
└── MatterBridge                    (ws://localhost:5580/ws)
    └── WiFi and Thread Matter devices
```

**MatterServerManager** spawns `python-matter-server` as a child process, monitors its health, streams its logs into the application logger, and restarts it on a crash (up to 5 times, waiting longer each time). **MatterBridge** connects to its WebSocket API, translates Matter nodes into the same device format as Zigbee devices, and feeds them through the same event pipeline (WebSocket updates, MQTT discovery, automation engine).

### What's Supported

| Feature               | Zigbee | Matter | Notes                                      |
|:----------------------|:-------|:-------|:-------------------------------------------|
| Device list           | ✅     | ✅     | Merged, protocol badge shown               |
| Pairing               | ✅     | ✅     | Separate flows, same UI dropdown           |
| On/Off/Brightness     | ✅     | ✅     | Routed by `matter_` IEEE prefix            |
| Color control         | ✅     | ✅     | Color temp (mireds/Kelvin)                 |
| Sensors               | ✅     | ✅     | Temperature, humidity, occupancy, contact  |
| Removal               | ✅     | ✅     | Routed by prefix                           |
| Rename                | ✅     | ✅     | Routed by prefix                           |
| Automations           | ✅     | ✅     | Cross-protocol triggers work               |
| MQTT / HA Discovery   | ✅     | ✅     | Same patterns                              |
| WebSocket updates     | ✅     | ✅     | Same event pipeline                        |
| Mesh topology         | ✅     | —      | Thread has its own view: **Settings → Network → Thread** |
| Groups                | ✅     | ❌     | Zigbee native only                         |
| Bindings / Clusters   | ✅     | ❌     | Hidden for Matter devices                  |
| Touchlink             | ✅     | ❌     | Zigbee-only                                |

### When Disabled

If `matter.enabled` is not `true` in `config.yaml`, the Matter server and the bridge are not started. Zigbee is unaffected.

---

## Turning it on

The `config.yaml` that ships with ZMM has Matter on. If yours is off, set it in `config.yaml` (the **Editor** tab, or `/opt/.zigbee-matter-manager/config/config.yaml` on the host):

```yaml
matter:
  enabled: true
  port: 5580
  storage_path: ./data/matter
```

Then restart ZMM:

```bash
sudo systemctl restart zigbee-matter-manager
```

The log shows:

```
✅ Matter server started (PID xxxxx) on port 5580
[matter-server] CHIP Controller Stack initialized.
[matter-server] Matter Server successfully initialized.
```

---

## Configuration

```yaml
matter:
  enabled: true                    # Start the Matter server and bridge
  port: 5580                       # WebSocket port (default: 5580)
  storage_path: ./data/matter      # Fabric/node persistence
  bluetooth_adapter: 0             # BLE adapter index for commissioning (optional)
```

The `ZMM_MATTER_PORT` environment variable, which `build.sh` sets for host networking, overrides `port`.

ZMM always runs its own Matter server; it doesn't connect to one running elsewhere.

---

## Commissioning Devices

### Via the Web UI

1. Click the **Pairing** dropdown in the navbar
2. Select **Commission Matter Device**
3. Enter the device's setup code (format: `MT:Y.ABCDEFG123456789` or numeric)
4. The device will appear in the device list with a Matter protocol badge

### Via the API

The API needs a token ([auth.md](auth.md)). `-k` accepts the hub's self-signed certificate.

```bash
# Commission with setup code
curl -k -X POST https://localhost:8000/api/matter/commission \
  -H "Authorization: Bearer $ZMM_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"code": "MT:Y.ABCDEFG123456789"}'

# Remove a Matter node
curl -k -X POST https://localhost:8000/api/matter/remove \
  -H "Authorization: Bearer $ZMM_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"node_id": 1}'

# Check server + bridge status
curl -k -H "Authorization: Bearer $ZMM_TOKEN" https://localhost:8000/api/matter/status
```

### Commissioning Requirements

- **WiFi devices:** Must be on the same network as the server. IPv6 must be enabled.
- **BLE commissioning:** Requires a Bluetooth adapter on the host. Set `bluetooth_adapter: 0` in config.
- **Thread devices:** Require a Thread network. ZMM can run one from a MultiPAN coordinator: see [Thread](#thread).

---

## Device Routing

Matter and Zigbee devices coexist in the same device list. Routing is determined by the IEEE address prefix:

- `matter_42` → MatterBridge handles commands
- `00:11:22:...` → ZigbeeService handles commands

This applies to all operations: commands, removal, rename, and automation actions. The routing is transparent — the UI and automation engine don't need to know which protocol a device uses.

### Supported Matter Clusters

| Cluster              | ID     | Capabilities                        |
|:---------------------|:-------|:------------------------------------|
| OnOff                | 6      | On, Off, Toggle                     |
| LevelControl         | 8      | Brightness (0–254)                  |
| ColorControl         | 768    | Color temperature (mireds)          |
| TemperatureMeasurement | 1026 | Temperature sensor                  |
| RelativeHumidity     | 1029   | Humidity sensor                     |
| OccupancySensing     | 1030   | Occupancy / motion                  |
| IlluminanceMeasurement | 1024 | Light level sensor                  |
| BooleanState         | 69     | Contact / door sensor               |

---

## Architecture

### Module: `modules/matter_server.py` — MatterServerManager

Manages python-matter-server as a child process:

- Spawns via `asyncio.create_subprocess_exec`
- Streams stdout/stderr to the application logger (prefixed `[matter-server]`)
- Restarts on a crash after 5, 10, 15, 20 and 25 s, then gives up (max 5 attempts)
- Graceful shutdown: SIGTERM → 10s timeout → SIGKILL
- Runs in its own process group (`os.setpgrp`), so it can be stopped as a whole

### Module: `modules/matter_bridge.py` — MatterBridge

WebSocket client to python-matter-server:

- Reconnects with exponential backoff (capped at 60s)
- Translates Matter node attributes to unified device state dicts
- Publishes MQTT discovery and state updates using the same patterns as Zigbee
- Fires WebSocket events through the shared `broadcast_event()` pipeline
- Device wrapper class `MatterDevice` implements `to_device_list_entry()` matching `ZigManDevice`

### Event Flow

```
Matter device state change
  → python-matter-server detects via subscription
  → WebSocket message to MatterBridge
  → MatterBridge updates internal state
  → broadcast_event() → WebSocket to UI
  → MQTT publish → Home Assistant
  → Automation engine evaluation
```

---

## Networking Requirements

Matter relies on IPv6 multicast for device discovery and communication:

- **IPv6 enabled** on the host network interface
- **Same VLAN** for Matter devices, the server, and commissioning devices
- **No IGMP snooping** or multicast optimisation on the switch/router (or configure exceptions)
- **No mDNS forwarders** — these corrupt Matter packets

Verify IPv6 is working:

```bash
# Check IPv6 is enabled
ip -6 addr show
# Should show a link-local address (fe80::...)

# Check mDNS (needs avahi's tools on the host)
avahi-browse -rt _matter._tcp
```

---

## Troubleshooting

### Bridge can't connect: "Connect call failed ('127.0.0.1', 5580)"

The server hasn't finished initialising. Check:

1. Logs for `[matter-server]` lines — is the server starting at all?
2. It fetches certificates and vendor information as it starts, which can take a while
3. The bridge reconnects by itself, at least once a minute

### Server exits with code -6

SIGABRT from the CHIP SDK. Common causes:

- Another instance already running on port 5580
- Corrupted chip state files. Clear them and restart ZMM:

  ```bash
  sudo podman exec zigbee-matter-manager sh -c 'rm -f /data/chip_*.ini'
  ```

Don't delete `data/matter`: it holds the fabric, and without it every Matter device has to be commissioned again.

### Commissioning fails

- **WiFi devices:** Ensure device is in pairing mode and on the same network
- **BLE:** Ensure `bluetooth_adapter: 0` is set and the adapter is available (`GET /api/matter/ble-check`)
- **Setup code:** Must match exactly — QR code format `MT:...` or numeric PIN

### Log Inspection

Matter server logs are prefixed and routed through the application logger:

```bash
# All Matter-related logs
grep "matter" /opt/.zigbee-matter-manager/logs/zigbee.log

# Just the server subprocess output
grep "\[matter-server\]" /opt/.zigbee-matter-manager/logs/zigbee.log
```

---

## API Reference

| Endpoint                      | Method | Description                          |
|:------------------------------|:-------|:-------------------------------------|
| `/api/matter/status`          | GET    | Server + bridge status               |
| `/api/matter/ble-check`       | GET    | Is Bluetooth available for commissioning |
| `/api/matter/commission`      | POST   | Commission device `{"code": "..."}` |
| `/api/matter/remove`          | POST   | Remove node `{"node_id": N}`        |
| `/api/devices`                | GET    | Merged Zigbee + Matter device list   |
| `/api/device/command`         | POST   | `{"ieee": "matter_<node>", ...}`: routed by the `matter_` prefix; a lock also needs `security:write` ([auth.md](auth.md)) |
| `/api/device/remove`          | POST   | Same body shape and routing          |
| `/api/device/rename`          | POST   | Same body shape and routing          |

`/routes` on the hub lists the rest: node attributes, device definitions and the Thread border router.

---

## Thread

Matter-over-Thread devices need an **OpenThread Border Router** (OTBR) between the Thread mesh and your network. ZMM includes one. It runs when the coordinator has MultiPAN RCP firmware, which lets a single radio serve Zigbee and Thread:

```
coordinator → cpcd ─┬→ zigbeed    → Zigbee devices
                    └→ otbr-agent → Thread devices → Matter
```

Form and manage the Thread network in **Settings → Network → Thread**. Firmware, detection and troubleshooting are in [multipan.md](multipan.md).

## Device definitions

`modules/matter_definitions.py` provides a JSON-driven mapping framework for
Matter devices, similar in spirit to Zigbee quirks. Definition files map
`vendor_id` / `product_id` to endpoint roles and state mappings;
`DefinitionParser` uses them to build meaningful state from raw attributes.
Definitions can be created and edited via the API and are saved to
`config/matter_definitions/`. A match is auto-detected by `vendor_id` plus
`part_number` (model).

```json
{
  "vendor_id": 4476,
  "product_id": "E2490",
  "model": "BILRESA scroll wheel",
  "manufacturer": "IKEA of Sweden",
  "device_type": "Button",
  "endpoints": {
    "1": {"role": "button", "label": "Left Button", "group": "left"}
  },
  "state_mapping": {
    "left_button": {"ep": 1, "cluster": 59, "attr": 1, "transform": "position"}
  },
  "capabilities": ["button", "rotary", "battery"]
}
```

Input devices take priority when classifying: these *control* other devices, so
a remote whose descriptor says "light" is still a button.

## Rotary bindings

`modules/rotary_bindings.py` maps Matter rotary dial positions to proportional
commands on target devices. For example, a BILRESA left dial with 18 positions
driving a living-room light's brightness:

| Position | Brightness |
| --- | --- |
| 0 | 0 |
| 9 | 127 |
| 18 | 254 |

Bindings are stored in the device's Matter definition JSON under
`rotary_bindings`.

```python
manager = RotaryBindingManager()
manager.set_dispatchers(zigbee_send_command, matter_send_command)
manager.load_bindings(definition_store)

# from matter_bridge.py on rotary events:
await manager.on_rotary_event("matter_6", endpoint_id=3, position=12, max_positions=18)
```

## Device parsers

`handlers/matter_parsers.py` mirrors the Zigbee `handlers/` architecture:

- `BaseMatterParser` extracts common information from the BasicInformation
  cluster (40).
- Device-type-specific parsers handle Switch, Light, Sensor and so on.
- Quirk parsers (IKEA, Eve, Nanoleaf) override base behaviour.

The parser is selected from the device type in the Descriptor cluster (29), and
optionally by vendor/model for quirks.

```python
parser       = get_parser_for_node(node_attributes)
device_info  = parser.parse_basic_info(attributes)
state        = parser.build_state(attributes)
commands     = parser.get_commands(attributes)
capabilities = parser.get_capabilities(attributes)
```

# Onboarding Unsupported Devices

ZigBee Matter Manager can onboard devices that don't have dedicated cluster handlers. When a device joins the network with clusters that aren't in the handler registry, the system automatically attaches a **GenericClusterHandler** that captures all attribute reports and commands — nothing is silently dropped.

You can then map raw values to friendly names through the UI, and optionally promote those mappings to a model profile so all devices of the same type get the same treatment automatically.

For most devices the guided route is easier: see [Teaching ZMM a new device](learning-a-device.md). This page covers naming single values by hand.

---

## How It Works

### The Three Layers

1. **GenericClusterHandler** — automatically attached to any cluster without a dedicated handler. Captures all data as raw keys like `cluster_0500_attr_0000`. Known makers' clusters use a prefix for the maker instead of `cluster_…`.

2. **Profile store** (`modules/device_profiles.py`) — maps raw keys to friendly names, with optional scaling, units, and Home Assistant device classes. Mappings for one device are in `data/ieee_overrides.json`, model profiles in `data/device_profiles/`. See [Device profiles](device-profiles.md).

3. **Signals** — a page in the device window that shows every value the device sends and lets you name it, no code changes or restarts required.

### What Gets Skipped

Infrastructure clusters are excluded from generic fallback automatically:

- `0x0019` — OTA Upgrade
- `0x0021` — Green Power Proxy
- `0x000A` — Time

These are network housekeeping, not device data. Poll Control (`0x0020`) has a handler of its own.

---

## Step-by-Step: Onboarding a New Device

### 1. Pair the Device

Enable pairing from the web UI (or via a specific router) and put the device into pairing mode. Once joined, the device appears in the device list.

When the device reports a value on a cluster with no dedicated handler, the application log shows a line like:

```
[00:11:22:33:44:55:66:77] Generic: 0xFC01/0x0000 = 1
```

This confirms the generic fallback is working.

### 2. Exercise the Device

Trigger the device to produce data:

- Open/close a door sensor
- Trigger motion on a PIR
- Press buttons on a remote
- Change temperature on a TRV
- Toggle a switch

Each action should generate attribute reports or cluster commands that the GenericClusterHandler captures into the device state.

### 3. Open the Signals page

Click **Manage** on the device in the device list, then **Advanced → Device definition → Signals**. It lists what the device is sending, live, with each value's address.

### 4. Show ZMM the control

1. Click **Learn a control**, then **Start — capture baseline**.
2. Operate the device: press the button, open the door, change the setting.
3. The signals that changed are listed. Click **Name it** beside the one you want, or **Name action** for a button press.

### 5. Name it

For a value, a form appears with:

| Field             | Description                  | Example                              |
|-------------------|------------------------------|--------------------------------------|
| **Friendly name** | The state key this becomes   | `contact`, `temperature`, `humidity` |
| **Unit**          | Unit of measurement for HA   | `°C`, `%`, `lux`                     |
| **Divide by**     | Raw value is divided by this | `100` for ZCL centidegrees → °C      |
| **Device class**  | Home Assistant device class  | `temperature`, `humidity`, `door`    |
| **Invert**        | Swaps 0 and 1                | a contact that reports the wrong way round |

Click **Save mapping** (or **Save action** for a press). No restart is needed. Next time the device reports that value, it appears under the friendly name in the device state.

### 6. Verify

After mapping, trigger the device again. Check:

- The **Overview** tab shows the friendly-named values
- The **Mapped** button on the Signals page lists your mappings, where you can **Edit** or **Remove** each one

### 7. Promote to a model profile (optional)

Once you're happy with the mappings for a device, click **Mapped**, then **Promote to model profile**. This converts your per-device (IEEE) mappings into a profile for the model.

What this means: any other device with the same model and manufacturer that joins the network will automatically get the same friendly names, scaling, and units without any manual mapping.

Model profiles are stored in `data/device_profiles/`, one file each, and persist across restarts.

---

## Common Mapping Scenarios

ZMM has dedicated handlers for the standard clusters below, so these values normally arrive already named. The tables show the usual scaling, for a device whose values still turn up raw.

### Door/Window Contact Sensor

A typical contact sensor uses IAS Zone (cluster `0x0500`). If the IAS Zone handler doesn't cover it:

| Raw Key                  | Friendly Name | Scale  | Unit  | Device Class  |
|--------------------------|---------------|--------|-------|---------------|
| `cluster_0500_attr_0000` | `contact`     | 1      |       | `door`        |

Zone status value `1` typically means open, `0` means closed.

### Temperature/Humidity Sensor

Standard ZCL temperature (cluster `0x0402`) reports in centidegrees:

| Raw Key                    | Friendly Name   | Scale | Unit | Device Class  |
|----------------------------|-----------------|-------|------|---------------|
| `cluster_0402_attr_0000`   | `temperature`   | 100   | °C   | `temperature` |
| `cluster_0405_attr_0000`   | `humidity`      | 100   | %    | `humidity`    |

### Power Monitoring Plug

Electrical measurement (cluster `0x0B04`):

| Raw Key                  | Friendly Name  | Scale  | Unit  | Device Class  |
|--------------------------|----------------|--------|-------|---------------|
| `cluster_0b04_attr_0505` | `rms_voltage`  | 10     | V     | `voltage`     |
| `cluster_0b04_attr_0508` | `rms_current`  | 1000   | A     | `current`     |
| `cluster_0b04_attr_050b` | `active_power` | 10     | W     | `power`       |

### Unknown Manufacturer Cluster

For manufacturer-specific clusters (e.g. `0xFC01`), use the debugger to observe what values appear, then map accordingly. There's no standard — each manufacturer defines their own attributes.

---

## Managing Definitions via API

All mapping management is available through the REST API for scripting or bulk operations. The older `/api/device_overrides` routes still answer, but they keep a separate file (`data/device_overrides.json`) that the profile store only reads at start-up, to import what it lacks; use the routes below.

### View all profiles

```
GET /api/profiles
```

### View the profile and mappings for a specific device

```
GET /api/profiles/device/{ieee}
GET /api/signals/{ieee}/mappings
```

### Add a per-device mapping

```
POST /api/profiles/ieee_mapping
Content-Type: application/json

{
    "ieee": "00:11:22:33:44:55:66:77",
    "raw_key": "cluster_0402_attr_0000",
    "friendly_name": "temperature",
    "scale": 100,
    "unit": "°C",
    "device_class": "temperature"
}
```

### Remove a per-device mapping

```
DELETE /api/profiles/ieee_mapping
Content-Type: application/json

{
    "ieee": "00:11:22:33:44:55:66:77",
    "raw_key": "cluster_0402_attr_0000"
}
```

### Add or replace a model profile

```
POST /api/profiles
Content-Type: application/json

{
    "id": "lumi.sensor_magnet.aq2",
    "protocol": "zigbee",
    "match": {
        "model": "lumi.sensor_magnet.aq2",
        "manufacturer": "LUMI"
    },
    "endpoints": {
        "1": {
            "clusters": {
                "0x0500": {
                    "attributes": {
                        "0x0000": {
                            "name": "contact",
                            "device_class": "door"
                        }
                    }
                }
            }
        }
    }
}
```

The full format is in [Device profiles](device-profiles.md).

### Remove a model profile

```
DELETE /api/profiles/{profile_id}
```

---

## File Structure

```
data/
  ieee_overrides.json         # Per-device mappings and pinned profiles
  device_profiles/            # Your model profiles, one JSON file each

handlers/
  generic.py                  # GenericClusterHandler (fallback)

modules/
  device_profiles.py          # The profile store
  device_profiles_apply.py    # Applies profiles and mappings to device state

static/js/modal/
  signals.js                  # Signals page: live values, learn, mapped list
```

---

## Tips

- **Use the debugger** — if you're not sure what a device is reporting, check the Debug Packets modal or `logs/zigbee_debug.log`. The GenericClusterHandler logs every attribute and command it receives.

- **Scale matters** — ZCL attributes often use integer representations. Temperature is centidegrees (÷100), humidity is centipercent (÷100), voltage might be in decivolts (÷10). Check the ZCL specification for the correct divisor.

- **Promote early** — once you've confirmed the mappings work for one device, promote to a model profile immediately. If you buy a second one, it'll just work.

- **Restart not required** — all mapping changes via the UI or API are applied immediately. The profile store loads its files at startup, and saves after every change.

- **Dedicated handlers are still better** — the generic system is great for getting devices working quickly, but if a device needs complex logic (state machines, command generation, binding quirks), a dedicated handler in `handlers/` is the right long-term solution. Use the generic system to understand the device, then write a proper handler if needed.
# Announcing devices to Home Assistant

ZMM announces every device and group over MQTT Discovery once at startup, after
the Zigbee network is up. Restoring a device from the database announces
nothing: MQTT may not be connected yet, and restoring happens too fast to pace.

```
MQTT connects
  └─ Zigbee network starts, devices restored (no announcements)
       └─ announce_all_devices()
            ├─ wait 1 s
            ├─ announce each device in turn, 0.1 s apart
            ├─ announce the groups
            └─ wait 20 s, then accept MQTT commands
```

The task is started in `core/service.py`; `announce_all_devices()` is in
`core/mqtt_handler.py`.

- **One at a time.** Each announcement is awaited and followed by a 0.1 s pause,
  so the broker isn't flooded. One device failing is logged and the rest go on.
- **The 20 s wait** lets Home Assistant take in the states before ZMM acts on
  commands. Commands that arrive over MQTT in that time are ignored.

## In the log

```
📢 Announcing 48 devices to Home Assistant...
📢 Announcing Groups...
✅ Device & Group announcement complete: 48 devices successful
⏳ Startup grace period (20s) - ignoring commands...
✅ Now accepting MQTT commands
```

A device that could not be announced has its own line: `Failed to announce`.

"""
Device Lifecycle Mixin
Handles device joining, initialization, updates, and removal.
"""
import logging
import asyncio
import time
import json
from typing import Dict, Any, Optional
import zigpy.device

# Assuming these are imported from your project structure
from device import ZigManDevice
from modules.json_helpers import prepare_for_json, sanitise_device_state

logger = logging.getLogger("core.lifecycle")

class DeviceLifecycleMixin:

    def raw_device_initialized(self, device: zigpy.device.Device):
        logger.debug(f"Raw device initialized: {device.ieee}")

    def device_joined(self, device: zigpy.device.Device):
        """Called when a device joins the network."""
        ieee = str(device.ieee)

        if getattr(self, 'ban_manager', None) and self.ban_manager.is_banned(ieee):
            logger.warning(f"🚫 BLOCKED: Banned device {ieee} attempted to join")
            self._emit_sync("log", {
                "level": "WARNING", "message": f"Blocked banned device: {ieee}",
                "ieee": ieee, "category": "security"
            })
            asyncio.create_task(self._kick_banned_device(device))
            return

        # Radios without a join audit report a join only here.
        from modules import mesh_watch
        mesh_watch.joined(ieee)

        if ieee in self.devices:
            # zigpy re-fires device_joined when a device retransmits its join
            # request — normal network chatter. Kept at warning: error() would trip
            # AlertLogHandler and toast a scary message for a routine retry.
            logger.warning(f"[{ieee}] Duplicate join event - ignoring")
            return

        logger.info(f"Device joined: {ieee}")
        self.devices[ieee] = ZigManDevice(self, device)
        self.devices[ieee].last_seen = int(time.time() * 1000)

        # Initialize join_history if it doesn't exist
        if not hasattr(self, 'join_history'):
            self.join_history = []

        self.join_history.insert(0, {
            "join_timestamp": time.time() * 1000,
            "ieee_address": ieee,
            "manufacturer": str(device.manufacturer) if device.manufacturer else "Unknown",
            "model": str(device.model) if device.model else "Unknown",
        })

        # Cap the history list at 100 entries to prevent memory leaks
        self.join_history = self.join_history[:100]

        self._rebuild_name_maps()

        name = getattr(self, 'friendly_names', {}).get(ieee, "Unknown")
        self._emit_sync("log", {"level": "INFO", "message": f"[{ieee}] ({name}) Device Joined",
                                "ieee": ieee, "device_name": name, "category": "connection"})
        self._emit_sync("device_joined", {"ieee": ieee})

        # Track join time for interview status
        if hasattr(self, 'interview_status'):
            try:
                self.interview_status.on_device_joined(ieee)
            except Exception as _e:
                logger.exception(f"[{ieee}] interview_status.on_device_joined failed: {_e}")

        asyncio.create_task(self._delayed_handler_init(ieee))

    async def _delayed_handler_init(self, ieee: str):
        """
        Wait for zigpy to finish interviewing the device, then build handlers.
        """
        # Poll config: check every 3s for up to 180s (60 attempts)
        POLL_INTERVAL = 3.0
        MAX_WAIT_SECONDS = 180
        attempts = int(MAX_WAIT_SECONDS / POLL_INTERVAL)

        # Initial short wait so the node descriptor reply has a chance to land
        await asyncio.sleep(2)

        for attempt in range(attempts):
            if ieee not in self.devices:
                return

            dev = self.devices[ieee]
            zigpy_dev = dev.zigpy_dev

            # An endpoint is listed before its Simple Descriptor lands; only one
            # with clusters can be given handlers.
            endpoint_count = len([ep for ep_id, ep in zigpy_dev.endpoints.items()
                                  if ep_id != 0 and (getattr(ep, "in_clusters", None)
                                                     or getattr(ep, "out_clusters", None))])
            handler_count = len(dev.handlers)

            # Success path: endpoints discovered and handlers not yet built
            if endpoint_count > 0 and handler_count == 0:
                logger.info(
                    f"[{ieee}] Endpoints discovered after ~{2 + attempt * POLL_INTERVAL:.0f}s "
                    f"({endpoint_count} endpoints) - building handlers"
                )
                logger.info(
                    f"[{ieee}] Zigpy status: is_initialized={zigpy_dev.is_initialized}, "
                    f"status={zigpy_dev.status}, endpoints={list(zigpy_dev.endpoints.keys())}"
                )
                dev._identify_handlers()
                if hasattr(dev, 'capabilities'):
                    dev.capabilities._detect_capabilities()
                # Claim the init BEFORE the pipeline runs: it does seconds of radio
                # I/O and zigpy's device_initialized() overwhelmingly fires inside
                # that window, which is exactly the race being closed.
                if not hasattr(self, '_full_init_ts'):
                    self._full_init_ts = {}
                self._full_init_ts[ieee] = time.time()
                await self.announce_device(ieee)
                await self._async_device_initialized(ieee)
                # Re-stamp on completion so the guard's grace period is
                # measured from when the pipeline actually finished.
                self._full_init_ts[ieee] = time.time()
                return

            # Already fully initialised by device_initialized() path - nothing to do
            if handler_count > 0:
                logger.debug(f"[{ieee}] Handlers already built ({handler_count}) - nothing to do")
                return

            # Log progress every ~30s so it's visible what we're waiting for
            if attempt > 0 and attempt % 10 == 0:
                logger.info(
                    f"[{ieee}] Still waiting for endpoint discovery "
                    f"(attempt {attempt}/{attempts}, "
                    f"is_initialized={zigpy_dev.is_initialized}, "
                    f"endpoints={list(zigpy_dev.endpoints.keys())})"
                )

            await asyncio.sleep(POLL_INTERVAL)

        # Timeout - log final state so we know where it got stuck
        if ieee in self.devices:
            dev = self.devices[ieee]
            zigpy_dev = dev.zigpy_dev
            logger.warning(
                f"[{ieee}] No endpoints discovered after {MAX_WAIT_SECONDS}s "
                f"(is_initialized={zigpy_dev.is_initialized}, "
                f"status={zigpy_dev.status}, "
                f"endpoints={list(zigpy_dev.endpoints.keys())}). "
                f"Device may be sleeping - handlers will be built when zigpy "
                f"fires device_initialized."
            )

    def device_initialized(self, device: zigpy.device.Device):
        """Called when a device is fully initialised."""
        ieee = str(device.ieee)
        # zigpy interviews a refused device that is still leaving, and says so here only.
        if getattr(self, 'ban_manager', None) and self.ban_manager.is_banned(ieee):
            logger.warning(f"[{ieee}] refused device finished its interview: removing it")
            asyncio.create_task(self._kick_banned_device(device))
            return
        logger.info(f"Device initialised: {ieee}")

        if not hasattr(self, 'state_cache'):
            self.state_cache = {}
        if not hasattr(self, '_full_init_ts'):
            self._full_init_ts = {}

        # _delayed_handler_init() races this callback — it proceeds as soon as it
        # sees endpoints, without waiting for zigpy to confirm the interview. When
        # it wins, this guard stops a second handler rebuild and re-broadcast,
        # which made the device list flash and join progress jump backward.
        # Only a run that built handlers counts: one that found no clusters yet
        # must not stop this, the call that brings them, from building them.
        just_inited = ((time.time() - self._full_init_ts.get(ieee, 0)) < 10
                       and ieee in self.devices and bool(self.devices[ieee].handlers))

        if ieee in self.devices:
            # Refresh in place — preserves listeners/state across re-inits
            wrapper = self.devices[ieee]
            # A quirk arrives as a new device object with replaced endpoints; handlers
            # built from the raw one would serve clusters the device no longer has.
            replaced = wrapper.zigpy_dev is not device
            wrapper.zigpy_dev = device
            if replaced or not just_inited:
                wrapper._identify_handlers()
                if hasattr(wrapper, 'capabilities'):
                    wrapper.capabilities._detect_capabilities()
            wrapper.last_seen = int(time.time() * 1000)
        else:
            self.devices[ieee] = ZigManDevice(self, device)
            self.devices[ieee].last_seen = int(time.time() * 1000)
            if ieee in self.state_cache:
                self.devices[ieee].restore_state(self.state_cache[ieee])

        # Auto-pair Hive thermostat ↔ receiver
        if getattr(self, '_permit_join_via', None):
            new_model = str(device.model or "").upper()
            via_ieee = self._permit_join_via

            if via_ieee in self.devices:
                via_model = str(self.devices[via_ieee].zigpy_dev.model or "").upper()

                # SLT thermostat joined via SLR receiver
                if "SLT" in new_model and ("SLR" in via_model or "RECEIVER" in via_model):
                    self.device_settings.setdefault(via_ieee, {})["paired_thermostat"] = ieee
                    self.device_settings.setdefault(ieee, {})["paired_receiver"] = via_ieee
                    self._save_json("./data/device_settings.json", self.device_settings)
                    logger.info(f"🔗 Auto-paired thermostat [{ieee}] ↔ receiver [{via_ieee}]")
                    # Schedule the radio-level bind + report-config
                    asyncio.create_task(
                        self._setup_hive_thermostat_binding(slt_ieee=ieee, slr_ieee=via_ieee)
                    )

                # SLR receiver joined via SLT thermostat (reverse)
                elif ("SLR" in new_model or "RECEIVER" in new_model) and "SLT" in via_model:
                    self.device_settings.setdefault(ieee, {})["paired_thermostat"] = via_ieee
                    self.device_settings.setdefault(via_ieee, {})["paired_receiver"] = ieee
                    self._save_json("./data/device_settings.json", self.device_settings)
                    logger.info(f"🔗 Auto-paired receiver [{ieee}] ↔ thermostat [{via_ieee}]")
                    asyncio.create_task(
                        self._setup_hive_thermostat_binding(slt_ieee=via_ieee, slr_ieee=ieee)
                    )

        if not just_inited:
            asyncio.create_task(self._async_device_initialized(ieee))
            self._emit_sync("device_initialized", {"ieee": ieee})
        else:
            logger.debug(
                f"[{ieee}] device_initialized: already fully initialised "
                f"{time.time() - self._full_init_ts.get(ieee, 0):.1f}s ago via "
                f"delayed-handler-init fallback — skipping duplicate pipeline run"
            )
        self._rebuild_name_maps()

        # Refresh interview status — transitions to "interviewed"
        try:
            self.interview_status.emit_for(ieee)
        except Exception as _e:
            logger.debug(f"[{ieee}] interview_status.emit_for failed: {_e}")

    async def _async_device_initialized(self, ieee: str):
        """Configure device after initialization."""
        if ieee not in self.devices:
            return
        try:
            zdev = self.devices[ieee]

            async def setup():
                from modules.device_profiles_apply import apply_entry_reporting, apply_profile
                self._emit_sync("join_progress", {"ieee": ieee, "stage": "configuring"})
                # The entry's rows first, so they get the reporting table's slots;
                # handler configure after, so it still wins a conflict.
                await apply_entry_reporting(zdev)
                done = await zdev.configure()

                # Before MQTT announce so the capability set reaches discovery, and
                # before poll() so friendly keys are in the first snapshot. Idempotent.
                try:
                    await apply_profile(zdev, push_reporting=False)
                except Exception as _e:
                    logger.warning(f"[{ieee}] apply_profile failed: {_e}")

                self._emit_sync("join_progress", {"ieee": ieee, "stage": "polling"})
                await zdev.poll()
                return done

            # Observed like a Maintenance action: "ready" carries what the
            # device actually took (docs/device-ops.md).
            from modules import device_ops
            report = await device_ops.run(ieee, "join", setup, self._emit_sync)
            if report["error"]:
                raise RuntimeError(report["error"])
            logger.info(f"[{ieee}] Device set up: {report['verdict']} "
                        f"({report['passed']} confirmed, {report['failed']} not taken)")
            self._emit_sync("join_progress", {"ieee": ieee, "stage": "ready",
                                              **{k: report[k] for k in ("verdict", "passed", "declined",
                                                                        "failed", "steps", "advice")}})

            if self.mqtt:
                await self.announce_device(ieee)

            # Cache topology (endpoints + clusters) — zero device traffic,
            # reads already-interviewed state from zigpy.
            try:
                from modules.zigbee_cache import record_topology
                record_topology(zdev.zigpy_dev)
            except Exception as e:
                logger.warning(f"[{ieee}] Topology cache failed: {e}")

            from modules.device_facts import record_declared
            record_declared(ieee, zdev.zigpy_dev)

            # Background: its frames queue behind other devices' (one at a time).
            from modules.probe_lite import probe_lite
            task = asyncio.create_task(probe_lite(zdev, force=True))
            self._bg_tasks = getattr(self, "_bg_tasks", set())
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)

        except Exception as e:
            logger.warning(f"[{ieee}] Device configuration failed: {e}")
            self._emit_sync("join_progress", {"ieee": ieee, "stage": "error", "error": str(e)})

    def device_left(self, device: zigpy.device.Device):
        ieee = str(device.ieee)
        logger.info(f"Device left: {ieee}")

        if ieee in self.devices:
            self.devices[ieee]._available = False
            self.handle_device_update(self.devices[ieee], {"available": False})

        if hasattr(self, 'polling_scheduler'):
            self.polling_scheduler.disable_for_device(ieee)

        name = getattr(self, 'friendly_names', {}).get(ieee, "Unknown")
        self._emit_sync("log", {"level": "WARNING",
                                "message": f"[{ieee}] ({name}) Device Left - marked offline",
                                "ieee": ieee, "device_name": name, "category": "connection"})
        self._emit_sync("device_offline", {"ieee": ieee, "name": name})

    def device_removed(self, device: zigpy.device.Device):
        ieee = str(device.ieee)
        logger.info(f"Device removed: {ieee}")

        if ieee in self.devices:
            self.devices[ieee].cleanup()
            del self.devices[ieee]

        if hasattr(self, 'interview_status'):
            try:
                self.interview_status.on_device_removed(ieee)
            except Exception:
                pass

        if hasattr(self, 'state_cache') and ieee in self.state_cache:
            del self.state_cache[ieee]
            self._save_state_cache()

        if hasattr(self, '_full_init_ts'):
            self._full_init_ts.pop(ieee, None)

        if hasattr(self, 'polling_scheduler'):
            self.polling_scheduler.disable_for_device(ieee)

        self._rebuild_name_maps()

        name = getattr(self, 'friendly_names', {}).get(ieee, "Unknown")
        msg = f"[{ieee}] ({name}) Device Removed"
        self._emit_sync("log", {"level": "INFO", "message": msg, "ieee": ieee,
                                "device_name": name, "category": "connection"})
        self._emit_sync("device_left", {"ieee": ieee})

        # Prevent memory leaks from pending tasks/data
        if ieee in getattr(self, '_update_debounce_tasks', {}):
            self._update_debounce_tasks[ieee].cancel()
            del self._update_debounce_tasks[ieee]

        if ieee in getattr(self, '_pending_device_updates', {}):
            del self._pending_device_updates[ieee]
        getattr(self, '_last_logged', {}).pop(ieee, None)

    def handle_device_update(self, zha_device, changed_data, full_state=None,
                             qos: Optional[int] = None, endpoint_id: Optional[int] = None):
        """Called by ZigManDevice when state changes."""
        try:
            from modules.device_profiles_apply import derived_changes
            from modules.device_profiles import get_profile_store
            # Run the transform when raw cluster keys are present (profile
            # attribute mappings) OR when the device has any learned IEEE
            # mappings (state-key mappings cover Tuya DPs / derived keys).
            if isinstance(changed_data, dict) and changed_data and (
                    any(k.startswith(("cluster_", "attr_", "opple_0x")) for k in changed_data)
                    or get_profile_store().has_ieee_mappings(zha_device.ieee)
                    or getattr(zha_device, "_profile_live_transform", False)):
                extras = derived_changes(zha_device, changed_data)
                if extras:
                    changed_data = {**changed_data, **extras}
                    # Keep state authoritative so the next diff is correct.
                    zha_device.state.update(extras)
                    # full_state marks a republish of cached state, not a report.
                    if full_state is None:
                        zha_device.note_temperature(extras)
        except Exception as e:
            logger.debug(f"[{zha_device.ieee}] Profile transform failed: {e}")

        ieee = zha_device.ieee

        # >>> Instant Universal Automation Trigger <<<
        # Fire automation immediately before any debouncing/sleeping occurs
        if hasattr(self, 'automation') and changed_data:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self.automation.evaluate(ieee, changed_data))
            except Exception as e:
                logger.error(f"[{ieee}] Instant automation trigger failed: {e}")

        # >>> Telemetry history recording <<<
        # Persist attribute changes to DuckDB for History tab / trend charts.
        if getattr(self, 'telemetry_collector', None) and changed_data:
            try:
                self.telemetry_collector.record_state_change(ieee, changed_data)
            except Exception as e:
                logger.debug(f"[{ieee}] Telemetry record failed: {e}")

        # 1. Initialize accumulation dictionaries if they don't exist yet
        if not hasattr(self, '_pending_device_updates'):
            self._pending_device_updates = {}

        if not hasattr(self, '_update_debounce_tasks'):
            self._update_debounce_tasks = {}

        if ieee not in self._pending_device_updates:
            self._pending_device_updates[ieee] = {}

        # 2. ACCUMULATE the changes instead of replacing them
        self._pending_device_updates[ieee].update(changed_data)

        if ieee in self._update_debounce_tasks:
            self._update_debounce_tasks[ieee].cancel()

        self._update_debounce_tasks[ieee] = asyncio.create_task(
            self._debounced_device_update(zha_device, full_state, qos, endpoint_id)
        )

    async def _debounced_device_update(self, zha_device, full_state, qos, endpoint_id):
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            return

        ieee = zha_device.ieee

        # 3. Pop the accumulated data for processing
        changed_data = self._pending_device_updates.pop(ieee, {})
        if not changed_data:
            return

        device_caps = getattr(zha_device, 'capabilities', None)
        has_motion = device_caps.has_capability('motion_sensor') if device_caps else False

        # Build safe MQTT payload (delta-only)
        safe_mqtt_payload = sanitise_device_state(changed_data.copy())

        # safely handle zigpy device attributes
        zigpy_dev = getattr(zha_device, 'zigpy_dev', None)

        safe_mqtt_payload['available'] = zha_device.is_available()
        safe_mqtt_payload['lqi'] = getattr(zigpy_dev, 'lqi', 0) if zigpy_dev else 0
        rssi = getattr(zigpy_dev, 'rssi', None) if zigpy_dev else None
        if rssi is not None:
            safe_mqtt_payload['rssi'] = rssi

        # Contact sensor HA value transforms
        contact_keys = [k for k in safe_mqtt_payload.keys() if k.startswith('contact_') and k.split('_')[-1].isdigit()]
        for ck in contact_keys:
            ep_suffix = ck.split('_')[-1]
            contact_val = safe_mqtt_payload[ck]
            if isinstance(contact_val, bool):
                ha_val = contact_val  # True=closed
                open_key = f"is_open_{ep_suffix}"
                closed_key = f"is_closed_{ep_suffix}"
                safe_mqtt_payload[open_key] = not ha_val
                safe_mqtt_payload[closed_key] = ha_val

        # Also handle top-level 'contact' key
        if 'contact' in safe_mqtt_payload and isinstance(safe_mqtt_payload['contact'], bool):
            ha_val = safe_mqtt_payload['contact']
            safe_mqtt_payload['is_open'] = not ha_val
            safe_mqtt_payload['is_closed'] = ha_val

        # Remove internal keys
        keys_to_remove = [k for k in list(safe_mqtt_payload.keys())
                          if k.endswith('_raw') or k.startswith('attr_')]

        if not has_motion:
            keys_to_remove.extend(['occupancy', 'motion', 'presence'])

        for key in keys_to_remove:
            safe_mqtt_payload.pop(key, None)

        # Fix multi-endpoint state
        mqtt_only = {}
        endpoint_state_keys = [k for k in safe_mqtt_payload.keys()
                               if k.startswith('state_') and k[6:].isdigit()]
        if endpoint_state_keys and endpoint_id is not None:
            endpoint_state_key = f"state_{endpoint_id}"
            if endpoint_state_key in safe_mqtt_payload:
                mirrored = {'state': safe_mqtt_payload[endpoint_state_key]}
                if f"on_{endpoint_id}" in safe_mqtt_payload:
                    mirrored['on'] = safe_mqtt_payload[f"on_{endpoint_id}"]
                from modules.endpoint_kind import primary_onoff_endpoint
                if endpoint_id == (primary_onoff_endpoint(zha_device) or endpoint_id):
                    safe_mqtt_payload.update(mirrored)
                elif device_caps and device_caps.has_capability('light'):
                    # HA's light entities of one device share the bare keys.
                    mqtt_only = mirrored

        if 'state' in safe_mqtt_payload and isinstance(safe_mqtt_payload['state'], (int, float)):
            del safe_mqtt_payload['state']
            if endpoint_state_keys:
                first_ep_key = sorted(endpoint_state_keys)[0]
                safe_mqtt_payload['state'] = safe_mqtt_payload[first_ep_key]

        # Update cache
        if not hasattr(self, 'state_cache'):
            self.state_cache = {}

        if ieee not in self.state_cache:
            self.state_cache[ieee] = {}

        cache_update = changed_data.copy()
        cache_update['available'] = zha_device.is_available()
        cache_update['lqi'] = getattr(zigpy_dev, 'lqi', 0) if zigpy_dev else 0
        if rssi is not None:
            cache_update['rssi'] = rssi
        self.state_cache[ieee].update(sanitise_device_state(cache_update))
        self._cache_dirty = True

        # Emit to WebSocket (only changed data)
        self._emit_sync("device_updated", {"ieee": ieee, "data": safe_mqtt_payload})

        # Publish to MQTT (delta-only)
        if getattr(self, 'mqtt', None):
            safe_name = self.get_safe_name(ieee)
            mqtt_qos = qos
            asyncio.create_task(
                self.mqtt.publish(safe_name, json.dumps({**safe_mqtt_payload, **mqtt_only}),
                                  ieee=ieee, qos=mqtt_qos, retain=True)
            )

        # One line per update, of what actually changed (docs/logbook.md)
        from modules.logbook import loggable_changes
        friendly_name = getattr(self, 'friendly_names', {}).get(ieee, "Unknown")
        if not hasattr(self, '_last_logged'):
            self._last_logged = {}
        logged = loggable_changes(self._last_logged.setdefault(ieee, {}), changed_data)
        if logged:
            ep_str = f"[EP{endpoint_id}]" if endpoint_id is not None else ""
            pairs = ", ".join(f"{k}={v}" for k, v in logged.items())
            log_payload = {
                "level": "INFO", "message": f"[{ieee}] ({friendly_name}) {ep_str} {pairs}",
                "ieee": ieee, "device_name": friendly_name, "category": "attribute_update",
                "attribute": ",".join(logged),
                "value": next(iter(logged.values())) if len(logged) == 1 else logged,
                "endpoint_id": endpoint_id
            }
            self._emit_sync("log", prepare_for_json(log_payload))

        # Schedule debounced cache save
        if hasattr(self, '_schedule_save'):
            self._schedule_save()
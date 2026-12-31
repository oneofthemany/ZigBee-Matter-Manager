"""
Zigbee Matter service core — ZigbeeService, composed from focused mixins
(config building, MQTT, topology, banning, database, tabs).

This file keeps lifecycle (start/stop), the zigpy listener interface, and the
device operations: update handling, announce, send_command, rename, configure,
interview, poll, bind, permit_join, touchlink and get_device_list.
"""
import asyncio
import logging
import json
import sys
import time
import os
import re
import traceback

# Exception types that indicate a code bug rather than a transient hardware
# failure. Retrying these pushes the process past the launcher's
# HEALTHY_SECONDS threshold, which blocks recovery standby.
_CODE_BUG_EXCEPTIONS = (
    AttributeError, TypeError, NameError, ImportError,
    SyntaxError, IndentationError,
)
from typing import Dict, Any, Optional
from contextlib import suppress

import bellows.uart
import bellows.config
from bellows.ash import NcpFailure
import zigpy.types
import zigpy.config
import zigpy.device
import bellows.ezsp
import zigpy_znp.api
import zigpy_znp.config
from pathlib import Path

import zigpy.zdo.types as zdo_types
from zigpy.zcl.clusters.security import IasZone

from device import ZigManDevice
from device.core import quirk_name_of
from modules import device_learning, device_observer

# Clusters-modal discovery: reads per request, and the total read time before
# the rest is reported unread.
DISCOVERY_READ_CHUNK = 4
DISCOVERY_READ_BUDGET = 20.0

COORDINATOR_STATE_KEYS = {"manufacturer", "model", "power_source", "last_seen",
                          "lqi", "rssi", "available"}
from modules import device_class
from modules.endpoint_kind import device_endpoint_function
from modules.json_helpers import prepare_for_json, sanitise_device_state
from modules.packet_stats import packet_stats
from modules.zones import ZoneManager
from handlers.zones_handler import setup_rssi_listener
from modules.zigbee_debug import get_debugger
from handlers.fast_path import FastPathProcessor
from modules.device_ban import get_ban_manager
from modules.touchlink import create_touchlink_manager, TouchlinkManager
from modules.automation import AutomationEngine
from modules.ota import OTAManager, build_ota_config
from modules.multipan import MultiPanManager

# Import mixins
from core.config_builder import ConfigBuilderMixin
from core.mqtt_handler import MQTTHandlerMixin
from core.topology import TopologyMixin
from core.banning import BanningMixin
from core.database import DatabaseMixin
from core.tabs import TabsMixin
from core.polling import PollingScheduler

logger = logging.getLogger("core")

# Try Loading Quirks
try:
    import zhaquirks
    try:
        import zhaquirks.centralite
        logger.info("Loaded Centralite/Hive quirks")
    except ImportError:
        pass
    zhaquirks.setup()
    logger.info("ZHA Quirks loaded successfully")
except Exception as e:
    logging.warning(f"Failed to load ZHA Quirks: {e}")


from core.quirk_resolver import quirk_resolver as _quirk_resolver
from core.naming import NamingMixin

from core.command_router import CommandRouterMixin
from core.lifecycle import DeviceLifecycleMixin

# Settings the Control tab's valve card has a control for.

VALVE_CONTROL_SETTINGS = ("window_detection", "child_lock", "valve_detection",
                          "motor_calibration", "sensor_type", "external_temp")

# A device-list build longer than this logs where its time went.
DEVICE_LIST_SLOW_S = 0.5

class ZigbeeService(
    ConfigBuilderMixin,
    MQTTHandlerMixin,
    TopologyMixin,
    BanningMixin,
    DatabaseMixin,
    TabsMixin,
    DeviceLifecycleMixin,
    CommandRouterMixin,
    NamingMixin,
):
    """
    Core Zigbee service implementing zigpy's listener interface.
    Based on ZHA's gateway architecture with MQTT command handling.
    """

    def __init__(self, port, mqtt_client, config, event_callback=None):
        self.port = port
        self.app = None
        self.mqtt = mqtt_client
        self.callback = event_callback
        self._update_debounce_tasks = {}

        # Connect MQTT callbacks
        if self.mqtt:
            self.mqtt.command_callback = self.handle_mqtt_command
            self.mqtt.ha_status_callback = self.republish_all_devices
            self.mqtt.status_change_callback = self.handle_bridge_status_change

        self.event_callback = event_callback or self._default_event_callback

        self.devices: Dict[str, ZigManDevice] = {}
        self.friendly_names = self._load_json("./data/names.json")
        self.device_settings = self._load_json("./data/device_settings.json")

        # Device override manager
        from modules.device_overrides import get_override_manager
        self.override_manager = get_override_manager()

        self.polling_config = self._load_json("./data/polling_config.json")

        # State cache
        self.state_cache = self._load_json("./data/device_state_cache.json")
        self._cache_dirty = False
        self._save_task = None
        self._debounce_seconds = 2.0

        self.join_history = []
        self._config = config
        self.multipan: Optional['MultiPanManager'] = None

        # Pairing state
        self.pairing_expiration = 0
        self._permit_join_via = None  # IEEE of device used for targeted permit join

        # Banning
        self.ban_manager = get_ban_manager()

        # Polling scheduler
        self.polling_scheduler = PollingScheduler(self)

        # Background tasks
        self._save_task = None
        self._watchdog_task = None
        self._db_maintenance_task = None
        self._announce_task = None
        self._zones_init_task = None
        self._scan_task = None
        self._scan_in_progress = False
        self._scan_last_completed = None

        # IEEE lookup by name (for MQTT command routing)
        self._name_to_ieee: Dict[str, str] = {}
        self._node_id_to_ieee: Dict[str, str] = {}

        # Fast-path processor
        self.fast_path = FastPathProcessor(self)
        logger.info("Fast-path processor initialised")

        # Group Manager
        from modules.groups import GroupManager
        self.group_manager = GroupManager(self)

        # Zone Manager
        self.zone_manager = None

        # Connect group command callback
        if self.mqtt:
            self.mqtt.group_command_callback = self.group_manager.handle_mqtt_group_command

        self._accepting_commands = False

        # Touchlink
        self._touchlink: Optional[TouchlinkManager] = None

        # Tabs
        self.device_tabs = self._load_json("./data/device_tabs.json") or {}

        # Automation engine
        self.automation = AutomationEngine(
            device_registry_getter=lambda: self.devices,
            friendly_names_getter=lambda: self.friendly_names,
            event_emitter=self.callback,
            group_manager_getter=lambda: getattr(self, 'group_manager', None),
            matter_device_getter=lambda: self._get_matter_devices(),
        )

        # OTA firmware update manager
        self.ota_manager = None

        os.makedirs("logs", exist_ok=True)

        # Interview status tracker — observes interview state for the UI
        from modules.interview_status import InterviewStatusTracker
        self.interview_status = InterviewStatusTracker(self)

    # UTILITY METHODS

    async def _default_event_callback(self, event_type: str, data: dict):
        pass

    def _get_matter_devices(self):
        """Return Matter device registry for automation engine merged view."""
        try:
            from main import get_matter_bridge
            mb = get_matter_bridge()
            return mb.devices if mb else {}
        except Exception:
            return {}

    def _load_json(self, f):
        if os.path.exists(f):
            try:
                with open(f, 'r') as file:
                    return json.load(file)
            except Exception as e:
                logger.warning(f"Failed to load {f}: {e}")
                return {}
        return {}

    def _save_json(self, f, data):
        try:
            safe_data = prepare_for_json(data)
            with open(f, 'w') as file:
                json.dump(safe_data, file, indent=2)
        except Exception as e:
            logger.error(f"Failed to save {f}: {e}")

    def _save_state_cache(self):
        self._save_json("./data/device_state_cache.json", self.state_cache)

    async def _debounced_save(self):
        try:
            await asyncio.sleep(self._debounce_seconds)
            if self._cache_dirty:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(None, self._save_state_cache)
                self._cache_dirty = False
                logger.debug("State cache saved to disk")
        except asyncio.CancelledError:
            pass

    def _schedule_save(self):
        if self._save_task and not self._save_task.done():
            self._save_task.cancel()
        self._save_task = asyncio.create_task(self._debounced_save())

    async def _loop_watchdog(self):
        """Monitor event loop lag."""
        while True:
            start = time.monotonic()
            await asyncio.sleep(1)
            duration = time.monotonic() - start
            if duration > 1.5:
                logger.warning(f"Event loop blocked for {duration:.2f}s (should be ~1.0s)")

    # EVENT EMISSION

    def _emit_sync(self, evt, data):
        if self.callback:
            asyncio.create_task(self.callback(evt, data))

    async def _emit(self, evt, data):
        if self.callback:
            await self.callback(evt, data)

    # START / STOP

    async def start(self, network_key=None, probe_progress_cb=None):
        """Start the Zigbee network with enhanced resilience."""
        # Backwards compatibility migration
        if 'ezsp_config' in self._config and 'ezsp' not in self._config:
            logger.info("Migrating old EZSP config format...")
            self._config['ezsp'] = {
                'baudrate': self._config.get('baudrate', 460800),
                'flow_control': self._config.get('flow_control', 'hardware'),
                'config': self._config['ezsp_config']
            }

        # Probe radio type + serial parameters (protocol-level handshake)
        probe_result = await self._probe_radio_type(progress_cb=probe_progress_cb)

        # MULTIPAN INTERCEPT — if Jedi detected RCP firmware, start the
        # CPC daemon stack and redirect bellows to the zigbeed socket.
        adapter_family = probe_result.get("adapter_family", "")
        if adapter_family == "Silicon Labs CPC Multi-PAN (RCP)":
            logger.info(
                "MultiPAN RCP firmware detected — starting CPC stack..."
            )
            logger.debug(f"MultiPAN probe_result: {probe_result}")
            try:
                from modules.multipan import MultiPanManager

                multipan_config = self._config.get("multipan", {})
                self.multipan = MultiPanManager(
                    zigbee_config=self._config,
                    multipan_config=multipan_config,
                    event_emitter=self._emit,
                )

                if await self.multipan.start(serial_port=self.port, jedi_result=probe_result):
                    # Override port — bellows will connect to zigbeed's socket
                    # instead of the serial port (which cpcd now owns)
                    original_port = self.port
                    self.port = self.multipan.ezsp_socket
                    logger.info(
                        f"MultiPAN active: {original_port} → {self.port}"
                    )

                    # Re-probe: socket path → returns EZSP with no serial params
                    probe_result = await self._probe_radio_type()
                else:
                    logger.error(
                        "MultiPAN stack failed to start — "
                        "falling back to direct serial (may fail if "
                        "dongle has RCP firmware)"
                    )
                    await self.multipan.stop()
                    self.multipan = None

            except ImportError:
                logger.warning(
                    "multipan module not available — "
                    "cannot use MultiPAN RCP firmware. "
                    "Install cpcd/zigbeed or flash NCP firmware."
                )
            except Exception as e:
                logger.error(f"MultiPAN startup error: {e}")
                self.multipan = None

        radio_type = probe_result["radio_type"]
        logger.info(
            f"✅ Detected radio: {radio_type} @ "
            f"{probe_result.get('baudrate', '?')} baud / "
            f"{probe_result.get('flow_control', '?')} flow"
        )

        # Import correct driver
        if radio_type == "EZSP":
            from bellows.zigbee.application import ControllerApplication
        elif radio_type == "ZNP":
            from zigpy_znp.zigbee.application import ControllerApplication
        elif radio_type == "DECONZ":
            from zigpy_deconz.zigbee.application import ControllerApplication
        else:
            raise RuntimeError(f"Unsupported radio type: {radio_type}")

        # Build config using detected serial parameters
        if radio_type == "EZSP":
            ezsp_conf = {}
            user_ezsp = self._config.get('ezsp', {}).get('config', {})
            for key, val in user_ezsp.items():
                if key.startswith('CONFIG_'):
                    ezsp_conf[key] = val
                    logger.info(f"User override: {key} = {val}")
            conf = self._build_ezsp_config(ezsp_conf, network_key, detected=probe_result)
        elif radio_type == "ZNP":
            conf = self._build_znp_config(network_key, detected=probe_result)
        elif radio_type == "DECONZ":
            conf = self._build_deconz_config(network_key, detected=probe_result)

        # Credentials staged by the setup wizard must reach the radio before the
        # stack starts — zigpy never applies them to an already-formed radio.
        try:
            from modules.network_migrate import apply_pending_restore
            await apply_pending_restore(ControllerApplication, conf)
        except Exception as e:
            logger.error(
                f"Pending network restore failed: {e} — "
                f"starting with the radio's current network"
            )

        self._network_reformed = False

        # Robust startup with retries
        for attempt in range(12):
            try:
                # MultiPAN: zigbeed doesn't support EZSP readCounters.
                _original_watchdog_feed = None
                if self.multipan and self.multipan.is_running:
                    _original_watchdog_feed = getattr(
                        ControllerApplication, '_watchdog_feed', None
                    )

                    async def _noop_watchdog_feed(self_app):
                        pass

                    ControllerApplication._watchdog_feed = _noop_watchdog_feed
                    logger.info(
                        "MultiPAN: patched _watchdog_feed to no-op "
                        "(zigbeed does not support readCounters)"
                    )

                self.app = await ControllerApplication.new(
                    config=conf, auto_form=True, start_radio=True,
                    device_resolver=_quirk_resolver(),
                )

                # zigpy only applies network.key/pan_id when it FORMS a network;
                # a pre-formed radio keeps its old credentials silently. Re-form a
                # virgin network so config.yaml credentials actually take.
                self.app = await self._enforce_network_credentials(
                    ControllerApplication, conf
                )

                # MultiPAN: also cancel the watchdog task and restore the original method
                if self.multipan and self.multipan.is_running:
                    if hasattr(self.app, '_watchdog_task') and self.app._watchdog_task:
                        self.app._watchdog_task.cancel()
                    if hasattr(self.app, '_watchdog_monitor'):
                        self.app._watchdog_monitor.stop()
                    if _original_watchdog_feed is not None:
                        ControllerApplication._watchdog_feed = _original_watchdog_feed
                    logger.info("Disabled EZSP watchdog (MultiPAN/zigbeed mode)")

                self._touchlink = await create_touchlink_manager(self.app)
                if self._touchlink:
                    logger.info(f"✅ Touchlink support enabled ({self._touchlink.coordinator_type})")

                # Wrap with resilience (EZSP only)
                if radio_type == "EZSP":
                    if hasattr(self, 'resilience') and self.resilience:
                        if hasattr(self.app, '_watchdog_monitor'):
                            self.app._watchdog_monitor.stop()
                    try:
                        from modules.resilience import wrap_with_resilience
                        self.resilience = wrap_with_resilience(self.app, self._emit)
                        logger.info("✅ Resilience system enabled")
                    except Exception as e:
                        logger.warning(f"Resilience not available: {e}")

                # Register as listener
                self.app.add_listener(self)
                self._install_tx_tap()

                # Restore devices from zigpy's database
                for ieee, device in self.app.devices.items():
                    ieee_str = str(ieee)
                    if self.ban_manager.is_banned(ieee_str):
                        logger.info(f"Skipping banned device: {ieee_str}")
                        continue
                    try:
                        self.devices[ieee_str] = ZigManDevice(self, device)
                        if ieee_str in self.state_cache:
                            self.devices[ieee_str].restore_state(self.state_cache[ieee_str])
                    except _CODE_BUG_EXCEPTIONS as dev_err:
                        # A code bug in device init — exit immediately so the
                        # launcher sees a boot-crash and enters recovery standby (ZMM Manager).
                        logger.error(
                            f"[{ieee_str}] Device init failed with code error "
                            f"({type(dev_err).__name__}: {dev_err}) — exiting for recovery"
                        )
                        logger.error(f"Full traceback:\n{traceback.format_exc()}")
                        sys.exit(3)
                    except Exception as dev_err:
                        logger.error(
                            f"[{ieee_str}] Device init failed ({dev_err}) — skipping device"
                        )

                self._rebuild_name_maps()
                logger.info(f"Restored {len(self.devices)} devices from database")

                # Refreshed every start: covers devices that joined before the
                # evidence store existed, and quirk or firmware changes since.
                from modules.device_facts import record_declared
                from modules.vendor_cache import seed
                for ieee_str, zdev in self.devices.items():
                    if not zdev.is_coordinator:
                        record_declared(ieee_str, zdev.zigpy_dev)
                        try:
                            seed(zdev)
                        except Exception as e:
                            logger.debug(f"[{ieee_str}] cached vendor attributes not surfaced: {e}")

                from modules.probe_lite import backfill
                self._probe_lite_task = asyncio.create_task(backfill(self.devices.values()))
                from modules.reporting_heal import heal
                self._reporting_heal_task = asyncio.create_task(heal(self.devices.values()))

                # Recover group-registry entries that exist in the coordinator
                # DB but were lost from groups.json (old in-image storage)
                try:
                    if getattr(self, 'group_manager', None):
                        self.group_manager.resync_from_zigbee()
                except Exception as e:
                    logger.warning(f"Group registry resync failed: {e}")

                # OTA manager
                if self.app:
                    self.ota_manager = OTAManager(self, self._emit)
                    logger.info("OTA Manager initialised")

                # Start polling
                self.polling_scheduler.start()
                self._watchdog_task = asyncio.create_task(
                    self.polling_scheduler._availability_watchdog_loop()
                )
                self._db_maintenance_task = asyncio.create_task(
                    self._db_maintenance_loop()
                )
                from modules import mesh_watch
                self._mesh_watch_task = asyncio.create_task(mesh_watch.run(self))

                # Load saved polling intervals
                for ieee, interval in self.polling_config.items():
                    if ieee in self.devices:
                        self.polling_scheduler.set_interval(ieee, interval)

                await self._emit("log", {
                    "level": "INFO",
                    "message": f"Zigbee Core Started on {self.port} ({radio_type})",
                    "ieee": None
                })
                logger.info(f"Zigbee network started successfully on {self.port} ({radio_type})")
                try:
                    from modules import join_audit
                    join_audit.install(self.app, self)
                except Exception as e:
                    logger.warning(f"Join audit not installed: {e}")


                # Reset resilience watchdog after successful start
                if hasattr(self, 'resilience') and self.resilience:
                    self.resilience.last_watchdog_feed = time.time()
                    self.resilience.update_state("connected", "startup_complete")
                    logger.info("Resilience watchdog reset after successful startup")

                # Announce all devices to HA
                self._announce_task = asyncio.create_task(self.announce_all_devices())

                # Initialise zones
                self._zones_init_task = asyncio.create_task(self._init_zones_internal())

                # So time_window rules fire at the right clock time rather than
                # waiting for an incidental device update.
                try:
                    await self.automation.start()
                except Exception as e:
                    logger.error(f"Failed to start automation scheduler: {e}")

                return

            except _CODE_BUG_EXCEPTIONS as e:
                # Code bug — retrying wastes enough time to push past the
                # launcher's HEALTHY_SECONDS threshold. Exit so it enters recovery.
                logger.error(
                    f"Non-retryable code error during startup "
                    f"({type(e).__name__}: {e}) — exiting for recovery"
                )
                logger.error(f"Full traceback:\n{traceback.format_exc()}")
                if self.app:
                    try:
                        await self.app.shutdown()
                    except Exception:
                        pass
                sys.exit(3)
            except Exception as e:
                logger.warning(f"Startup Attempt {attempt + 1} failed: {e}")
                logger.error(f"Full traceback:\n{traceback.format_exc()}")
                if self.app:
                    try:
                        await self.app.shutdown()
                    except:
                        pass
                await asyncio.sleep(2)

        raise RuntimeError("Failed to start Zigbee Radio after 12 attempts. Check hardware.")

    async def _enforce_network_credentials(self, app_cls, conf):
        """
        Ensure the radio's active network matches conf['network'].

        zigpy applies the configured key/PAN only when forming (blank radio).
        A coordinator with a factory or leftover network keeps its old
        credentials silently — on a virgin install (no joined devices) we
        re-form it with the configured credentials; with devices present we
        only warn, since re-forming would orphan the whole mesh.

        Returns the app to continue with (a fresh one after a re-form).
        """
        app = self.app
        try:
            from modules.network_migrate import network_mismatches
            ni = app.state.network_info
            diffs = network_mismatches(ni, conf.get("network") or {})
        except Exception as e:
            logger.debug(f"Network credential verification skipped: {e}")
            return app

        if not diffs:
            logger.info("✅ Coordinator network credentials match config.yaml")
            return app

        joined = [
            d for d in app.devices.values()
            if getattr(d, "nwk", None) not in (None, 0x0000)
        ]
        if joined:
            logger.warning(
                f"⚠️ Coordinator network differs from config.yaml on "
                f"{', '.join(diffs)}, but {len(joined)} devices are joined — "
                f"keeping the radio's live network. Align config.yaml with "
                f"the live network, or regenerate credentials and re-pair."
            )
            return app
        if self._network_reformed:
            logger.error(
                f"Network still differs from config.yaml on "
                f"{', '.join(diffs)} after re-forming — leaving radio as-is"
            )
            return app

        self._network_reformed = True
        logger.warning(
            f"Virgin network with credential mismatch ({', '.join(diffs)}) — "
            f"re-forming coordinator with config.yaml credentials"
        )
        from modules.network_migrate import form_network_with_config
        await app.shutdown()
        await form_network_with_config(app_cls, conf)
        new_app = await app_cls.new(
            config=conf, auto_form=True, start_radio=True,
            device_resolver=_quirk_resolver(),
        )
        logger.info("✅ Coordinator re-formed with configured network credentials")
        return new_app

    async def _init_zones_internal(self):
        try:
            await asyncio.sleep(2)
            await self.init_zones()
        except Exception as e:
            logger.error(f"Failed to initialise zones: {e}")

    async def init_zones(self, mqtt_handler=None):
        """Initialise zone manager after Zigbee network is started."""
        import yaml
        self.zone_manager = ZoneManager(
            app_controller=self.app,
            mqtt_handler=mqtt_handler or self.mqtt,
            event_emitter=self._emit
        )
        if hasattr(self, 'app'):
            setup_rssi_listener(self.app, self.zone_manager)
            logger.info("RSSI listener attached to Zigbee stack")

        zones_path = Path("./data/zones.yaml")
        if zones_path.exists():
            try:
                with open(zones_path) as f:
                    zones_config = yaml.safe_load(f) or {}
                self.zone_manager.load_config(zones_config.get('zones', []))
                logger.info(f"Loaded {len(self.zone_manager.zones)} zones from config")
            except Exception as e:
                logger.error(f"Failed to load zones config: {e}")

        await self.zone_manager.start_zone()
        for zone in self.zone_manager.zones.values():
            await self.zone_manager.publish_discovery(zone)
        logger.info("Zone manager initialised")

    async def stop(self):
        """Shutdown the Zigbee network."""
        self.polling_scheduler.stop()

        if self.automation:
            with suppress(Exception):
                await self.automation.stop()

        if self.zone_manager:
            await self.zone_manager.stop_zone()
            try:
                import yaml
                configs = self.zone_manager.save_config()
                with open("./data/zones.yaml", "w") as f:
                    yaml.dump({'zones': configs}, f)
                logger.info("Saved zone configurations")
            except Exception as e:
                logger.error(f"Failed to save zones config: {e}")

        for task in [self._save_task, self._watchdog_task, self._db_maintenance_task,
                     self._announce_task, self._zones_init_task, self._scan_task,
                     getattr(self, "_mesh_watch_task", None)]:
            if task and not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

        if self.ota_manager:
            self.ota_manager.stop_background_checks()

        if self._cache_dirty:
            self._save_state_cache()

        if self.app:
            await self.app.shutdown()
            logger.info("Zigbee network stopped")

        # Stop MultiPAN stack AFTER bellows has disconnected
        if self.multipan and self.multipan.is_running:
            await self.multipan.stop()
            self.multipan = None

    # ZIGPY LISTENER INTERFACE


    # Hive SLT (sensor) -> SLR (receiver) temperature binding. Paired to a
    # third-party coordinator the SLT neither auto-binds nor auto-configures
    # reporting, so both are done here. bind_devices() is unusable: it binds
    # output->input, but the source here is the cluster server, in SLT inputs.
    # See docs/heating-controller.md.

    # Hive endpoint conventions (verified from device descriptors)
    _HIVE_SLT_THERMOSTAT_EP = 9     # SLT6 puts thermostat & temp on EP9
    _HIVE_SLR_RECEIVER_EP = 5       # SLR1c puts thermostat & temp on EP5
    _HIVE_TEMP_MEASUREMENT_CLUSTER = 0x0402

    # Reporting parameters
    _HIVE_TEMP_REPORT_MIN_S = 30
    _HIVE_TEMP_REPORT_MAX_S = 300
    _HIVE_TEMP_REPORT_CHANGE_CD = 25   # 25 centi-degrees = 0.25°C

    # Sleepy-device retry behaviour
    _HIVE_BIND_RETRY_DELAY_S = 30
    _HIVE_BIND_MAX_ATTEMPTS = 6        # ~3 minutes total

    async def _setup_hive_thermostat_binding(self, slt_ieee: str, slr_ieee: str) -> dict:
        """
        Bind the SLT's TemperatureMeasurement cluster to the SLR and
        configure reporting on it. Returns {"bound": bool, "reporting": bool,
        "messages": [...]}.

        Safe to call repeatedly — re-binding and re-configuring reporting
        is idempotent on the device side.
        """
        result = {"bound": False, "reporting": False, "messages": []}

        slt = self.devices.get(slt_ieee)
        slr = self.devices.get(slr_ieee)
        if not slt or not slr:
            msg = (f"Cannot bind {slt_ieee} → {slr_ieee}: "
                   f"slt_present={bool(slt)} slr_present={bool(slr)}")
            logger.warning(f"[hive-bind] {msg}")
            result["messages"].append(msg)
            return result

        slt_zdev = slt.zigpy_dev
        slr_zdev = slr.zigpy_dev

        # Pre-flight: verify expected endpoints/clusters
        ep = self._HIVE_SLT_THERMOSTAT_EP
        cluster_id = self._HIVE_TEMP_MEASUREMENT_CLUSTER

        if ep not in slt_zdev.endpoints:
            msg = (f"SLT {slt_ieee} missing EP{ep}; "
                   f"available: {list(slt_zdev.endpoints.keys())}")
            logger.warning(f"[hive-bind] {msg}")
            result["messages"].append(msg)
            return result

        slt_ep = slt_zdev.endpoints[ep]
        if cluster_id not in slt_ep.in_clusters:
            msg = (f"SLT {slt_ieee} EP{ep} has no input cluster "
                   f"0x{cluster_id:04x}")
            logger.warning(f"[hive-bind] {msg}")
            result["messages"].append(msg)
            return result

        if self._HIVE_SLR_RECEIVER_EP not in slr_zdev.endpoints:
            msg = (f"SLR {slr_ieee} missing EP{self._HIVE_SLR_RECEIVER_EP}; "
                   f"available: {list(slr_zdev.endpoints.keys())}")
            logger.warning(f"[hive-bind] {msg}")
            result["messages"].append(msg)
            return result

        # Step 1: ZDO Bind_req on the SLT
        dst = zdo_types.MultiAddress()
        dst.addrmode = 3                       # 64-bit IEEE + endpoint
        dst.ieee = slr_zdev.ieee
        dst.endpoint = self._HIVE_SLR_RECEIVER_EP

        for attempt in range(1, self._HIVE_BIND_MAX_ATTEMPTS + 1):
            try:
                async with asyncio.timeout(20.0):
                    await slt_zdev.zdo.Bind_req(
                        slt_zdev.ieee,
                        ep,
                        cluster_id,
                        dst,
                    )
                msg = (f"✅ Bind sent: SLT [{slt_ieee}] EP{ep}/0x{cluster_id:04x} "
                       f"→ SLR [{slr_ieee}] EP{self._HIVE_SLR_RECEIVER_EP} "
                       f"(attempt {attempt})")
                logger.info(f"[hive-bind] {msg}")
                result["messages"].append(msg)
                result["bound"] = True
                break
            except asyncio.TimeoutError:
                msg = (f"Bind attempt {attempt}/{self._HIVE_BIND_MAX_ATTEMPTS} "
                       f"timed out (SLT sleeping); retry in "
                       f"{self._HIVE_BIND_RETRY_DELAY_S}s")
                logger.info(f"[hive-bind] {msg}")
                result["messages"].append(msg)
            except Exception as e:
                msg = (f"Bind attempt {attempt}/{self._HIVE_BIND_MAX_ATTEMPTS} "
                       f"errored: {e}; retry in "
                       f"{self._HIVE_BIND_RETRY_DELAY_S}s")
                logger.warning(f"[hive-bind] {msg}")
                result["messages"].append(msg)

            if attempt < self._HIVE_BIND_MAX_ATTEMPTS:
                await asyncio.sleep(self._HIVE_BIND_RETRY_DELAY_S)

        if not result["bound"]:
            msg = (f"Gave up binding SLT [{slt_ieee}] → SLR [{slr_ieee}] "
                   f"after {self._HIVE_BIND_MAX_ATTEMPTS} attempts")
            logger.error(f"[hive-bind] {msg}")
            result["messages"].append(msg)
            return result

        # Step 2: Configure Reporting on SLT's 0x0402
        cluster = slt_ep.in_clusters[cluster_id]
        for attempt in range(1, self._HIVE_BIND_MAX_ATTEMPTS + 1):
            try:
                async with asyncio.timeout(20.0):
                    cfg_result = await cluster.configure_reporting(
                        attribute=0x0000,                       # measured_value
                        min_interval=self._HIVE_TEMP_REPORT_MIN_S,
                        max_interval=self._HIVE_TEMP_REPORT_MAX_S,
                        reportable_change=self._HIVE_TEMP_REPORT_CHANGE_CD,
                    )
                msg = (f"✅ SLT temp reporting configured: "
                       f"min={self._HIVE_TEMP_REPORT_MIN_S}s "
                       f"max={self._HIVE_TEMP_REPORT_MAX_S}s "
                       f"change={self._HIVE_TEMP_REPORT_CHANGE_CD}cd "
                       f"→ {cfg_result}")
                logger.info(f"[hive-bind] {msg}")
                result["messages"].append(msg)
                result["reporting"] = True
                return result
            except asyncio.TimeoutError:
                msg = (f"Configure Reporting attempt "
                       f"{attempt}/{self._HIVE_BIND_MAX_ATTEMPTS} timed out; "
                       f"retry in {self._HIVE_BIND_RETRY_DELAY_S}s")
                logger.info(f"[hive-bind] {msg}")
                result["messages"].append(msg)
            except Exception as e:
                msg = (f"Configure Reporting attempt "
                       f"{attempt}/{self._HIVE_BIND_MAX_ATTEMPTS} errored: {e}; "
                       f"retry in {self._HIVE_BIND_RETRY_DELAY_S}s")
                logger.warning(f"[hive-bind] {msg}")
                result["messages"].append(msg)

            if attempt < self._HIVE_BIND_MAX_ATTEMPTS:
                await asyncio.sleep(self._HIVE_BIND_RETRY_DELAY_S)

        msg = ("Bind succeeded but Configure Reporting did not. "
               "SLT may report on default firmware schedule, or not at all.")
        logger.warning(f"[hive-bind] {msg}")
        result["messages"].append(msg)
        return result

    async def repair_hive_thermostat_binding(self, slr_ieee: str) -> dict:
        """
        Public entry point for re-running the SLT→SLR binding. Useful for
        devices that were paired before this code existed, or to recover
        after a device drops off and rejoins.

        Looks up the paired SLT from device_settings and runs the helper.
        """
        slr_settings = self.device_settings.get(slr_ieee, {})
        slt_ieee = slr_settings.get("paired_thermostat")
        if not slt_ieee:
            return {
                "bound": False,
                "reporting": False,
                "messages": [
                    f"No paired_thermostat in device_settings for SLR {slr_ieee}. "
                    f"Pair via 'Permit Join via Heatlink' first."
                ],
            }
        return await self._setup_hive_thermostat_binding(slt_ieee, slr_ieee)


    # Stub listener methods required by zigpy
    def device_relays_updated(self, device: zigpy.device.Device, relays):
        pass

    def group_member_removed(self, *args, **kwargs): pass
    def group_member_added(self, *args, **kwargs): pass
    def group_added(self, *args, **kwargs): pass
    def group_removed(self, *args, **kwargs): pass

    # RAW TX TAP — every outgoing packet, raw bytes, to the packet debugger
    # and any running probe (the RX side is handle_message below)

    def _install_tx_tap(self):
        app = self.app
        if app is None or getattr(app, "_zmm_tx_tap", False):
            return
        orig = app.send_packet

        async def send_packet(packet):
            try:
                self._on_tx_packet(packet)
            except Exception as e:
                logger.debug(f"TX tap error: {e}")
            return await orig(packet)

        app.send_packet = send_packet   # instance attr shadows the class method
        app._zmm_tx_tap = True

    def _on_tx_packet(self, packet):
        debugger = get_debugger()
        dbg_on = bool(debugger and debugger.enabled)
        if not dbg_on and not getattr(self, "_probe_taps", None):
            return
        dst = packet.dst
        mode = getattr(dst, "addr_mode", None)
        addr = getattr(dst, "address", None)
        nwk = None
        if mode == zigpy.types.AddrMode.NWK:
            nwk = int(addr)
            try:
                ieee = str(self.app.get_device(nwk=addr).ieee)
            except KeyError:
                ieee = f"nwk:0x{nwk:04X}"
        elif mode == zigpy.types.AddrMode.IEEE:
            ieee = str(addr)
        elif mode == zigpy.types.AddrMode.Group:
            ieee = f"group:0x{int(addr):04X}"
        else:
            ieee = "broadcast"
        message = packet.data.serialize()
        profile, cluster = int(packet.profile_id), int(packet.cluster_id)
        src_ep, dst_ep = int(packet.src_ep or 0), int(packet.dst_ep or 0)

        tap = getattr(self, "_probe_taps", {}).get(ieee)
        if tap is not None:
            tap(profile, cluster, src_ep, dst_ep, message, direction="TX")

        if dbg_on:
            debugger.capture_packet(
                sender_ieee=ieee, sender_nwk=nwk, profile=profile, cluster=cluster,
                src_ep=src_ep, dst_ep=dst_ep, message=message,
                direction="TX", record_flow=False,
            )

    # RAW MESSAGE HANDLER (zigpy listener)

    def handle_message(
            self,
            sender: zigpy.device.Device,
            profile: int,
            cluster: int,
            src_ep: int,
            dst_ep: int,
            message: bytes
    ):
        """Raw message interceptor - called for EVERY Zigbee message."""
        ieee = str(sender.ieee)

        # 0. FULL-PROBE TAP (modules/device_probe.py) — raw frames while a probe runs
        tap = getattr(self, "_probe_taps", {}).get(ieee)
        if tap is not None:
            tap(profile, cluster, src_ep, dst_ep, message)

        # 0b. Evidence: which EP reports what (modules/device_observer.py)
        try:
            device_observer.observe(ieee, profile, cluster, src_ep, message)
        except Exception as e:
            logger.debug(f"[{ieee}] observe failed: {e}")

        # 0c. Raw frames for a device being learned (modules/device_learning.py)
        try:
            device_learning.capture(ieee, profile, cluster, src_ep, message)
        except Exception as e:
            logger.debug(f"[{ieee}] learning capture failed: {e}")

        # 1. DEBUGGER + FLOW ANALYZER
        try:
            debugger = get_debugger()
            if debugger:
                debugger.capture_packet(
                    sender_ieee=ieee,
                    sender_nwk=sender.nwk,
                    profile=profile,
                    cluster=cluster,
                    src_ep=src_ep,
                    dst_ep=dst_ep,
                    message=message,
                    direction="RX"
                )
        except Exception as e:
            logger.debug(f"Debug capture error: {e}")

        # 2. STATS & LOGGING
        try:
            packet_stats.record_rx(ieee, size=len(message) if message else 0)
            logger.debug(f"[{ieee}] Raw message: profile=0x{profile:04x}, cluster=0x{cluster:04x}, "
                         f"src_ep={src_ep}, dst_ep={dst_ep}, len={len(message)}")
        except Exception:
            pass

        # 2b. UPDATE LAST SEEN for all known devices. Having just sent this,
        # a sleeping device is awake for a moment: send any setting it missed.
        try:
            if ieee in self.devices:
                self.devices[ieee].update_last_seen()
                from modules import mesh_watch, zmm_settings
                mesh_watch.heard(ieee)
                zmm_settings.on_heard(self.devices[ieee])
        except Exception:
            pass

        # 3. FAST PATH (Time-critical)
        try:
            fast_pathed = self.fast_path.process_frame(
                ieee, profile, cluster, src_ep, dst_ep, message
            )
            if fast_pathed:
                logger.debug(f"[{ieee}] Fast-pathed: cluster=0x{cluster:04x}")
        except Exception as e:
            logger.debug(f"[{ieee}] Fast path error: {e}")

        # 4. ZONE LQI CAPTURE
        try:
            zone_mgr = getattr(self, 'zone_manager', None)
            if zone_mgr:
                lqi = getattr(sender, 'lqi', None)
                rssi = getattr(sender, 'rssi', None)

                if lqi is not None:
                    coord_ieee = str(self.app.ieee)
                    if rssi is None:
                        rssi = int(-100 + (lqi / 255) * 70)

                    zone_mgr.record_link_quality(
                        source_ieee=coord_ieee,
                        target_ieee=ieee,
                        rssi=rssi,
                        lqi=lqi
                    )
        except Exception as e:
            logger.debug(f"[{ieee}] Zone LQI capture error: {e}")

        # 5. CONTACT SENSOR FALLBACK
        try:
            if cluster == 0x0006 and ieee in self.devices:
                zdev = self.devices[ieee]
                if hasattr(zdev, 'capabilities') and zdev.capabilities.has_capability('contact_sensor'):
                    if len(message) >= 7:
                        command_id = message[2]
                        if command_id == 0x0A:  # Report Attributes
                            attr_id = message[3] | (message[4] << 8)
                            if attr_id == 0x0000:  # OnOff attribute
                                value = bool(message[6])
                                is_open = value
                                ep_id = src_ep
                                updates = {
                                    f"contact_{ep_id}": not is_open,
                                    f"is_open_{ep_id}": is_open,
                                    f"is_closed_{ep_id}": not is_open,
                                    f"state_{ep_id}": "OPEN" if is_open else "CLOSED",
                                }
                                if ep_id == 1:
                                    updates.update({
                                        "contact": not is_open,
                                        "is_open": is_open,
                                        "is_closed": not is_open,
                                        "state": "OPEN" if is_open else "CLOSED",
                                    })
                                zdev.update_state(updates, endpoint_id=ep_id)
                                zdev.last_seen = int(time.time() * 1000)
                                logger.info(f"[{ieee}] Contact sensor: {'OPEN' if is_open else 'CLOSED'}")
        except Exception as e:
            logger.debug(f"[{ieee}] Contact sensor fallback error: {e}")

        # 6. GENERIC REPORT ATTRIBUTES DISPATCHER
        try:
            if ieee in self.devices and message and len(message) >= 7:
                frame_control = message[0]
                is_global = (frame_control & 0x03) == 0x00
                mfg_specific = bool(frame_control & 0x04)
                hdr_len = 5 if mfg_specific else 3   # FC + [mfg(2)] + TSN + cmd
                command_id = message[4] if mfg_specific else message[2]

                if is_global and command_id == 0x0A:  # Report Attributes
                    zdev = self.devices[ieee]

                    # Find handler for this cluster + endpoint
                    handler = zdev.handlers.get((src_ep, cluster))
                    if not handler:
                        handler = zdev.handlers.get(cluster)

                    if handler:
                        idx = hdr_len
                        while idx + 3 <= len(message):
                            attr_id = message[idx] | (message[idx + 1] << 8)
                            data_type = message[idx + 2]
                            idx += 3

                            value, size = self._parse_zcl_value(data_type, message, idx)
                            if size < 0:
                                break
                            idx += size

                            if value is not None:
                                try:
                                    handler.attribute_updated(attr_id, value)
                                except Exception as e:
                                    logger.debug(f"[{ieee}] Handler dispatch 0x{cluster:04x} "
                                                 f"attr 0x{attr_id:04x} error: {e}")

                        # Update last seen
                        zdev.update_last_seen()
        except Exception as e:
            logger.debug(f"[{ieee}] Generic dispatch error: {e}")


    @staticmethod
    def _parse_zcl_value(data_type, message, idx):
        """
        Parse a ZCL typed value from raw bytes.
        Returns (value, size) or (None, -1) on error.
        """
        try:
            remaining = len(message) - idx

            # Boolean (0x10)
            if data_type == 0x10:
                if remaining < 1:
                    return None, -1
                return bool(message[idx]), 1

            # Bitmap8 (0x18), Uint8 (0x20), Enum8 (0x30)
            if data_type in (0x18, 0x20, 0x30):
                if remaining < 1:
                    return None, -1
                return message[idx], 1

            # Bitmap16 (0x19), Uint16 (0x21), Enum16 (0x31)
            if data_type in (0x19, 0x21, 0x31):
                if remaining < 2:
                    return None, -1
                return int.from_bytes(message[idx:idx + 2], 'little'), 2

            # Uint24 (0x22)
            if data_type == 0x22:
                if remaining < 3:
                    return None, -1
                return int.from_bytes(message[idx:idx + 3], 'little'), 3

            # Uint32 (0x23), Bitmap32 (0x1B)
            if data_type in (0x23, 0x1B):
                if remaining < 4:
                    return None, -1
                return int.from_bytes(message[idx:idx + 4], 'little'), 4

            # Int8 (0x28)
            if data_type == 0x28:
                if remaining < 1:
                    return None, -1
                return int.from_bytes(message[idx:idx + 1], 'little', signed=True), 1

            # Int16 (0x29)
            if data_type == 0x29:
                if remaining < 2:
                    return None, -1
                return int.from_bytes(message[idx:idx + 2], 'little', signed=True), 2

            # Int32 (0x2B)
            if data_type == 0x2B:
                if remaining < 4:
                    return None, -1
                return int.from_bytes(message[idx:idx + 4], 'little', signed=True), 4

            # Bitmap24 (0x1A), Uint24 (0x22)
            if data_type == 0x1A:
                if remaining < 3:
                    return None, -1
                return int.from_bytes(message[idx:idx + 3], 'little'), 3

            # Octet string (0x41), Character string (0x42)
            if data_type in (0x41, 0x42):
                if remaining < 1:
                    return None, -1
                str_len = message[idx]
                if remaining < 1 + str_len:
                    return None, -1
                raw = message[idx + 1:idx + 1 + str_len]
                if data_type == 0x42:
                    return raw.decode('utf-8', errors='replace'), 1 + str_len
                return raw, 1 + str_len

            # Unknown type — skip
            return None, -1

        except Exception:
            return None, -1

    # DEVICE OPERATIONS

    async def announce_device(self, ieee: str):
        """Publish HA Discovery configs for a device."""
        if not self.mqtt or ieee not in self.devices:
            return

        try:
            zdev = self.devices[ieee]

            if zdev.is_coordinator:
                # Once per run: it was announced like a device, and its cluster
                # handlers left IAS/on-off keys in its state.
                if not getattr(self, '_coordinator_purged', False):
                    self._coordinator_purged = True
                    meta = {k: v for k, v in zdev.state.items() if k in COORDINATOR_STATE_KEYS}
                    zdev.state.clear()
                    zdev.state.update(meta)
                    self.state_cache[ieee] = dict(meta)
                    self._cache_dirty = True
                    await self.mqtt.purge_discovery(ieee)
                return

            # Restore cached state
            if ieee in self.state_cache:
                zdev.state.update(self.state_cache[ieee])

            configs = zdev.get_device_discovery_configs()
            safe_name = self.get_safe_name(ieee)

            device_info = {
                "ieee": ieee,
                "friendly_name": self.friendly_names.get(ieee, ieee),
                "safe_name": safe_name,
                "model": str(zdev.zigpy_dev.model),
                "manufacturer": str(zdev.zigpy_dev.manufacturer)
            }

            await self.mqtt.publish_discovery(device_info, configs)
            live = {(c['component'], c['object_id']) for c in configs}
            retired = [r for r in zdev.get_retired_discovery_configs()
                       if (r['component'], r['object_id']) not in live]
            if retired:
                await self.mqtt.remove_discovery(ieee, retired)
            logger.info(f"[{ieee}] Published HA discovery")

            # Publish initial state from cache
            try:
                initial_state = zdev.state.copy()
                initial_state['available'] = False
                initial_state['lqi'] = 0
                safe_state = sanitise_device_state(initial_state)

                if 'state' in safe_state and isinstance(safe_state['state'], (int, bool, float)):
                    del safe_state['state']

                if 'state_1' in safe_state and 'state' not in safe_state:
                    safe_state['state'] = safe_state['state_1']
                elif 'state_11' in safe_state and 'state' not in safe_state:
                    safe_state['state'] = safe_state['state_11']

                await self.mqtt.publish(safe_name, json.dumps(safe_state),
                                        ieee=ieee, qos=1, retain=True)
            except Exception as e:
                logger.error(f"[{ieee}] Failed to publish initial state: {e}")

        except Exception as e:
            logger.error(f"[{ieee}] Failed to announce: {e}")

    async def rename_device(self, ieee, name):
        self.friendly_names[ieee] = name
        self._save_json("./data/names.json", self.friendly_names)
        self._rebuild_name_maps()
        if self.mqtt and ieee in self.devices:
            await self.announce_device(ieee)
        return {"success": True}

    async def configure_device(self, ieee, config=None):
        if ieee in self.devices:
            try:
                outcome = await self.devices[ieee].configure(config)
                outcome = outcome if isinstance(outcome, dict) else {}
                # The scheduler is what polls; device_settings alone never did.
                if config and config.get('polling_interval') is not None:
                    self.set_polling_interval(ieee, int(config['polling_interval']))
                failed, queued = outcome.get("failed") or [], outcome.get("queued") or []
                unconfirmed = outcome.get("unconfirmed") or []
                if config:
                    # Merged key by key, so a later save keeps what it doesn't
                    # name; the reporting interval stores itself once taken.
                    from modules.reporting_interval import NAME as REPORTING_MAX
                    existing = self.device_settings.get(ieee, {})
                    existing.update({k: v for k, v in config.items()
                                     if v is not None and k not in ('ieee', 'updates')})
                    taken = {k: v for k, v in (config.get('updates') or {}).items()
                             if k not in failed and k not in queued and k != REPORTING_MAX}
                    if taken:
                        existing.setdefault('updates', {}).update(taken)
                    if existing:
                        self.device_settings[ieee] = existing
                        self._save_json("./data/device_settings.json", self.device_settings)
                # A setting the device did not take is not saved: say which.
                return {"success": True, "failed": failed, "queued": queued, "unconfirmed": unconfirmed,
                        "applied": outcome.get("applied") or {}, "retry": bool(outcome.get("retry")),
                        "waiting": bool(outcome.get("waiting")) or bool(
                            config and queued and not failed and not outcome.get("applied"))}
            except NcpFailure as e:
                logger.error(f"[{ieee}] NCP Failure during configuration: {e}")
                if hasattr(self, 'resilience'):
                    await self.resilience.handle_ncp_failure(e)
                return {"success": False, "error": f"NCP Failure: {e}"}
            except Exception as e:
                return {"success": False, "error": str(e)}
        return {"success": False, "error": "Device not found"}


    async def reconfigure_device(self, ieee, action="reconfigure", extra=None):
        """Reconfigure, observed (docs/device-ops.md). `extra(device)` runs
        after a configure the device answered; one a sleeping device answered
        none of waits for its next wake (zmm_settings) and says so."""
        from modules import device_ops
        from modules.device_profiles_apply import apply_entry_reporting, apply_profile
        device = self.devices.get(ieee)
        if device is None:
            return {"success": False, "error": "Device not found"}

        async def work():
            # As pairing does: the entry's rows first (they need the table's slots).
            await apply_entry_reporting(device)
            done = await self.configure_device(ieee)
            if not done.get("success") or done.get("waiting"):
                return done
            await apply_profile(device, push_reporting=False)
            if extra is not None:
                await extra(device)
            return done

        return await device_ops.run(ieee, action, work, self._emit_sync)

    async def apply_settings(self, ieee, config):
        """A save with device settings, observed like Reconfigure: each write,
        its answer and read-back stream to the modal (docs/device-ops.md)."""
        from modules import device_ops
        if not (config or {}).get("updates"):
            return await self.configure_device(ieee, config)
        out = await device_ops.run(ieee, "apply_settings", lambda: self.configure_device(ieee, config),
                                   self._emit_sync)
        res = out.get("result") if isinstance(out.get("result"), dict) else {}
        return {**out, **res, "success": bool(res.get("success")), "op": {
            k: out.get(k) for k in ("op_id", "verdict", "passed", "failed", "advice", "steps")}}

    async def retry_interview_device(self, ieee: str) -> dict:
        """
        Diagnostic re-interview with progress streaming via interview_status.

        Asks the device afresh for its Node Descriptor, Active Endpoints and
        each endpoint's Simple Descriptor, then diffs the live answers against
        the stored zigpy model. Metering / Electrical Measurement clusters get
        a ZCL attribute discovery plus an uncached read of their scaling and
        headline values, so mis-aligned endpoints or missing multipliers are
        visible in the log. Read-only: the stored model is not changed.
        """
        if ieee not in self.devices:
            return {"success": False, "error": "Device not found"}

        wrapper = self.devices[ieee]
        zdev = wrapper.zigpy_dev
        tracker = self.interview_status
        name = getattr(self, 'friendly_names', {}).get(ieee, ieee)

        STEP_TIMEOUT = 10.0
        steps_succeeded = 0
        steps_failed = 0
        report = {"endpoints": {}, "diff": [], "power": {}}

        def _log(level, msg):
            getattr(logger, level.lower())(f"[{ieee}] re-interview: {msg}")
            self._emit_sync("log", {"level": level, "message": f"[{name}] Re-interview: {msg}",
                                    "ieee": ieee, "device_name": name, "category": "interview"})

        def _hex(ids):
            return "[" + ", ".join(f"0x{c:04X}" for c in sorted(ids)) + "]"

        async def _zdo(step, label, coro):
            nonlocal steps_succeeded, steps_failed
            tracker.record_step(ieee, step)
            try:
                status, _, payload = await asyncio.wait_for(coro, timeout=STEP_TIMEOUT)
                if status != 0:
                    raise RuntimeError(f"status {status!r}")
                steps_succeeded += 1
                return payload
            except asyncio.TimeoutError:
                steps_failed += 1
                _log("WARNING", f"{label} timed out")
            except Exception as e:
                steps_failed += 1
                _log("WARNING", f"{label} failed: {e}")
            finally:
                tracker.emit_for(ieee)
            return None

        _log("INFO", f"starting (nwk=0x{zdev.nwk:04X}, model={zdev.model!r}, "
                     f"manufacturer={zdev.manufacturer!r}, quirk={type(zdev).__name__})")

        # Step 1: Node Descriptor
        node_desc = await _zdo("node_descriptor", "Node Descriptor",
                               zdev.zdo.Node_Desc_req(zdev.nwk))
        if node_desc is not None:
            _log("INFO", f"Node Descriptor: {node_desc}")

        # Step 2: Active Endpoints — diff against the stored model
        stored_eps = {ep for ep in zdev.endpoints if ep != 0}
        live_eps = await _zdo("active_endpoints", "Active Endpoints",
                              zdev.zdo.Active_EP_req(zdev.nwk))
        if live_eps is not None:
            live_eps = {int(ep) for ep in live_eps if ep != 0}
            _log("INFO", f"Active Endpoints: device={sorted(live_eps)} stored={sorted(stored_eps)}")
            for ep in sorted(live_eps - stored_eps):
                report["diff"].append(f"EP{ep} reported by device but missing from stored model")
            for ep in sorted(stored_eps - live_eps):
                report["diff"].append(f"EP{ep} in stored model but not reported by device")
            probe_eps = sorted(live_eps | stored_eps)
        else:
            probe_eps = sorted(stored_eps)

        # Step 3: Simple Descriptor per endpoint — diff clusters
        for ep_id in probe_eps:
            sd = await _zdo(f"simple_descriptor_ep_{ep_id}", f"Simple Desc EP{ep_id}",
                            zdev.zdo.Simple_Desc_req(zdev.nwk, ep_id))
            if sd is None:
                continue
            live_in, live_out = set(sd.input_clusters), set(sd.output_clusters)
            report["endpoints"][ep_id] = {
                "profile": f"0x{sd.profile:04X}", "device_type": f"0x{sd.device_type:04X}",
                "in": _hex(live_in), "out": _hex(live_out),
            }
            _log("INFO", f"EP{ep_id} profile=0x{sd.profile:04X} device_type=0x{sd.device_type:04X} "
                         f"in={_hex(live_in)} out={_hex(live_out)}")
            ep = zdev.endpoints.get(ep_id)
            if ep is None:
                continue
            st_in, st_out = set(ep.in_clusters), set(ep.out_clusters)
            if ep.profile_id is not None and ep.profile_id != sd.profile:
                report["diff"].append(f"EP{ep_id} profile stored=0x{ep.profile_id:04X} live=0x{sd.profile:04X}")
            for label, a, b in (("in", live_in - st_in, st_in - live_in),
                                ("out", live_out - st_out, st_out - live_out)):
                if a:
                    report["diff"].append(f"EP{ep_id} {label} clusters on device, not stored: {_hex(a)}")
                if b:
                    report["diff"].append(f"EP{ep_id} {label} clusters stored (quirk?), not on device: {_hex(b)}")

        for line in report["diff"]:
            _log("WARNING", f"MISMATCH {line}")
        if not report["diff"] and live_eps is not None:
            _log("INFO", "stored endpoints/clusters match what the device reports")

        # Step 4: power clusters — discover supported attributes and read
        # scaling + headline values uncached, per endpoint
        POWER_READS = {
            0x0702: [0x0000, 0x0300, 0x0301, 0x0302, 0x0400],
            0x0B04: [0x0505, 0x0508, 0x050B, 0x0510, 0x0300,
                     0x0600, 0x0601, 0x0602, 0x0603, 0x0604, 0x0605],
        }
        for ep_id in sorted(stored_eps):
            ep = zdev.endpoints[ep_id]
            for cid, attr_ids in POWER_READS.items():
                cluster = ep.in_clusters.get(cid)
                if cluster is None:
                    continue
                key = f"EP{ep_id}:0x{cid:04X}"
                tracker.record_step(ieee, f"power_ep_{ep_id}_0x{cid:04x}")
                entry = report["power"].setdefault(key, {"supported": None, "values": {}, "unsupported": []})

                try:
                    supported, start = [], 0
                    for _ in range(8):
                        rsp = await asyncio.wait_for(
                            cluster.discover_attributes(start, 32), timeout=STEP_TIMEOUT)
                        recs = list(getattr(rsp, "attribute_info", None) or [])
                        supported += [r.attrid for r in recs]
                        if getattr(rsp, "discovery_complete", True) or not recs:
                            break
                        start = recs[-1].attrid + 1
                    entry["supported"] = _hex(supported)
                    _log("INFO", f"{key} ({cluster.name}) supports {entry['supported']}")
                except Exception as e:
                    _log("WARNING", f"{key} attribute discovery failed: {e!r}")

                for i in range(0, len(attr_ids), 4):
                    chunk = attr_ids[i:i + 4]
                    try:
                        ok, fail = await asyncio.wait_for(
                            cluster.read_attributes(chunk, allow_cache=False), timeout=STEP_TIMEOUT)
                    except Exception as e:
                        _log("WARNING", f"{key} read {_hex(chunk)} failed: {e!r}")
                        continue
                    for aid, val in ok.items():
                        aid = aid if isinstance(aid, int) else cluster.find_attribute(aid).id
                        attr = cluster.attributes.get(aid)
                        entry["values"][f"0x{aid:04X} {attr.name if attr else ''}".strip()] = repr(val)
                    entry["unsupported"] += [f"0x{a:04X}" if isinstance(a, int) else str(a) for a in fail]
                vals = ", ".join(f"{k}={v}" for k, v in entry["values"].items()) or "none"
                _log("INFO", f"{key} raw values: {vals}")
                if entry["unsupported"]:
                    _log("INFO", f"{key} unsupported: {', '.join(entry['unsupported'])}")
                tracker.emit_for(ieee)

        tracker.record_step(ieee, None)
        tracker.emit_for(ieee)
        _log("INFO", f"done: {steps_succeeded} ZDO steps ok, {steps_failed} failed, "
                     f"{len(report['diff'])} mismatch(es)")

        return {
            "success": steps_failed == 0,
            "steps_succeeded": steps_succeeded,
            "steps_failed": steps_failed,
            "is_initialized": zdev.is_initialized,
            "report": report,
        }

    async def probe_device(self, ieee: str, listen_s: int = 60) -> dict:
        """
        Start a full read-only probe (modules/device_probe.py) in the
        background. Progress streams to the log; the JSON report is saved
        under data/probes/.
        """
        from modules.device_probe import DeviceProbe

        if ieee not in self.devices:
            return {"success": False, "error": "Device not found"}
        if not hasattr(self, "_probe_taps"):
            self._probe_taps = {}
        if ieee in self._probe_taps:
            return {"success": False, "error": "A probe is already running for this device"}

        name = getattr(self, 'friendly_names', {}).get(ieee, ieee)

        def emit(level, msg):
            self._emit_sync("log", {"level": level, "message": f"[{name}] Probe: {msg}",
                                    "ieee": ieee, "device_name": name, "category": "probe"})

        probe = DeviceProbe(self, ieee, listen_s=listen_s, emit=emit)
        self._probe_taps[ieee] = probe.tap

        # Mirror the probe into Packet Debug; restore its prior state after.
        debugger = get_debugger()
        dbg_was_enabled = bool(debugger and debugger.enabled)
        if debugger:
            debugger.enabled = True
            if debugger.filter_ieee and debugger.filter_ieee != ieee:
                emit("WARNING", f"Packet Debug is filtered to {debugger.filter_ieee} — "
                                f"probe frames won't appear there (the probe log still has them)")

        async def _run():
            try:
                await probe.run()
            except Exception as e:
                logger.exception(f"[{ieee}] probe crashed: {e}")
                emit("ERROR", f"crashed: {e!r}")
            finally:
                self._probe_taps.pop(ieee, None)
                if debugger and not dbg_was_enabled:
                    debugger.enabled = False

        asyncio.create_task(_run())
        return {"success": True, "message": f"Probe started (listen window {probe.listen_s}s)"}

    async def interview_device(self, ieee):
        if ieee in self.devices:
            try:
                await self.devices[ieee].interview()
                return {"success": True}
            except NcpFailure as e:
                logger.error(f"[{ieee}] NCP Failure during interview: {e}")
                if hasattr(self, 'resilience'):
                    await self.resilience.handle_ncp_failure(e)
                return {"success": False, "error": f"NCP Failure: {e}"}
            except Exception as e:
                return {"success": False, "error": str(e)}
        return {"success": False, "error": "Device not found"}

    async def poll_device(self, ieee, seq=None):
        if ieee in self.devices:
            try:
                device = self.devices[ieee]
                results = await device.poll() or {}
                poll_success = results.pop('__poll_success', True)
                friendly_name = self.friendly_names.get(ieee, ieee)

                if poll_success:
                    message = f"Manual poll for {friendly_name} successful."
                    self._emit_sync("poll_result", {"ieee": ieee, "success": True, "message": message, "attributes": results, "seq": seq})
                    return {"success": True, "message": "Poll successful"}
                else:
                    message = f"Manual poll for {friendly_name} completed with partial failures."
                    self._emit_sync("poll_result", {"ieee": ieee, "success": False,
                                                    "message": message, "error_type": "PartialFailure", "attributes": results, "seq": seq})
                    return {"success": True, "message": "Poll completed with partial failures."}

            except NcpFailure as e:
                logger.error(f"[{ieee}] NCP Failure during poll: {e}")
                if hasattr(self, 'resilience'):
                    await self.resilience.handle_ncp_failure(e)
                return {"success": False, "error": f"NCP Failure: {e}"}
            except Exception as e:
                logger.error(f"[{ieee}] Manual poll failed: {e}", exc_info=True)
                return {"success": False, "error": str(e)}
        return {"success": False, "error": "Device not found"}

    async def remove_device(self, ieee: str, force: bool = False):
        """Remove a device from the network and cleanup."""
        ieee = str(ieee).lower()

        try:
            # 1. Get the zigpy device object
            z_ieee = zigpy.types.EUI64.convert(ieee)
            zdev = None

            if z_ieee in self.app.devices:
                zdev = self.app.devices[z_ieee]

            # 2. Try graceful leave if device is known
            if not force and zdev:
                logger.info(f"[{ieee}] Sending Leave Request...")
                try:
                    async with asyncio.timeout(5.0):
                        await zdev.zdo.leave()
                except (asyncio.TimeoutError, Exception) as e:
                    logger.warning(f"[{ieee}] Leave request failed/timed out: {e}")

            # 3. Force remove from zigpy (Database)
            if zdev:
                await self.app.remove(z_ieee)
                logger.info(f"[{ieee}] Removed from zigpy application")

            # 3.5. Force database cleanup if requested
            if force:
                await asyncio.to_thread(self._force_clean_database, ieee)

            # 4. Remove MQTT discovery BEFORE deleting device wrapper
            if self.mqtt and ieee in self.devices:
                try:
                    configs = self.devices[ieee].get_device_discovery_configs()
                    await self.mqtt.remove_discovery(ieee, configs)
                except Exception as e:
                    logger.warning(f"[{ieee}] MQTT discovery removal failed: {e}")

            # 5. Cleanup local state (In-Memory)
            if ieee in self.devices:
                del self.devices[ieee]

            try:
                self.interview_status.on_device_removed(ieee)
            except Exception:
                pass

            # 6. Cleanup persistent JSON files
            if ieee in self.friendly_names:
                del self.friendly_names[ieee]
                self._save_json("./data/names.json", self.friendly_names)

            if ieee in self.device_settings:
                del self.device_settings[ieee]
                self._save_json("./data/device_settings.json", self.device_settings)

            # 7. Remove automation rules where this device is source or target
            if hasattr(self, 'automation'):
                for rule in list(self.automation.rules):
                    if rule.get("source_ieee") == ieee or rule.get("target_ieee") == ieee:
                        self.automation.delete_rule(rule["id"])
                    elif ieee in self.automation.rule_sources(rule):
                        # One of several trigger devices: the rest of the rule
                        # is still the user's work, so park it rather than
                        # delete it, and say why.
                        self.automation._disable_broken_rule(
                            rule["id"], f"its trigger device {ieee} was removed")

            # 8. Polling config
            if ieee in self.polling_config:
                del self.polling_config[ieee]
                self._save_json("./data/polling_config.json", self.polling_config)

            # 9. Remove from state cache
            if ieee in self.state_cache:
                del self.state_cache[ieee]
                self._save_state_cache()

            self.polling_scheduler.disable_for_device(ieee)
            self._rebuild_name_maps()

            # 10. Notify frontend
            self._emit_sync("device_left", {"ieee": ieee})
            self._emit_sync("log", {"level": "WARNING", "message": f"Device Removed: {ieee}", "ieee": ieee})

            return {"success": True}

        except NcpFailure as e:
            logger.error(f"[{ieee}] NCP Failure during device removal: {e}")
            if hasattr(self, 'resilience'):
                await self.resilience.handle_ncp_failure(e)
            return {"success": False, "error": f"NCP Failure: {e}"}
        except Exception as e:
            logger.error(f"Remove failed: {e}")
            return {"success": False, "error": str(e)}

    async def read_attribute(self, ieee, ep_id, cluster_id, attr_name):
        """Read a specific attribute from a device."""
        if ieee not in self.devices:
            return {"success": False, "error": "Device not found"}
        try:
            device = self.devices[ieee]
            zigpy_dev = device.zigpy_dev
            if ep_id not in zigpy_dev.endpoints:
                return {"success": False, "error": f"Endpoint {ep_id} not found"}

            ep = zigpy_dev.endpoints[ep_id]
            if cluster_id not in ep.in_clusters:
                return {"success": False, "error": f"Cluster 0x{cluster_id:04x} not found"}

            cluster = ep.in_clusters[cluster_id]
            attr_id = int(attr_name) if attr_name.isdigit() else attr_name
            result = await cluster.read_attributes([attr_id])

            success_attrs = result[0] if result else {}
            safe_result = prepare_for_json(success_attrs)
            return {"success": True, "attributes": safe_result}
        except Exception as e:
            return {"success": False, "error": str(e)}

    async def discover_cluster_attributes(self, ieee, endpoint_id, cluster_id):
        """List a cluster's attributes with access flags and current values.

        Read-only: access comes from extended discovery, never from writing a
        value back. Manufacturer clusters are also discovered under the
        device's manufacturer code. Reads go by id in chunks, under one
        deadline, so a silent device costs seconds, not minutes."""
        from handlers.base import ACL_READ, ACL_REPORT, ACL_WRITE, discover_attribute_info
        from modules.zcl_decode import type_name

        if ieee not in self.devices:
            return {"success": False, "error": "Device not found"}

        try:
            zigpy_dev = self.devices[ieee].zigpy_dev
            ep = zigpy_dev.endpoints.get(endpoint_id)
            if not ep:
                return {"success": False, "error": f"Endpoint {endpoint_id} not found"}

            cluster = ep.in_clusters.get(cluster_id) or ep.out_clusters.get(cluster_id)
            if not cluster:
                return {"success": False, "error": f"Cluster 0x{cluster_id:04X} not found"}

            info = await discover_attribute_info(cluster) or {}
            mfr = None
            mfr_ids: set = set()
            if cluster_id >= 0xFC00:
                mfr = getattr(getattr(zigpy_dev, "node_desc", None), "manufacturer_code", None)
                if mfr:
                    m_info = await discover_attribute_info(cluster, manufacturer=mfr) or {}
                    mfr_ids = {a for a in m_info if a not in info}
                    info.update({a: m_info[a] for a in mfr_ids})

            # Device answers neither discovery form: offer zigpy's schema, and
            # keep only what the device then answers.
            from_schema = not info
            if from_schema:
                info = {a: {"type": None, "acl": None} for a in cluster.attributes}

            values: Dict[int, Any] = {}
            deadline = time.monotonic() + DISCOVERY_READ_BUDGET
            for group, code in ((sorted(a for a in info if a not in mfr_ids), None),
                                (sorted(mfr_ids), mfr)):
                for i in range(0, len(group), DISCOVERY_READ_CHUNK):
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    try:
                        async with asyncio.timeout(min(5.0, left)):
                            rsp = await cluster.read_attributes_raw(
                                group[i:i + DISCOVERY_READ_CHUNK], manufacturer=code)
                    except Exception as e:
                        logger.debug(f"[{ieee}] read 0x{cluster_id:04X} chunk failed: {e}")
                        continue
                    for rec in getattr(rsp, "status_records", None) or []:
                        if int(rec.status) == 0 and rec.value is not None:
                            values[int(rec.attrid)] = rec.value.value

            attributes = []
            for attr_id in sorted(info):
                if from_schema and attr_id not in values:
                    continue
                meta = info[attr_id]
                acl = meta["acl"]
                attr_def = cluster.attributes.get(attr_id)
                name = getattr(attr_def, "name", None) or f"0x{attr_id:04X}"
                if meta["type"] is not None:
                    attr_type = type_name(meta["type"])
                else:
                    attr_type = getattr(getattr(attr_def, "type", None), "__name__", "")

                value = values.get(attr_id)
                safe_value = None
                if value is not None:
                    try:
                        safe_value = prepare_for_json(value)
                    except Exception:
                        safe_value = str(value)

                attributes.append({
                    "id": f"0x{attr_id:04X}",
                    "id_int": attr_id,
                    "name": name,
                    "type": attr_type,
                    "readable": attr_id in values if acl is None else bool(acl & ACL_READ),
                    "writable": None if acl is None else bool(acl & ACL_WRITE),
                    "reportable": None if acl is None else bool(acl & ACL_REPORT),
                    "manufacturer_code": f"0x{mfr:04X}" if attr_id in mfr_ids else None,
                    "value": safe_value,
                })

            # Persist to cache so future views can skip the live discovery
            try:
                from modules.zigbee_cache import record_attribute_metadata
                std = [a for a in attributes if a["id_int"] not in mfr_ids]
                own = [a for a in attributes if a["id_int"] in mfr_ids]
                from modules.zigbee_cache import keep_only_attributes
                keep_only_attributes(ieee, endpoint_id, cluster_id,
                                     [a["id_int"] for a in attributes])
                record_attribute_metadata(ieee, endpoint_id, cluster_id, std)
                if own:
                    record_attribute_metadata(ieee, endpoint_id, cluster_id, own,
                                              manufacturer_code=mfr)
            except Exception as e:
                logger.warning(f"[{ieee}] Attribute cache write failed: {e}")

            return {
                "success": True,
                "cached": False,              # live response
                "ieee": ieee,
                "endpoint_id": endpoint_id,
                "cluster_id": f"0x{cluster_id:04X}",
                "attributes": attributes,
            }

        except Exception as e:
            logger.error(f"[{ieee}] Attribute discovery failed: {e}")
            return {"success": False, "error": str(e)}

    async def get_device_config(self, ieee):
        """
        Retrieve complete device configuration:
        - Device identification (manufacturer, model, NWK, power source)
        - Node descriptor
        - Endpoints, clusters, attribute values
        - ZDO binding table
        - ZDO neighbor table (routers only)
        """
        if ieee not in self.devices:
            return {"success": False, "error": "Device not found"}

        zdev = self.devices[ieee]
        zigpy_dev = zdev.zigpy_dev

        config = {
            "ieee": ieee,
            "nwk": f"0x{zigpy_dev.nwk:04X}" if zigpy_dev.nwk else None,
            "manufacturer": str(zigpy_dev.manufacturer or ""),
            "model": str(zigpy_dev.model or ""),
            "quirk": quirk_name_of(zigpy_dev),
            "is_initialized": zigpy_dev.is_initialized,
            "lqi": getattr(zigpy_dev, 'lqi', None),
            "rssi": getattr(zigpy_dev, 'rssi', None),
            "last_seen": getattr(zigpy_dev, 'last_seen', None),
            "node_descriptor": None,
            "endpoints": [],
            "bindings": None,       # stays None unless the device's table was read
            "neighbors": [],
            "state": dict(zdev.state) if hasattr(zdev, 'state') else {},
            "device_settings": self.device_settings.get(ieee, {}),
        }

        # Node descriptor
        if zigpy_dev.node_desc:
            nd = zigpy_dev.node_desc
            config["node_descriptor"] = {
                "logical_type": str(nd.logical_type).split('.')[-1] if nd.logical_type else None,
                "manufacturer_code": nd.manufacturer_code,
                "maximum_buffer_size": nd.maximum_buffer_size,
                "maximum_incoming_transfer_size": nd.maximum_incoming_transfer_size,
                "maximum_outgoing_transfer_size": nd.maximum_outgoing_transfer_size,
                "mac_capability_flags": int(nd.mac_capability_flags) if nd.mac_capability_flags else 0,
                "is_mains_powered": getattr(nd, 'is_mains_powered', None),
                "is_router": getattr(nd, 'is_router', None),
                "is_end_device": getattr(nd, 'is_end_device', None),
                "is_receiver_on_when_idle": getattr(nd, 'is_receiver_on_when_idle', None),
            }

        # Endpoints with clusters and attribute values
        for ep_id, ep in zigpy_dev.endpoints.items():
            if ep_id == 0:
                continue

            ep_data = {
                "endpoint_id": ep_id,
                "profile": getattr(ep, 'profile_id', None),
                "device_type": getattr(ep, 'device_type', None),
                "input_clusters": [],
                "output_clusters": [],
            }

            for cluster_id, cluster in (ep.in_clusters or {}).items():
                cluster_info = {
                    "id": f"0x{cluster_id:04X}",
                    "id_int": cluster_id,
                    "name": cluster.name if hasattr(cluster, 'name') else None,
                    "attributes": {},
                }

                # Get cached attribute values (no network I/O — use what we already have)
                try:
                    from modules.vendor_cache import cluster_cache
                    for attr_id, mfr, val in cluster_cache(cluster):
                        attr_def = (getattr(cluster, 'attributes', None) or {}).get(attr_id)
                        try:
                            safe_val = prepare_for_json({0: val})[0]
                        except Exception:
                            safe_val = str(val)
                        key = f"0x{attr_id:04X}" + (f"@0x{mfr:04X}" if mfr else "")
                        cluster_info["attributes"][key] = {
                            "name": getattr(attr_def, 'name', None),
                            "value": safe_val,
                        }
                except Exception as e:
                    cluster_info["attributes_error"] = str(e)

                ep_data["input_clusters"].append(cluster_info)

            for cluster_id, cluster in (ep.out_clusters or {}).items():
                ep_data["output_clusters"].append({
                    "id": f"0x{cluster_id:04X}",
                    "id_int": cluster_id,
                    "name": cluster.name if hasattr(cluster, 'name') else None,
                })

            config["endpoints"].append(ep_data)

        # ZDO binding table
        try:
            async with asyncio.timeout(5.0):
                result = await zigpy_dev.zdo.Mgmt_Bind_req(0)
            status = result[0] if result else None
            binding_list = result[2] if result and len(result) >= 3 else None
            if status is None or int(status) != 0 or binding_list is None:
                config["bindings_error"] = f"not read: the device answered {status!r}"
            else:
                config["bindings"] = []
                for b in binding_list or []:
                    try:
                        config["bindings"].append({
                            "src_ieee": str(b.SrcAddress) if hasattr(b, 'SrcAddress') else None,
                            "src_endpoint": getattr(b, 'SrcEndpoint', None),
                            "cluster": f"0x{b.ClusterId:04X}" if hasattr(b, 'ClusterId') else None,
                            "dst_ieee": str(b.DstAddress) if hasattr(b, 'DstAddress') else None,
                            "dst_endpoint": getattr(b, 'DstEndpoint', None),
                        })
                    except Exception:
                        pass
        except asyncio.TimeoutError:
            config["bindings_error"] = "Timeout"
        except Exception as e:
            config["bindings_error"] = str(e)

        # ZDO neighbor table (routers only)
        try:
            if config.get("node_descriptor", {}).get("is_router"):
                async with asyncio.timeout(5.0):
                    result = await zigpy_dev.zdo.Mgmt_Lqi_req(0)
                if result and len(result) >= 3:
                    status, _, neighbor_list = result[0], result[1], result[2]
                    for n in neighbor_list or []:
                        try:
                            config["neighbors"].append({
                                "ieee": str(n.IEEEAddr) if hasattr(n, 'IEEEAddr') else None,
                                "nwk": f"0x{n.NWKAddr:04X}" if hasattr(n, 'NWKAddr') else None,
                                "device_type": getattr(n, 'DeviceType', None),
                                "rx_on_when_idle": getattr(n, 'RxOnWhenIdle', None),
                                "relationship": str(getattr(n, 'Relationship', '')),
                                "depth": getattr(n, 'Depth', None),
                                "lqi": getattr(n, 'LQI', None),
                            })
                        except Exception:
                            pass
        except asyncio.TimeoutError:
            config["neighbors_error"] = "Timeout"
        except Exception as e:
            config["neighbors_error"] = str(e)

        # Serialize everything safely for JSON
        try:
            config = prepare_for_json(config)
        except Exception:
            pass

        return {"success": True, "config": config}

    async def bind_devices(self, source_ieee, target_ieee, cluster_id):
        """Bind a source device to a target device."""
        if source_ieee not in self.devices or target_ieee not in self.devices:
            return {"success": False, "error": "Device not found"}

        try:
            src_zdev = self.devices[source_ieee].zigpy_dev
            dst_zdev = self.devices[target_ieee].zigpy_dev

            src_prefs = self.devices[source_ieee].get_binding_preferences()
            dst_prefs = self.devices[target_ieee].get_binding_preferences()

            # Find source endpoint
            src_ep = None
            preferred_src_ep = src_prefs.get('source_endpoints', {}).get(cluster_id)
            if preferred_src_ep and preferred_src_ep in src_zdev.endpoints:
                ep = src_zdev.endpoints[preferred_src_ep]
                if cluster_id in ep.out_clusters:
                    src_ep = ep

            if not src_ep:
                for ep_id, ep in sorted(src_zdev.endpoints.items()):
                    if ep_id == 0:
                        continue
                    if cluster_id in ep.out_clusters:
                        src_ep = ep
                        break

            if not src_ep:
                return {"success": False, "error": f"Source has no output cluster 0x{cluster_id:04x}"}

            # Find target endpoint
            dst_ep = None
            preferred_dst_ep = dst_prefs.get('target_endpoints', {}).get(cluster_id)
            if preferred_dst_ep and preferred_dst_ep in dst_zdev.endpoints:
                ep = dst_zdev.endpoints[preferred_dst_ep]
                if cluster_id in ep.in_clusters:
                    dst_ep = ep

            if not dst_ep:
                for ep_id, ep in sorted(dst_zdev.endpoints.items()):
                    if ep_id == 0:
                        continue
                    if cluster_id in ep.in_clusters:
                        dst_ep = ep
                        break

            if not dst_ep:
                valid_eps = [ep for ep_id, ep in dst_zdev.endpoints.items() if ep_id != 0]
                if valid_eps:
                    dst_ep = valid_eps[0]
                else:
                    return {"success": False, "error": "Target has no valid endpoints"}

            dst_addr = zdo_types.MultiAddress()
            dst_addr.addrmode = 3
            dst_addr.ieee = dst_zdev.ieee
            dst_addr.endpoint = dst_ep.endpoint_id

            async with asyncio.timeout(15.0):
                result = await src_zdev.zdo.Bind_req(
                    src_zdev.ieee, src_ep.endpoint_id, cluster_id, dst_addr
                )

            logger.info(f"Bound {source_ieee} EP{src_ep.endpoint_id} -> "
                        f"{target_ieee} EP{dst_ep.endpoint_id} (0x{cluster_id:04x})")

            return {
                "success": True,
                "source_ep": src_ep.endpoint_id,
                "target_ep": dst_ep.endpoint_id,
                "message": f"Bound EP{src_ep.endpoint_id} -> EP{dst_ep.endpoint_id}"
            }
        except NcpFailure as e:
            logger.error(f"NCP Failure during binding: {e}")
            if hasattr(self, 'resilience'):
                await self.resilience.handle_ncp_failure(e)
            return {"success": False, "error": f"NCP Failure: {e}"}
        except Exception as e:
            logger.error(f"Binding failed: {e}")
            return {"success": False, "error": str(e)}

    # PAIRING

    async def permit_join(self, duration=240, ieee=None):
        logger.info(f"Permit join requested: duration={duration}, target={ieee or 'all'}")

        # CRITICAL FIX: Safe guard against uninitialized app state when calling API
        if not self.app:
            error_msg = "Zigbee network is not yet started or initialized."
            logger.warning(f"permit_join failed: {error_msg}")
            return {"success": False, "error": error_msg}

        # Before anything changes: a request that can't run must not end a rescue.
        if duration and ieee and ieee not in self.devices:
            return {"success": False, "error": "Target device not found"}

        # A rescue window refuses strangers; the device being paired is one.
        from modules import mesh_watch
        mesh_watch.user_permit()

        if duration == 0:
            self.pairing_expiration = 0
            self._permit_join_via = None
            try:
                await self.app.permit(0)
            except Exception as e:
                logger.warning(f"permit(0) failed: {e}", exc_info=True)
            self._emit_sync("pairing_status", {"enabled": False, "remaining": 0})
            return {"success": True, "enabled": False}

        self.pairing_expiration = time.time() + duration

        if ieee:
            self._permit_join_via = ieee
            try:
                zdev = self.devices[ieee].zigpy_dev
                await zdev.zdo.Mgmt_Permit_Joining_req(duration, 1)
                self._emit_sync("pairing_status", {"enabled": True, "remaining": duration})
                return {"success": True, "duration": duration, "target": ieee}
            except Exception as e:
                # Add verbose logging instead of silently swallowing the error!
                logger.error(f"permit_join for targeted IEEE {ieee} failed: {e}", exc_info=True)
                self.pairing_expiration = 0
                return {"success": False, "error": str(e)}
        else:
            self._permit_join_via = None
            try:
                await self.app.permit(duration)
                self._emit_sync("pairing_status", {"enabled": True, "remaining": duration})
                return {"success": True, "duration": duration, "target": "all"}
            except Exception as e:
                # Add verbose logging instead of silently swallowing the error!
                logger.error(f"permit_join for all devices failed: {e}", exc_info=True)
                self.pairing_expiration = 0
                return {"success": False, "error": str(e)}

    def set_switched(self, ieee: str, on: bool) -> Dict[str, Any]:
        """Mark a router as on a switched supply (mesh-health.md §5), and keep it."""
        from modules import mesh_watch
        watch = mesh_watch.get_watch()
        if watch is None:
            return {"success": False, "error": "Zigbee network is not yet started or initialized."}
        result = watch.set_switched(ieee, on)
        if result["success"]:
            self._save_json("./data/device_settings.json", self.device_settings)
            result["mesh"] = watch.device_view(ieee)
        return result

    def get_pairing_status(self):
        now = time.time()
        if self.pairing_expiration > now:
            remaining = int(self.pairing_expiration - now)
            return {"enabled": True, "remaining": remaining}
        return {"enabled": False, "remaining": 0}

    # TOUCHLINK

    async def touchlink_scan(self, channel: int = None):
        if not self._touchlink:
            self._touchlink = await create_touchlink_manager(self.app)
        return await self._touchlink.scan(channel)

    async def touchlink_identify(self, channel=None, target_ieee=None):
        if not self._touchlink:
            self._touchlink = await create_touchlink_manager(self.app)
        return await self._touchlink.identify(channel=channel, target_ieee=target_ieee)

    async def touchlink_factory_reset(self, channel=None, target_ieee=None):
        if not self._touchlink:
            self._touchlink = await create_touchlink_manager(self.app)
        return await self._touchlink.factory_reset(channel=channel, target_ieee=target_ieee)

    # DEVICE LIST

    async def get_device_list_async(self):
        """get_device_list with its one table read, device_facts, done in a worker
        thread: seconds on a cold cache, which on the loop stalls every request."""
        from modules.zigbee_cache import read_facts_table
        facts = await asyncio.to_thread(read_facts_table)
        return self.get_device_list(facts=facts)

    def get_device_list(self, facts=None):
        """Get list of all devices with their current state - JSON-safe.
        `facts`, from read_facts_table, spares the loop the table read."""
        from modules import mesh_watch
        from modules.zigbee_cache import facts_snapshot, get_facts
        # Runs on the event loop, so a slow build stalls every request: time it
        # by section and by device, and say so only when it is slow.
        spent: Dict[str, float] = {}
        per_device: Dict[str, float] = {}

        def timed(section, fn):
            t0 = time.perf_counter()
            try:
                return fn()
            finally:
                spent[section] = spent.get(section, 0.0) + time.perf_counter() - t0

        started = time.perf_counter()
        # Each device's settings re-read its facts; one table read serves them all.
        with facts_snapshot(facts):
            if facts is None:
                timed("facts_table", lambda: get_facts(""))
            res = []
            for ieee, zdev in self.devices.items():
                dev_started = time.perf_counter()
                try:
                    d = zdev.zigpy_dev
                    caps = timed("capability_list", lambda: sorted(list(zdev.capabilities.get_capabilities())) if hasattr(zdev, 'capabilities') else [])

                    # Build endpoint info
                    ep_started = time.perf_counter()
                    endpoints = []
                    for ep_id, ep in d.endpoints.items():
                        if ep_id == 0:
                            continue

                        component_type = None
                        handler_key = (ep_id, 0x0006)
                        if handler_key in zdev.handlers:
                            h = zdev.handlers[handler_key]
                            if hasattr(h, 'get_component_type'):
                                component_type = h.get_component_type()

                        function = device_endpoint_function(zdev, ep)
                        endpoints.append({
                            "id": ep_id,
                            # What the EP is for: light, switch, thermostat, cover,
                            # lock, or null. component_type is the light/switch half.
                            "function": function.kind if function else None,
                            "device_type": hex(ep.device_type) if ep.device_type else "0x0000",
                            "profile_id": hex(ep.profile_id) if ep.profile_id else "0x0000",
                            "profile": hex(ep.profile_id) if ep.profile_id else "0x0000",
                            "inputs": [{"id": c.cluster_id, "name": c.name} for c in ep.in_clusters.values()],
                            "outputs": [{"id": c.cluster_id, "name": c.name} for c in ep.out_clusters.values()],
                            "component_type": component_type
                        })
                    spent["endpoints"] = spent.get("endpoints", 0.0) + time.perf_counter() - ep_started

                    res.append({
                        "ieee": ieee,
                        "nwk": hex(d.nwk),
                        # What the device is, decided once (modules/device_class.py).
                        "device_class": timed("device_class", lambda: device_class.describe(zdev)),
                        "friendly_name": self.friendly_names.get(ieee, ieee),
                        "model": str(d.model) if d.model else "Unknown",
                        "manufacturer": str(d.manufacturer) if d.manufacturer else "Unknown",
                        "lqi": getattr(d, 'lqi', 0) or 0,
                        "rssi": getattr(d, 'rssi', None),
                        "last_seen_ts": zdev.last_seen,
                        "state": zdev.state,
                        "type": timed("role", zdev.get_role),
                        "quirk": timed("quirk", lambda: quirk_name_of(d)),
                        "capabilities": endpoints,
                        "capability_list": caps,
                        "settings": self.device_settings.get(ieee, {}),
                        "mesh": timed("mesh", lambda: mesh_watch.device_view(ieee)),
                        "available": timed("available", zdev.is_available),
                        "config_schema": timed("config_schema", lambda: zdev.get_device_config_schema() if hasattr(zdev, 'get_device_config_schema') else []),
                        # Raw keys its entry names: shown under their name, not twice.
                        "named_raw_keys": timed("named_raw_keys", lambda: _named_raw_keys(zdev)),
                        # Occupancy readings its entry names, one tile each (radar and PIR apart).
                        "occupancy_readings": timed("occupancy_readings", lambda: _occupancy_readings(zdev)),
                        # Which valve controls the Control tab may draw: asked of
                        # the device, never inferred from who made it.
                        "valve_settings": timed("valve_settings", lambda: [
                            n for n in VALVE_CONTROL_SETTINGS
                            if hasattr(zdev, 'supports_setting') and zdev.supports_setting(n)]),
                        "polling_interval": self.polling_scheduler._intervals.get(ieee, 0)
                    })

                except Exception as e:
                    logger.error(f"[{ieee}] Failed to build device info: {e}")
                per_device[ieee] = time.perf_counter() - dev_started

        out = timed("prepare_for_json", lambda: prepare_for_json(res))
        total = time.perf_counter() - started
        if total > DEVICE_LIST_SLOW_S:
            sections = ", ".join(f"{k}={v * 1000:.0f}ms" for k, v in sorted(spent.items(), key=lambda kv: -kv[1]))
            slowest = ", ".join(f"{i}={v * 1000:.0f}ms" for i, v in sorted(per_device.items(), key=lambda kv: -kv[1])[:5])
            logger.warning(f"Device list took {total * 1000:.0f}ms for {len(res)} devices: "
                           f"{sections}; slowest devices: {slowest}")
        return out

    def get_join_history(self):
        return self.join_history

    # POLLING CONFIG API

    def set_polling_interval(self, ieee: str, interval: int):
        self.polling_config[ieee] = interval
        self._save_json("./data/polling_config.json", self.polling_config)
        self.polling_scheduler.set_interval(ieee, interval)
        return {"success": True, "ieee": ieee, "interval": interval}

    def get_polling_interval(self, ieee: str):
        return self.polling_scheduler._intervals.get(ieee, 0)

    def get_all_polling_intervals(self) -> Dict[str, int]:
        return dict(self.polling_scheduler._intervals)


def _occupancy_readings(zdev) -> list:
    try:
        from modules.device_profiles_apply import occupancy_readings
        return occupancy_readings(zdev)
    except Exception as e:
        logger.debug(f"[{getattr(zdev, 'ieee', '?')}] occupancy readings unavailable: {e}")
        return []


def _named_raw_keys(zdev) -> list:
    try:
        from modules.device_profiles_apply import named_raw_keys
        return named_raw_keys(zdev)
    except Exception as e:
        logger.debug(f"[{getattr(zdev, 'ieee', '?')}] named raw keys unavailable: {e}")
        return []

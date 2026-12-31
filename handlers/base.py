"""
Enhanced Base Cluster Handler with Debug Instrumentation
Compatible with zigpy's listener system, now with comprehensive debugging.
"""
import logging
import asyncio
from typing import Dict, Any, Optional, TYPE_CHECKING, List
import traceback

if TYPE_CHECKING:
    from zigpy.zcl import Cluster

# Import the debugger
try:
    from zigbee_debug import get_debugger, CLUSTER_NAMES
except ImportError:
    # Fallback if debugger not available
    def get_debugger():
        return None
    CLUSTER_NAMES = {}


from modules import device_ops
from modules.packet_stats import packet_stats

logger = logging.getLogger("handlers.base")

# Registry to map Cluster IDs to Handler Classes
HANDLER_REGISTRY: Dict[int, type] = {}


# Extended discovery's access bitmap (ZCL 2.5.19)
ACL_READ, ACL_WRITE, ACL_REPORT = 0x01, 0x02, 0x04


async def discover_attribute_info(cluster, manufacturer: Optional[int] = None,
                                  timeout: float = 6.0) -> Optional[Dict[int, Dict]]:
    """{attr_id: {"type": datatype, "acl": bitmap or None}} the device lists,
    paged to completion. Extended discovery first, for the access flags; plain
    discovery when the device lacks it. None when it answers neither form:
    unknown, not empty."""
    for extended in (True, False):
        found: Dict[int, Dict] = {}
        start = 0
        for _ in range(16):
            try:
                async with asyncio.timeout(timeout):
                    if extended:
                        rsp = await cluster.discover_attributes_extended(
                            start, 16, manufacturer=manufacturer)
                    else:
                        rsp = await cluster.discover_attributes(
                            start, 16, manufacturer=manufacturer)
            except Exception as e:
                logger.debug(f"{'Extended' if extended else 'Plain'} discovery on "
                             f"0x{cluster.cluster_id:04X} failed: {e}")
                break
            recs = getattr(rsp, "extended_attr_info" if extended else "attribute_info", None)
            if not recs:
                break
            for r in recs:
                acl = getattr(r, "acl", None) if extended else None
                found[int(r.attrid)] = {"type": int(r.datatype),
                                        "acl": None if acl is None else int(acl)}
            if getattr(rsp, "discovery_complete", True):
                break
            start = int(recs[-1].attrid) + 1
        if found:
            return found
    return None


async def discover_attribute_ids(cluster, manufacturer: Optional[int] = None,
                                 timeout: float = 6.0) -> Optional[set]:
    """Attribute ids the device lists for this cluster; None when unknown."""
    info = await discover_attribute_info(cluster, manufacturer, timeout)
    return set(info) if info else None


def register_handler(cluster_id: int):
    """Decorator to register a cluster handler for a specific cluster ID."""
    def decorator(cls):
        HANDLER_REGISTRY[cluster_id] = cls
        cluster_name = CLUSTER_NAMES.get(cluster_id, f"0x{cluster_id:04X}")
        logger.info(f"📋 Registered handler {cls.__name__} for cluster {cluster_name}")
        return cls
    return decorator


#: ZCL status a device gives a reporting config whose data type it rejects.
INVALID_DATA_TYPE = 0x8D


def reporting_statuses(rsp) -> dict:
    """{attrid: status} from a configure-reporting answer, whatever zigpy gave.

    zigpy 2.x returns {ZCLAttributeDef: Status}; older zigpy a [records] or
    [[records], ...] list, where a lone record without attrid stands for every
    attribute (key None). None or an unreadable answer gives {}."""
    out: dict = {}
    if isinstance(rsp, dict):
        for attr_def, status in rsp.items():
            attrid = getattr(attr_def, "id", attr_def)
            out[int(attrid) if isinstance(attrid, int) else None] = int(status)
        return out
    records = rsp or []
    if records and isinstance(records[0], list):
        records = records[0]
    for rec in records:
        status = getattr(rec, "status", None)
        if status is None:
            continue
        attrid = getattr(rec, "attrid", None)
        out[int(attrid) if attrid is not None else None] = int(status)
    return out



def device_temperature_c(raw: Any) -> Optional[float]:
    """Device temperature in °C. ZCL 0x0002 and Aqara heartbeats send whole
    degrees (±200 range), but some Xiaomi/Aqara models send centidegrees, so
    a reading past 200 is taken as centidegrees (2371 -> 23.71)."""
    if raw is None:
        return None
    value = float(raw)
    return round(value / 100, 2) if abs(value) > 200 else value

class ClusterHandler:
    """
    Base class for handling a specific Zigbee Cluster.
    Implements zigpy's listener interface with full debugging support.
    """
    CLUSTER_ID: Optional[int] = None
    REPORT_CONFIG: list = []

    # Command-driven clusters (e.g. Poll Control) have no reportable attributes,
    # so the configure loop would skip them. Handlers that still need configure()
    # at join time — to bind, write intervals — set this to opt out of that gate.
    ALWAYS_CONFIGURE: bool = False
    # False where configure() sends no reporting rows, so it still runs for a
    # device whose entry owns its reporting (zmm.reporting_only).
    CONFIGURE_SETS_REPORTING: bool = True

    def __init__(self, device, cluster: 'Cluster'):
        self.device = device
        self.cluster = cluster
        self.endpoint = cluster.endpoint
        self.cluster_id = cluster.cluster_id
        self._attr_cache: Dict[int, Any] = {}
        self._listener_registered = False

        cluster_name = CLUSTER_NAMES.get(self.cluster_id, f"0x{self.cluster_id:04X}")

        # Subscribe to zigpy cluster events
        try:
            self.cluster.add_listener(self)
            self._listener_registered = True
            logger.info(
                f"✅ [{self.device.ieee}] EP{self.endpoint.endpoint_id} - "
                f"Listener registered for {cluster_name} ({self.__class__.__name__})"
            )
        except Exception as e:
            logger.error(
                f"❌ [{self.device.ieee}] EP{self.endpoint.endpoint_id} - "
                f"FAILED to register listener for {cluster_name}: {e}"
            )
            traceback.print_exc()

    # UI & CONFIGURATION EXPOSURE

    def get_configuration_options(self) -> List[Dict]:
        """
        Return a list of configuration options this handler supports.
        """
        return []

    # HOME ASSISTANT DISCOVERY
    def get_discovery_configs(self) -> List[Dict]:
        """
        Return list of Home Assistant discovery configurations.
        """
        return []

    # ZIGPY LISTENER INTERFACE

    def attribute_updated(self, attrid: int, value: Any, timestamp: Optional[float] = None):
        packet_stats.record_rx(str(self.device.ieee))

        # feed attribute history cache
        try:
            from modules.zigbee_cache import record_value
            record_value(
                str(self.device.ieee),
                self.endpoint.endpoint_id,
                self.cluster_id,
                attrid,
                value,
            )
        except Exception:
            pass  # never break the handler path

        cluster_name = CLUSTER_NAMES.get(self.cluster_id, f"0x{self.cluster_id:04X}")

        logger.debug( # Changed to DEBUG level to reduce log spam
            f"📡 [{self.device.ieee}] {cluster_name} attribute_updated callback! "
            f"attr=0x{attrid:04X}, value={value}, type={type(value).__name__}"
        )

        # Record in debugger
        debugger = get_debugger()
        if debugger:
            debugger.record_attribute_update(
                ieee=self.device.ieee,
                cluster_id=self.cluster_id,
                endpoint_id=self.endpoint.endpoint_id,
                attr_id=attrid,
                value=value,
                handler_name=self.__class__.__name__
            )

        try:
            # Cache the raw value
            self._attr_cache[attrid] = value

            # Handle wrapped zigpy types
            if hasattr(value, 'value'):
                value = value.value

            # Parse and format the value
            formatted_value = self.parse_value(attrid, value)
            attr_name = self.get_attr_name(attrid)

            logger.debug(
                f"[{self.device.ieee}] Parsed: 0x{attrid:04X} = {value} -> {attr_name}={formatted_value}"
            )

            # Universal signal capture — raw ZCL address layer. Never break
            # the handler path.
            try:
                from modules.signal_inspector import get_signal_inspector, SOURCE_ZCL_ATTR
                get_signal_inspector().record(
                    self.device.ieee, SOURCE_ZCL_ATTR,
                    endpoint=self.endpoint.endpoint_id,
                    cluster=self.cluster_id, item=attrid,
                    name=attr_name, value=formatted_value,
                )
            except Exception:
                pass

            # Update device state, passing endpoint_id for smart duplicate detection
            self.device.update_state(
                {attr_name: formatted_value},
                endpoint_id=self.endpoint.endpoint_id
            )

        except Exception as e:
            logger.error(
                f"❌ [{self.device.ieee}] Error processing attribute 0x{attrid:04X}: {e}"
            )
            traceback.print_exc()
            if debugger:
                debugger.record_error(
                    self.device.ieee,
                    str(e),
                    f"attribute_updated for 0x{attrid:04X}"
                )

    def cluster_command(self, tsn: int, command_id: int, args):
        """
        Called by zigpy when a cluster command is received.
        Override in subclasses for command handling.
        """
        packet_stats.record_rx(str(self.device.ieee))

        cluster_name = CLUSTER_NAMES.get(self.cluster_id, f"0x{self.cluster_id:04X}")

        # Log that we received the callback
        # CRITICAL: Changed to DEBUG level to prevent INFO log spamming
        logger.debug(
            f"📡 [{self.device.ieee}] {cluster_name} cluster_command callback! "
            f"tsn={tsn}, cmd=0x{command_id:02X}, args={args}"
        )

        # Record in debugger
        debugger = get_debugger()
        if debugger:
            debugger.record_cluster_command(
                ieee=self.device.ieee,
                cluster_id=self.cluster_id,
                endpoint_id=self.endpoint.endpoint_id,
                command_id=command_id,
                args=args,
                handler_name=self.__class__.__name__
            )

        # Universal signal capture — cluster commands (button presses, scene
        # recalls, Tuya DP reports, …). Resolve a name from the cluster spec
        # when zigpy knows it. Never break the handler path.
        try:
            from modules.signal_inspector import get_signal_inspector, SOURCE_ZCL_CMD
            cmd_name = None
            try:
                cmd_def = (getattr(self.cluster, "server_commands", {}) or {}).get(command_id)
                cmd_name = getattr(cmd_def, "name", None) if cmd_def is not None else None
            except Exception:
                cmd_name = None
            get_signal_inspector().record(
                self.device.ieee, SOURCE_ZCL_CMD,
                endpoint=self.endpoint.endpoint_id,
                cluster=self.cluster_id, item=command_id,
                name=cmd_name or f"cmd_0x{command_id:02X}",
                value=args,
            )
        except Exception:
            pass

        # Learned command -> action mapping. If the user has demonstrated this
        # button and named it, publish it as the standard `action` state key so
        # automations can trigger on it. `action` is ALWAYS_REPORT, so repeated
        # presses re-fire. Never break the handler path.
        try:
            from modules.device_profiles import get_profile_store
            from modules.signal_inspector import arg_discriminator
            store = get_profile_store()
            ieee = str(self.device.ieee)
            ep_id = self.endpoint.endpoint_id
            disc = arg_discriminator(args)
            action_name = None

            # 1. Per-device learned mapping. Prefer a payload-specific mapping
            #    (this exact button / press-type), then any-payload.
            if store.has_ieee_mappings(ieee):
                base = f"cmd:{ep_id}/{self.cluster_id}/{command_id}"
                m = (store.get_ieee_mapping(ieee, f"{base}/{disc}") if disc else None) \
                    or store.get_ieee_mapping(ieee, base)
                if m:
                    action_name = m.get("name")

            # 2. Shared model-profile command action (same precedence).
            if action_name is None:
                ca = getattr(self.device, "_cmd_actions", None)
                if ca:
                    k = f"{ep_id}/{self.cluster_id}/{command_id}"
                    v = (ca.get(f"{k}/{disc}") if disc else None) or ca.get(k)
                    if isinstance(v, dict):
                        v = v.get("name")
                    action_name = v

            if action_name:
                self.device.update_state({"action": action_name})
        except Exception:
            pass

    def general_command(self, hdr, args):
        """Called by zigpy for general ZCL commands."""
        logger.debug(
            f"[{self.device.ieee}] general_command: hdr={hdr}, args={args}"
        )

    def zdo_command(self, *args, **kwargs):
        """Called by zigpy for ZDO commands."""
        logger.debug(f"[{self.device.ieee}] zdo_command: args={args}, kwargs={kwargs}")

    def handle_cluster_request(self, hdr, args, *, dst_addressing=None):
        """
        Called by zigpy for cluster requests.
        """
        cluster_name = CLUSTER_NAMES.get(self.cluster_id, f"0x{self.cluster_id:04X}")

        logger.info(
            f"📡 [{self.device.ieee}] {cluster_name} handle_cluster_request! "
            f"hdr={hdr}, args={args}, dst={dst_addressing}"
        )

        # Try to extract attribute reports from the request
        try:
            if hasattr(hdr, 'command_id'):
                cmd_id = hdr.command_id
                # 0x0A = Report Attributes
                if cmd_id == 0x0A and args:
                    logger.info(f"[{self.device.ieee}] Processing Report Attributes from handle_cluster_request")
                    for attr_rec in args:
                        if hasattr(attr_rec, 'attrid') and hasattr(attr_rec, 'value'):
                            self.attribute_updated(attr_rec.attrid, attr_rec.value.value)
        except Exception as e:
            logger.error(f"[{self.device.ieee}] Error in handle_cluster_request: {e}")
            traceback.print_exc()

    def device_announce(self, *args, **kwargs):
        """Called when device announces itself."""
        logger.debug(f"[{self.device.ieee}] device_announce: args={args}, kwargs={kwargs}")

    # CONFIGURATION METHODS

    async def configure(self):
        """Bind cluster and configure attribute reporting."""
        cluster_name = CLUSTER_NAMES.get(self.cluster_id, f"0x{self.cluster_id:04X}")
        logger.info(f"[{self.device.ieee}] Configuring {cluster_name}...")

        try:
            # Bind the cluster
            # Use timeout to prevent hanging on dead devices
            async with asyncio.timeout(5.0):
                result = await self.cluster.bind()
            logger.info(f"[{self.device.ieee}] ✅ Bound {cluster_name}, result: {result}")
            device_ops.step_status(f"Bind {cluster_name}", next(iter(result or []), 0))

            # Configure reporting if defined — batched so sleepy devices complete in one wake
            report_config = [r for r in self.REPORT_CONFIG if self.attribute_supported(r[0])]
            if report_config:
                try:
                    from zigpy.zcl import ReportingConfig
                    records = {
                        self.cluster.find_attribute(attr_name): ReportingConfig(min_int, max_int, change)
                        for attr_name, min_int, max_int, change in report_config
                    }
                    async with asyncio.timeout(8.0):
                        result = await self.cluster.configure_reporting_multiple(records)
                    logger.info(
                        f"[{self.device.ieee}] ✅ Batched reporting config for {cluster_name}: "
                        f"{len(records)} attrs, result={result}"
                    )
                    statuses = reporting_statuses(result)
                    for attr_def, cfg in records.items():
                        status = statuses.get(int(attr_def.id), statuses.get(None, 0))
                        if status == INVALID_DATA_TYPE:
                            # The device declares the other signedness (Aqara H2
                            # active power is uint16): ask again in its own type.
                            async with asyncio.timeout(4.0):
                                rsp = await self._report_with_flipped_sign(
                                    attr_def.name, cfg.min_interval, cfg.max_interval,
                                    cfg.reportable_change)
                            if rsp is not None:
                                retried = reporting_statuses(rsp)
                                status = retried.get(int(attr_def.id), retried.get(None, status))
                        device_ops.step_status(f"Reporting {cluster_name}/{attr_def.id}", status,
                                               cluster=self.cluster_id, attr=int(attr_def.id))
                except AttributeError:
                    # Older zigpy without configure_reporting_multiple — fall back to per-attr
                    logger.debug(
                        f"[{self.device.ieee}] configure_reporting_multiple unavailable — "
                        f"falling back to sequential reporting config"
                    )
                    for attr_name, min_int, max_int, change in report_config:
                        try:
                            async with asyncio.timeout(4.0):
                                rsp = await self.cluster.configure_reporting(
                                    attr_name, min_int, max_int, change
                                )
                            status = next(iter(reporting_statuses(rsp).values()), 0)
                            if status == INVALID_DATA_TYPE:
                                async with asyncio.timeout(4.0):
                                    rsp = await self._report_with_flipped_sign(
                                        attr_name, min_int, max_int, change)
                                status = next(iter(reporting_statuses(rsp).values()), status)
                            if status not in (0, None):
                                logger.info(
                                    f"[{self.device.ieee}] Reporting for {attr_name} refused: "
                                    f"{status!r}"
                                )
                                device_ops.step(f"Reporting {cluster_name}/{attr_name}", False,
                                                device_ops.reason_of(status),
                                                cluster=self.cluster_id, attr=self._attr_id(attr_name))
                                continue
                            device_ops.step(f"Reporting {cluster_name}/{attr_name}", True)
                            logger.info(
                                f"[{self.device.ieee}] ✅ Configured reporting for {attr_name}: "
                                f"min={min_int}s, max={max_int}s, change={change}"
                            )
                        except Exception as e:
                            logger.warning(
                                f"[{self.device.ieee}] Reporting {attr_name} on {cluster_name} failed: "
                                f"{device_ops.reason_of(e)}"
                            )
                            device_ops.step_error(f"Reporting {cluster_name}/{attr_name}", e,
                                                  cluster=self.cluster_id, attr=self._attr_id(attr_name))
                except Exception as e:
                    logger.warning(
                        f"[{self.device.ieee}] ⚠️ Batched reporting on {cluster_name} failed: {e}"
                    )
                    device_ops.step_error(f"Reporting {cluster_name}", e)

            return True
        except asyncio.TimeoutError:
            logger.warning(f"[{self.device.ieee}] ⏳ Configuration timed out for {cluster_name}")
            device_ops.step(f"Bind {cluster_name}", False, "timeout")
            return False
        except Exception as e:
            logger.warning(
                f"[{self.device.ieee}] ❌ Configuration failed for {cluster_name}: {e}"
            )
            device_ops.step_error(f"Bind {cluster_name}", e)
            # traceback.print_exc() # Less spam
            return False


    def _attr_id(self, attr_name):
        try:
            return int(self.cluster.find_attribute(attr_name).id)
        except Exception:
            return None

    async def _report_with_flipped_sign(self, attr_name, min_int, max_int, change):
        """Resend a reporting config with the integer type's signedness
        flipped. A device that declares an attribute unsigned where the ZCL has
        it signed refuses the spec type; None if the type is not an integer."""
        from zigpy.zcl import ReportingConfig, foundation
        attr_def = self.cluster.find_attribute(attr_name)
        zcl_type = attr_def.zcl_type
        if zcl_type is None:
            zcl_type = foundation.DataType.from_python_type(attr_def.type).type_id
        if not 0x20 <= int(zcl_type) <= 0x2F:      # uint8..uint64, int8..int64
            return None
        flipped = foundation.DataTypeId(int(zcl_type) ^ 0x08)
        logger.info(f"[{self.device.ieee}] {attr_name}: type refused, retrying as {flipped.name}")
        return await self.cluster.configure_reporting_multiple(
            {attr_def.replace(zcl_type=flipped): ReportingConfig(min_int, max_int, change)})

    def ep_label(self) -> Optional[str]:
        """The user's or the ZMM entry's name for this endpoint, if any."""
        try:
            from modules.device_identity import endpoint_label
            return endpoint_label(self.device, self.endpoint.endpoint_id)
        except Exception:
            return None

    def entity_name(self, what: str) -> str:
        """'Power USB' for a labelled EP, else 'Power 3'."""
        return f"{what} {self.ep_label() or self.endpoint.endpoint_id}"

    def attribute_supported(self, attr) -> bool:
        """False only once zigpy has recorded the device answering
        UNSUPPORTED_ATTRIBUTE for it (persisted across restarts)."""
        try:
            return not self.cluster.is_attribute_unsupported(attr)
        except Exception:   # unknown to zigpy's schema, or an older zigpy
            return True

    def attribute_defined(self, attr) -> bool:
        """False when zigpy's cluster has no single definition for `attr`: one
        such id makes read_attributes raise before it sends any of the batch."""
        try:
            self.cluster.find_attribute(attr)
        except KeyError:
            return False
        except Exception:   # a cluster without the lookup
            pass
        return True

    async def poll(self) -> Dict[str, Any]:
        """
        Poll the cluster for current attribute values, in one batched read.
        Attributes the device lacks or zigpy can't name are left out of it.
        """
        cluster_name = CLUSTER_NAMES.get(self.cluster_id, f"0x{self.cluster_id:04X}")
        logger.info(f"[{self.device.ieee}] Polling {cluster_name}...")

        results = {}
        pollable = {a: n for a, n in self.get_pollable_attributes().items()
                    if self.attribute_supported(a) and self.attribute_defined(a)}
        if not pollable:
            return results

        attr_ids = list(pollable.keys())

        try:
            result = await self.cluster.read_attributes(attr_ids)
        except Exception as e:
            logger.warning(
                f"[{self.device.ieee}] Batched read on {cluster_name} failed: "
                f"{type(e).__name__}: {e}"
            )
            device_ops.step(f"Read {cluster_name}", False, device_ops.reason_of(e))
            return results

        if not result:
            return results
        device_ops.step(f"Read {cluster_name}", True)

        success = result[0] if len(result) > 0 else {}
        failure = result[1] if len(result) > 1 else {}

        for attr_id, attr_name in pollable.items():
            if attr_id in success:
                value = success[attr_id]
                if hasattr(value, 'value'):
                    value = value.value
                if value is None:
                    logger.debug(f"[{self.device.ieee}] {attr_name} returned None")
                    continue
                try:
                    formatted = self.parse_value(attr_id, value)
                    results[attr_name] = formatted
                    results[attr_name + "_raw"] = value
                    logger.info(f"[{self.device.ieee}] Polled {attr_name} = {formatted}")
                except Exception as e:
                    logger.warning(
                        f"[{self.device.ieee}] Failed to parse {attr_name} "
                        f"(0x{attr_id:04X}): {e}"
                    )
            elif attr_id in failure:
                logger.debug(
                    f"[{self.device.ieee}] {attr_name} (0x{attr_id:04X}) "
                    f"unsupported: {failure[attr_id]}"
                )

        return results

    # HELPER METHODS

    def get_attr_name(self, attrid: int) -> str:
        """Convert attribute ID to human-readable name."""
        return f"attr_{self.cluster_id:04x}_{attrid:04x}"

    def parse_value(self, attr_id: int, value: Any) -> Any:
        """Parse raw attribute value. Override in subclasses."""
        if value is None:
            return None
        return value

    def get_pollable_attributes(self) -> Dict[int, str]:
        """Return dict of {attr_id: attr_name} for polling."""
        return {}

    def get_debug_info(self) -> Dict:
        """Get debug information about this handler."""
        return {
            "handler_class": self.__class__.__name__,
            "cluster_id": f"0x{self.cluster_id:04X}",
            "cluster_name": CLUSTER_NAMES.get(self.cluster_id, "Unknown"),
            "endpoint_id": self.endpoint.endpoint_id,
            "listener_registered": self._listener_registered,
            "report_config": self.REPORT_CONFIG,
            "pollable_attributes": self.get_pollable_attributes(),
            "config_options": self.get_configuration_options(),
            "cached_attributes": {
                f"0x{k:04X}": str(v) for k, v in self._attr_cache.items()
            },
        }


class LocalDataCluster(ClusterHandler):
    """
    A cluster handler that provides local state without talking to the device.
    """
    def __init__(self, device, cluster):
        super().__init__(device, cluster)
        self._state: Dict[str, Any] = {}

    def update_state(self, updates: Dict[str, Any]):
        """Update local state and notify device."""
        self._state.update(updates)
        self.device.update_state(updates)


class EventableCluster(ClusterHandler):
    """
    A cluster handler that can emit events to the device.
    """
    def emit_event(self, event_type: str, event_data: Dict[str, Any]):
        """Emit an event through the device service."""
        self.device.emit_event(event_type, event_data)


# Export registry for external access
def get_handler_registry() -> Dict[int, type]:
    """Get the current handler registry."""
    return HANDLER_REGISTRY.copy()


def print_registered_handlers():
    """Print all registered handlers for debugging."""
    print("\n" + "="*60)
    print("REGISTERED CLUSTER HANDLERS")
    print("="*60)
    for cluster_id, handler_cls in sorted(HANDLER_REGISTRY.items()):
        cluster_name = CLUSTER_NAMES.get(cluster_id, "Unknown")
        print(f"  0x{cluster_id:04X} ({cluster_name}): {handler_cls.__name__}")
    print("="*60 + "\n")
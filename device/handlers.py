"""
Device Handler Manager Mixin
Handles cluster handler identification, configuration, polling, and zombie cleanup.
"""
import logging
import asyncio
from typing import Dict, Any

from handlers.base import HANDLER_REGISTRY, ClusterHandler
from modules import device_ops

# fire and populate the HANDLER_REGISTRY. Without them, no devices will work!
from handlers.security import *
from handlers.basic import *
from handlers.switches import *
from handlers.power import *
from handlers.hvac import *
from handlers.sensors import *
from handlers.tuya import *
from handlers.blinds import *
from handlers.aqara import *
from handlers.lightlink import *
from handlers.lighting import *
from handlers.diagnostics import *
from handlers.generic import *
from handlers.poll_control import *

logger = logging.getLogger("device.handlers")

SKIP_GENERIC_CLUSTERS = {
    0x0019,  # OTA Upgrade
    0x0021,  # Green Power Proxy
    0x000A,  # Time
}

class DeviceHandlerManagerMixin:

    def _detach_handlers(self):
        """Aggressively clean up listeners to prevent 'Zombie Handler' duplication."""
        if self.handlers:
            for handler in self.handlers.values():
                if hasattr(handler, 'cluster') and handler.cluster:
                    if handler in handler.cluster._listeners:
                        handler.cluster._listeners.remove(handler)
            self.handlers.clear()

        cleaned_count = 0
        try:
            for ep_id, ep in self.zigpy_dev.endpoints.items():
                if ep_id == 0: continue

                all_clusters = []
                if hasattr(ep, 'in_clusters'): all_clusters.extend(ep.in_clusters.values())
                if hasattr(ep, 'out_clusters'): all_clusters.extend(ep.out_clusters.values())

                for cluster in all_clusters:
                    if not hasattr(cluster, '_listeners'): continue
                    current_listeners = list(cluster._listeners)
                    for listener in current_listeners:
                        is_zombie = isinstance(listener, ClusterHandler) or (hasattr(listener, '__module__') and 'handlers' in listener.__module__)
                        if is_zombie and listener in cluster._listeners:
                            cluster._listeners.remove(listener)
                            cleaned_count += 1
        except Exception as e:
            logger.error(f"[{self.ieee}] Error during zombie cleanup: {e}")

        if cleaned_count > 0:
            logger.warning(f"[{self.ieee}] 🧟 Removed {cleaned_count} zombie handlers from zigpy clusters")

    def get_handlers_info(self) -> Dict:
        return {
            "count": len(self.handlers),
            "clusters": [f"0x{k[1] if isinstance(k, tuple) else k:04x}" for k in self.handlers.keys()]
        }

    def _identify_handlers(self):
        """Scan device endpoints and attach appropriate cluster handlers."""
        self._detach_handlers()
        # The coordinator's clusters are the radio's own (IAS CIE, OTA server),
        # not a device to control or report on.
        if self.is_coordinator:
            return

        binding_prefs = self.get_binding_preferences()
        preferred_endpoints = {}
        if 'target_endpoints' in binding_prefs:
            for cluster_id, ep_id in binding_prefs['target_endpoints'].items():
                preferred_endpoints[cluster_id] = ep_id

        manufacturer = str(self.zigpy_dev.manufacturer or "").lower()
        model = str(self.zigpy_dev.model or "").lower()

        for ep_id, ep in self.zigpy_dev.endpoints.items():
            if ep_id == 0: continue

            def attach_handler(cluster, is_server=True):
                cid = cluster.cluster_id
                handler_cls = HANDLER_REGISTRY.get(cid)

                if not handler_cls:
                    if cid in SKIP_GENERIC_CLUSTERS: return
                    from handlers.generic import GenericClusterHandler
                    handler_cls = GenericClusterHandler

                if cid in preferred_endpoints and ep_id != preferred_endpoints[cid]: return

                try:
                    handler_key = (ep_id, cid)
                    handler = handler_cls(self, cluster)
                    self.handlers[handler_key] = handler
                    if cid not in self.handlers or ep_id == 1:
                        self.handlers[cid] = handler
                except Exception as e:
                    logger.error(f"[{self.ieee}] Failed to attach handler for EP{ep_id} 0x{cid:04x}: {e}")

            in_clusters = getattr(ep, 'in_clusters', None) or {}
            out_clusters = getattr(ep, 'out_clusters', None) or {}

            for cluster in in_clusters.values(): attach_handler(cluster, is_server=True)
            for cluster in out_clusters.values():
                if (ep_id, cluster.cluster_id) in self.handlers: continue
                attach_handler(cluster, is_server=False)

        self._is_battery_powered()

        if hasattr(self, 'capabilities'):
            self.capabilities._detect_capabilities()
            self.sanitise_state()

    async def configure(self, config=None):
        """With a config, apply only its settings and return the setting names
        by verdict, {"failed", "queued", "unconfirmed": [...], "applied": {name:
        value}} (zmm_settings, "Accepted"): queued ones wait for a sleeping
        device to wake. Only with no config is every handler configured, and
        the stats come back with "retry" when a sleeping device missed some of
        it, so it all runs again at the next wake, and "waiting" too when it
        answered none. A QoS-only save sends nothing."""
        logger.info(f"[{self.ieee}] Configuring device...")
        from modules import zmm_settings
        if config is not None:
            updates = config.get('updates') or {}
            verdicts = {}
            if updates:
                try:
                    from modules import reporting_interval
                    verdicts.update(await zmm_settings.apply_checked(self, updates))
                    verdicts.update(await zmm_settings.apply_raw_checked(self, updates))
                    if reporting_interval.NAME in updates:
                        verdicts.update(zmm_settings.verdicts_of({reporting_interval.NAME: await reporting_interval.apply(
                            self, updates[reporting_interval.NAME])}, self))
                except Exception as e:
                    logger.warning(f"[{self.ieee}] ZMM settings failed: {e}")
                # Each handler is also stored under a bare cluster-id alias.
                for handler in dict.fromkeys(self.handlers.values()):
                    if hasattr(handler, 'apply_configuration'):
                        try:
                            got = await handler.apply_configuration(updates)
                        except Exception as e:
                            logger.warning(f"[{self.ieee}] Config failed for {handler.__class__.__name__}: {e}")
                            continue
                        if isinstance(got, dict):
                            verdicts.update(got)
            if 'qos' in config:
                self.service.device_settings.setdefault(self.ieee, {})['qos'] = config['qos']
            by = lambda v: sorted(n for n, x in verdicts.items() if x == v)
            return {"failed": by(zmm_settings.FAILED), "queued": by(zmm_settings.QUEUED),
                    "unconfirmed": by(zmm_settings.UNCONFIRMED),
                    "applied": {n: updates[n] for n, x in verdicts.items()
                                if x in zmm_settings.TAKEN and n in updates}}

        with device_ops.observed(self.ieee, "configure") as op:
            zmm_settings._CONFIGURING.add(str(self.ieee))
            try:
                stats = await DeviceHandlerManagerMixin._configure_handlers(self, op)
            finally:
                zmm_settings._CONFIGURING.discard(str(self.ieee))
        retry = zmm_settings.settle_setup(self, op.missed)
        tracker = getattr(getattr(self, 'service', None), 'interview_status', None)
        if tracker is not None:
            tracker.emit_for(str(self.ieee))
        answered = stats['configured'] > 0 or any(s["ok"] for s in op.steps)
        return {**stats, "retry": retry, "waiting": retry and not answered}

    async def _configure_handlers(self, op) -> Dict[str, int]:
        """Every handler's configure, in turn, its answers recorded on `op`."""
        from modules import zmm_settings
        stats = {'configured': 0, 'skipped_not_configurable': 0, 'skipped_controller': 0, 'failed': 0,
                 'skipped_entry': 0}
        last = []
        # A small reporting table fills with whatever comes first; an entry that
        # lists the device's whole setup gets every slot (device-profiles.md §4).
        try:
            from modules.device_profiles_apply import entry_owns_reporting
            entry_owned = entry_owns_reporting(self)
        except Exception as e:
            logger.debug(f"[{self.ieee}] entry reporting ownership unknown: {e}")
            entry_owned = False

        # handlers stores each handler under both its (ep, cluster) key and a
        # bare cluster-id alias — dedupe so skip counts aren't doubled.
        for h in dict.fromkeys(self.handlers.values()):
            ep_id = h.endpoint.endpoint_id
            cluster_id = h.cluster_id

            if entry_owned and getattr(h, 'CONFIGURE_SETS_REPORTING', True) \
                    and not getattr(h, 'ALWAYS_CONFIGURE', False):
                stats['skipped_entry'] += 1
                continue

            # Command-driven clusters (Poll Control) opt out of the
            # reportable-cluster gate — they have no reporting to configure but
            # still MUST run configure() to bind (e.g. so sleepy end devices
            # get their check-ins answered and stay on the network).
            if not getattr(h, 'ALWAYS_CONFIGURE', False):
                if not self.capabilities.is_endpoint_configurable(ep_id):
                    role = self.capabilities.get_endpoint_role(ep_id)
                    if role == 'controller': stats['skipped_controller'] += 1
                    else: stats['skipped_not_configurable'] += 1
                    continue

                if not self.capabilities.is_cluster_configurable(cluster_id, ep_id):
                    stats['skipped_not_configurable'] += 1
                    continue

            try:
                # A handler answers False when the device did not take it.
                if await h.configure() is False:
                    stats['failed'] += 1
                else:
                    stats['configured'] += 1
                    if hasattr(h, 'configure_last'):
                        last.append(h)
            except Exception as e:
                stats['failed'] += 1
                logger.warning(f"[{self.ieee}] Config failed EP{ep_id}:0x{cluster_id:04x}: {e}")
                device_ops.step_error(f"Configure EP{ep_id} 0x{cluster_id:04X}", e)

        # These lengthen the device's sleep, so they wait while a retry still
        # needs it easy to reach; the last retry sends them regardless.
        if not (op.missed and zmm_settings.setup_retries(self)):
            for h in last:
                await h.configure_last()

        logger.info(f"[{self.ieee}] Config: {stats['configured']} configured, "
                    f"{stats['skipped_controller']} skipped (controller EP), "
                    f"{stats['skipped_not_configurable']} skipped (not reportable), "
                    f"{stats['skipped_entry']} left to the entry, "
                    f"{stats['failed']} failed")
        return stats

    async def interview(self):
        logger.info(f"[{self.ieee}] Re-interviewing...")
        try:
            nwk = self.zigpy_dev.nwk
            await self.zigpy_dev.zdo.Node_Desc_req(nwk)
            await self.zigpy_dev.zdo.Active_EP_req(nwk)
            for ep_id in self.zigpy_dev.endpoints:
                if ep_id == 0: continue
                await self.zigpy_dev.zdo.Simple_Desc_req(nwk, ep_id)
            self._identify_handlers()
            logger.info(f"[{self.ieee}] Interview complete")
        except Exception as e:
            logger.error(f"[{self.ieee}] Interview failed: {e}")
            raise

    async def poll(self) -> Dict[str, Any]:
        logger.info(f"[{self.ieee}] Polling device...")
        results = {}
        polled = set()
        success = True

        for h in self.handlers.values():
            if h in polled: continue
            polled.add(h)
            try:
                res = await self._cmd_wrapper.execute(h.poll)
                if res: results.update(res)
            except Exception as e:
                success = False
                what = f"Read 0x{getattr(h, 'cluster_id', 0):04X}"
                logger.warning(f"[{self.ieee}] {what} failed: {device_ops.reason_of(e)}")
                device_ops.step(what, False, device_ops.reason_of(e))

        if results:
            poll_data = {k: v for k, v in results.items() if not (k.endswith('_raw') or k.startswith('attr_'))}
            if poll_data:
                try:
                    self.update_state(poll_data)
                    logger.info(f"[{self.ieee}] Poll applied: {len(poll_data)} attrs")
                except Exception as e:
                    logger.warning(f"[{self.ieee}] Poll state update failed: {e}")

        return results if success else {}
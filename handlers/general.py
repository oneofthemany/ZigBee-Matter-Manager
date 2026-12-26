"""
General cluster handlers for Zigbee devices.
Handles: On/Off, Level Control, Color, Scenes, Groups, Basic
"""
import logging
from typing import Any, Dict, List, Optional
from zigpy.zcl.foundation import Status
import time

from .base import ClusterHandler, register_handler
from modules import device_decisions
from modules.endpoint_kind import (
    LIGHT, LOAD_CLUSTERS, classify_device_endpoint, primary_function, primary_onoff_endpoint,
)

logger = logging.getLogger("handlers.general")

def _check_success(result) -> bool:
    """Check if ZCL command result indicates success."""
    if isinstance(result, bool):
        return result
    if isinstance(result, (list, tuple)):
        if len(result) >= 2:
            return result[1] is Status.SUCCESS or result[1] == 0
        elif len(result) == 1 and hasattr(result[0], 'status'):
            return result[0].status is Status.SUCCESS
    elif hasattr(result, 'status'):
        return result.status is Status.SUCCESS
    return False

# ON/OFF CLUSTER (0x0006)
@register_handler(0x0006)
class OnOffHandler(ClusterHandler):
    """
    Handles OnOff cluster (0x0006) for ALL device types.

    This cluster is used by:
    - Lights (bulbs, LED strips, etc.)
    - Switches (wall switches, smart plugs, etc.)
    - Buttons (as output cluster)
    - Sockets

    Device type detection is done intelligently based on what OTHER
    clusters are present on the same endpoint.
    """
    CLUSTER_ID = 0x0006
    REPORT_CONFIG = [("on_off", 0, 300, 1)]

    ATTR_ON_OFF = 0x0000
    ATTR_STARTUP_ON_OFF = 0x4003

    CMD_OFF = 0x00
    CMD_ON = 0x01
    CMD_TOGGLE = 0x02
    CMD_ON_WITH_TIMED_OFF = 0x42

    def cluster_command(self, tsn: int, command_id: int, args):
        logger.info(f"[{self.device.ieee}] On/Off cmd: 0x{command_id:02X}")
        if command_id == self.CMD_ON_WITH_TIMED_OFF:
            self._handle_on_with_timed_off(args)
        elif command_id == self.CMD_ON:
            self._update_state(True)
        elif command_id == self.CMD_OFF:
            self._update_state(False)
        elif command_id == self.CMD_TOGGLE:
            key = f"on_{self.endpoint.endpoint_id}"
            # Use endpoint state if avail, else global state
            current = self.device.state.get(key, self.device.state.get("on", False))
            self._update_state(not current)


    def endpoint_kind(self, refresh: bool = False):
        """This EP's classification, cached: it is read on every state update."""
        if refresh or getattr(self, "_kind", None) is None:
            self._kind = classify_device_endpoint(self.device, self.endpoint)
            if self._kind:
                ep = self.endpoint.endpoint_id
                logger.info(f"[{self.device.ieee}] EP{ep} is "
                            f"{self._kind.kind.upper()} ({self._kind.reason})")
                device_decisions.record(str(self.device.ieee), ep, "kind", self._kind.kind,
                                        self._kind.source, self._kind.reason)
        return self._kind

    def get_component_type(self) -> Optional[str]:
        kind = self.endpoint_kind()
        return kind.kind if kind else None

    def subordinate_to(self):
        """The primary function this EP's On/Off belongs to, when it is not a
        light or switch of its own (modules/endpoint_kind.py) — a thermostat's
        or cover's power control. None for a real load and for a controller."""
        if self.endpoint_kind():
            return None
        return primary_function(self.endpoint.in_clusters)

    def get_retired_discovery_configs(self) -> List[Dict]:
        """The entity this EP would have under the other kind, so a
        reclassification retracts it from HA instead of leaving a ghost."""
        kind = self.endpoint_kind()
        ep = self.endpoint.endpoint_id
        if not kind:
            # Neither kind any more: retract whichever one it was published as.
            if self.subordinate_to():
                return [{"component": "switch", "object_id": f"switch_{ep}"},
                        {"component": "light", "object_id": f"light_{ep}" if ep > 1 else "light"}]
            return []
        if kind.kind == LIGHT:
            return [{"component": "switch", "object_id": f"switch_{ep}"}]
        return [{"component": "light", "object_id": f"light_{ep}" if ep > 1 else "light"}]

    def _is_light_endpoint(self) -> bool:
        kind = self.endpoint_kind()
        return bool(kind) and kind.kind == LIGHT


    def _handle_on_with_timed_off(self, args):
        """Handle on_with_timed_off command from motion sensors (Philips Hue)."""
        try:
            import time
            now = time.time()
            last_trigger = getattr(self.device, '_last_motion_trigger', 0)

            if now - last_trigger < 1.0:
                logger.debug(f"[{self.device.ieee}] Ignoring duplicate motion trigger "
                             f"({now - last_trigger:.3f}s since last)")
                return

            self.device._last_motion_trigger = now

            # Extract timeout
            on_time_from_cmd = 3000  # Default 300 seconds
            if args and len(args) >= 2 and hasattr(args[1], 'value'):
                on_time_from_cmd = args[1].value
            on_time_seconds = on_time_from_cmd / 10 if on_time_from_cmd else 0

            # PREFER user-configured timeout
            configured_timeout = self.device.state.get('motion_timeout')
            if configured_timeout is not None and configured_timeout > 0:
                timeout = configured_timeout
                logger.debug(f"[{self.device.ieee}] Using configured timeout: {timeout}s")
            else:
                timeout = on_time_seconds
                self.device.update_state({"motion_timeout": timeout})

            # Update state
            self.device.update_state({
                "occupancy": True,
                "motion": True,
                "presence": True,
                "motion_on_time": on_time_seconds,
                "state": "ON",
                "on": True
            })

            # Fast-path MQTT publish
            if self.device.service.mqtt and hasattr(self.device.service.mqtt, 'publish_fast'):
                import json
                safe_name = self.device.service.get_safe_name(self.device.ieee)
                payload = json.dumps({'occupancy': True, 'motion': True, 'presence': True})
                self.device.service.mqtt.publish_fast(f"{safe_name}/state", payload, qos=0)

            # Schedule auto-clear
            if timeout > 0:
                import asyncio
                if hasattr(self.device, '_motion_clear_task') and self.device._motion_clear_task:
                    self.device._motion_clear_task.cancel()
                    logger.debug(f"[{self.device.ieee}] Cancelled previous motion timer")

                self.device._motion_clear_task = asyncio.create_task(
                    self._clear_motion_after(timeout)
                )
                logger.info(f"[{self.device.ieee}] Motion detected, will auto-clear in {timeout}s")

        except Exception as e:
            logger.error(f"[{self.device.ieee}] Error in on_with_timed_off: {e}")


    async def _clear_motion_after(self, seconds: float):
        """Clear motion after timeout expires."""
        try:
            import asyncio
            await asyncio.sleep(seconds)

            # Clear motion state
            self.device.update_state({
                "occupancy": False,
                "motion": False,
                "presence": False,
                "state": "OFF",
                "on": False
            })

            # Fast-path MQTT publish
            if self.device.service.mqtt and hasattr(self.device.service.mqtt, 'publish_fast'):
                import json
                safe_name = self.device.service.get_safe_name(self.device.ieee)
                payload = json.dumps({'occupancy': False, 'motion': False, 'presence': False})
                self.device.service.mqtt.publish_fast(f"{safe_name}/state", payload, qos=0)

            logger.info(f"[{self.device.ieee}] Motion auto-cleared after {seconds}s")

        except asyncio.CancelledError:
            logger.debug(f"[{self.device.ieee}] Motion clear cancelled (re-triggered)")
        except Exception as e:
            logger.error(f"[{self.device.ieee}] Error clearing motion: {e}")


    def attribute_updated(self, attrid: int, value: Any, timestamp=None):
        if attrid == self.ATTR_ON_OFF:
            # Determine if this is a contact sensor or a light/switch
            # Contact sensors have NO output clusters and NO lighting clusters
            is_contact_sensor = self._is_contact_sensor()

            if is_contact_sensor:
                # For contact sensors: true = OPEN, false = CLOSED
                is_open = bool(value)
                updates = {
                    f"contact_{self.endpoint.endpoint_id}": not is_open,  # contact: true = closed, false = open
                    f"is_open_{self.endpoint.endpoint_id}": is_open,
                    f"is_closed_{self.endpoint.endpoint_id}": not is_open,
                    f"state_{self.endpoint.endpoint_id}": "OPEN" if is_open else "CLOSED"
                }

                # Use EP1 keys as global keys for single-endpoint devices
                if self.endpoint.endpoint_id == 1:
                    updates.update({
                        "contact": not is_open,
                        "is_open": is_open,
                        "is_closed": not is_open,
                        "state": "OPEN" if is_open else "CLOSED"
                    })

                self.device.update_state(updates, endpoint_id=self.endpoint.endpoint_id)

                # Only publish if NO IAS Zone handler (avoid duplicate publishes)
                if 0x0500 not in self.endpoint.in_clusters:
                    # Contact sensors MUST publish immediately via the fast path
                    if self.device.service.mqtt and hasattr(self.device.service.mqtt, 'publish_fast'):
                        import json
                        safe_name = self.device.service.get_safe_name(self.device.ieee)

                        # Build minimal payload - only contact sensor fields + metadata
                        payload = {
                            'available': True,
                            'linkquality': self.device.state.get('lqi', 0),
                            'last_seen': self.device.last_seen,
                            f'contact_{self.endpoint.endpoint_id}': updates[f'contact_{self.endpoint.endpoint_id}'],
                            f'is_open_{self.endpoint.endpoint_id}': updates[f'is_open_{self.endpoint.endpoint_id}'],
                            f'is_closed_{self.endpoint.endpoint_id}': updates[f'is_closed_{self.endpoint.endpoint_id}'],
                            f'state_{self.endpoint.endpoint_id}': updates[f'state_{self.endpoint.endpoint_id}'],
                        }

                        if self.endpoint.endpoint_id == 1:
                            payload.update({
                                'contact': updates['contact'],
                                'is_open': updates['is_open'],
                                'is_closed': updates['is_closed'],
                                'state': updates['state'],
                            })

                        self.device.service.mqtt.publish_fast(f"{safe_name}", json.dumps(payload), qos=1, retain=True)
                        logger.debug(f"[{self.device.ieee}] Contact sensor fast-published state: {'OPEN' if is_open else 'CLOSED'}")

                logger.info(f"[{self.device.ieee}] Contact sensor: {'OPEN' if is_open else 'CLOSED'}")
            else:
                # For lights/switches: normal on/off handling
                self._update_state(bool(value))

        elif attrid == self.ATTR_STARTUP_ON_OFF:
            val = value.value if hasattr(value, 'value') else value
            self.device.update_state({
                f"startup_behaviour_{self.endpoint.endpoint_id}": int(val)
            }, endpoint_id=self.endpoint.endpoint_id) # Ensure EP ID is passed up

    def _is_contact_sensor(self) -> bool:
        """Detect if this OnOff cluster is from a contact sensor."""
        if hasattr(self.device, 'capabilities') and self.device.capabilities.has_capability('contact_sensor'):
            return True

        ep = self.endpoint

        # A contact sensor runs on a battery, and never carries a load cluster.
        node_desc = getattr(self.device.zigpy_dev, 'node_desc', None)
        if (node_desc is not None and getattr(node_desc, 'is_mains_powered', False)) \
                or set(ep.in_clusters) & LOAD_CLUSTERS:
            return False

        # Count non-ZDO endpoints
        functional_endpoints = [e for e_id, e in self.device.zigpy_dev.endpoints.items() if e_id != 0]

        # Exclude multi-endpoint devices from the contact sensor heuristic
        if len(functional_endpoints) > 1:
            # But check if this EP is explicitly dedicated to a sensor cluster
            if 0x0500 in ep.in_clusters:
                logger.debug(f"[{self.device.ieee}] EP{ep.endpoint_id} is IAS Zone (sensor)")
                return True # It is a sensor, let IAS handler pick it up

            # Otherwise, for multi-gang, treat it as a switch/light
            logger.debug(f"[{self.device.ieee}] EP{ep.endpoint_id} Excluded from contact sensor check (Multi-endpoint device)")
            return False

        # Apply standard detection only for single-endpoint devices (like real contact sensors)
        # 1. Check if OnOff is in output clusters (contact sensor pattern)
        onoff_is_output = 0x0006 in [c.cluster_id for c in ep.out_clusters.values()]

        # 2. Check for lighting/level control clusters (if present, it's a light/switch)
        has_level_control = 0x0008 in [c.cluster_id for c in ep.in_clusters.values()]
        has_color_control = 0x0300 in [c.cluster_id for c in ep.in_clusters.values()]
        has_lightlink = 0x1000 in [c.cluster_id for c in ep.in_clusters.values()]

        is_light = has_level_control or has_color_control or has_lightlink

        # 3. Count input clusters (contact sensors typically have very few)
        input_cluster_count = len(ep.in_clusters)

        # Contact sensor if:
        # - OnOff is in outputs AND not a light OR
        # - No lighting clusters AND minimal overall clusters
        if onoff_is_output and not is_light:
            logger.debug(f"[{self.device.ieee}] EP{ep.endpoint_id} Detected as contact sensor (OnOff in outputs)")
            return True

        if not is_light and input_cluster_count <= 6:
            logger.debug(f"[{self.device.ieee}] EP{ep.endpoint_id} Detected as contact sensor (minimal clusters, no lighting)")
            return True

        return False

    def _update_state(self, is_on: bool):
        """Helper to update state with endpoint awareness."""
        # A thermostat's or cover's On/Off is not a switch: publishing it as
        # on/state is what made one appear beside the real controls.
        if self.subordinate_to():
            return
        ep_id = self.endpoint.endpoint_id

        updates = {
            f"state_{ep_id}": "ON" if is_on else "OFF",
            f"on_{ep_id}": is_on
        }

        # The bare keys are the primary endpoint's: gang 2 must not change them.
        if ep_id == (primary_onoff_endpoint(self.device) or ep_id):
            updates["state"] = "ON" if is_on else "OFF"
            updates["on"] = is_on

        # Mark this update as requiring retained MQTT publish IF this is a light
        if self._is_light_endpoint():
            updates["_retain"] = True

        self.device.update_state(updates, endpoint_id=ep_id)


    def parse_value(self, attrid: int, value: Any) -> Any:
        """Convert OnOff attribute values to proper format."""
        if attrid == self.ATTR_ON_OFF:
            # Convert numeric/boolean to "ON"/"OFF" string
            if isinstance(value, (bool, int)):
                return "ON" if bool(value) else "OFF"
        return value


    def get_attr_name(self, attrid: int) -> str:
        if attrid == self.ATTR_ON_OFF: return "state"
        return super().get_attr_name(attrid)

    def get_pollable_attributes(self) -> Dict[int, str]:
        return {
            self.ATTR_ON_OFF: "state",
            self.ATTR_STARTUP_ON_OFF: f"startup_behaviour_{self.endpoint.endpoint_id}"
        }

    def get_configuration_options(self) -> List[Dict]:
        if self.subordinate_to():
            return []       # a thermostat's or cover's power control has no power-on state
        return [{
            "name": f"startup_behaviour_{self.endpoint.endpoint_id}",
            "label": f"Power On Behaviour (EP{self.endpoint.endpoint_id})",
            "type": "select",
            "options": [
                {"value": 0, "label": "Off"}, {"value": 1, "label": "On"},
                {"value": 2, "label": "Toggle"}, {"value": 255, "label": "Previous"}
            ],
            "description": "State after power loss",
            "attribute_id": self.ATTR_STARTUP_ON_OFF
        }]


    async def apply_configuration(self, updates: Dict[str, Any]) -> Dict[str, str]:
        """Startup behaviour, {name: verdict} (zmm_settings.handler_setting)."""
        key = f"startup_behaviour_{self.endpoint.endpoint_id}"
        if key not in updates or self.subordinate_to():
            return {}
        from modules.zmm_settings import handler_setting
        return {key: await handler_setting(self, key, self.ATTR_STARTUP_ON_OFF, int(updates[key]))}


    # HA Discovery
    def get_discovery_configs(self) -> List[Dict]:
        ep = self.endpoint.endpoint_id


        # STEP 1: Check if this is a sensor endpoint FIRST
        is_contact_sensor = self._is_contact_sensor()
        has_only_sensor_clusters = len(self.endpoint.in_clusters) <= 4 and 0x0500 in self.endpoint.in_clusters

        # Contact sensors get binary_sensor discovery regardless of OnOff direction
        if is_contact_sensor or has_only_sensor_clusters:
            return [{
                "component": "binary_sensor",
                "object_id": f"contact_{ep}",
                "config": {
                    "name": f"Contact Sensor {ep}",
                    "device_class": "door",
                    "value_template": f"{{{{ value_json.contact_{ep} }}}}",
                    "payload_on": False,
                    "payload_off": True
                }
            }]

        # STEP 2: Check OnOff direction for NON-SENSOR endpoints
        has_onoff_input = 0x0006 in self.endpoint.in_clusters
        has_onoff_output = 0x0006 in self.endpoint.out_clusters

        # If OnOff is OUTPUT-only and NOT a sensor, this is a controller (skip)
        if has_onoff_output and not has_onoff_input:
            logger.debug(f"[{self.device.ieee}] EP{ep} has OnOff in OUTPUT only - controller endpoint, skipping")
            return []

        # If no OnOff in INPUT at all, nothing to control
        if not has_onoff_input:
            logger.debug(f"[{self.device.ieee}] EP{ep} has no OnOff in INPUT - skipping")
            return []

        # STEP 3: Light vs Switch — modules/endpoint_kind.py decides for every consumer
        if not self.endpoint_kind(refresh=True):
            owner = self.subordinate_to()
            if owner:
                logger.info(f"[{self.device.ieee}] EP{ep} On/Off belongs to its "
                            f"{owner.kind} ({owner.reason}) — no light or switch entity")
            return []
        has_color = 0x0300 in self.endpoint.in_clusters
        has_level = 0x0008 in self.endpoint.in_clusters
        has_electrical = 0x0B04 in self.endpoint.in_clusters
        has_sonoff = 0xFC11 in self.endpoint.in_clusters
        is_light = self._is_light_endpoint()

        component = "light" if is_light else "switch"
        configs = []

        # LIGHTS: JSON SCHEMA
        if is_light:
            config = {
                "name": self.ep_label(),
                "schema": "json",
            }
            color_modes = []

            if has_color:
                # Get actual capabilities from ColorClusterHandler
                color_handler = self.device.handlers.get((ep, 0x0300)) or self.device.handlers.get(0x0300)

                if color_handler and hasattr(color_handler, '_color_capabilities') and color_handler._color_capabilities:
                    caps = color_handler._color_capabilities
                    if caps & 0x0010:  # COLOR_CAP_COLOR_TEMP
                        color_modes.append("color_temp")
                    if caps & 0x0008:  # COLOR_CAP_XY
                        color_modes.append("xy")
                    if caps & 0x0001:  # COLOR_CAP_HUE_SAT
                        color_modes.append("hs")

                    config["min_mireds"] = getattr(color_handler, '_min_mireds', 153)
                    config["max_mireds"] = getattr(color_handler, '_max_mireds', 500)
                else:
                    # Fallback - assume common capabilities
                    color_modes.extend(["color_temp", "xy"])
                    config["min_mireds"] = 153
                    config["max_mireds"] = 500

            elif has_level:
                color_modes.append("brightness")
            else:
                color_modes.append("onoff")

            config["supported_color_modes"] = color_modes
            config["brightness_scale"] = 254 if has_level else 100
            config["effect"] = True
            config["effect_list"] = ["blink", "breathe", "okay", "channel_change", "finish_effect", "stop_effect"]

            configs.append({
                "component": component,
                "object_id": f"{component}_{ep}" if ep > 1 else component,
                "config": config
            })

        # SWITCHES: TEMPLATE SCHEMA
        else:
            config = {
                "name": self.ep_label() or f"Switch {ep}",
                "payload_on": "ON",
                "payload_off": "OFF",
                "value_template": f"{{{{ value_json.state_{ep} }}}}",
                "command_topic": "CMD_TOPIC_PLACEHOLDER",
                "command_template": f'{{"command": "{{{{ value }}}}", "endpoint": {ep}}}'
            }

            configs.append({"component": component, "object_id": f"{component}_{ep}", "config": config})

            # Add LED brightness control for sockets
            if not is_light and has_level and has_electrical:
                configs.append({
                    "component": "number",
                    "object_id": f"led_brightness_{ep}",
                    "config": {
                        "name": f"LED Brightness {ep}",
                        "entity_category": "diagnostic",
                        "min": 0,
                        "max": 100,
                        "value_template": f"{{{{ value_json.brightness_{ep} }}}}",
                        "command_topic": "CMD_TOPIC_PLACEHOLDER",
                        "command_template": f'{{"command": "brightness", "value": {{{{ value }}}}, "endpoint": {ep}}}'
                    }
                })

            # Add Sonoff Specific Configuration Entities if supported
            if has_sonoff:
                # Example: Work Mode (0=Switch, 1=Turbo/Router) or Detach Relay
                configs.append({
                    "component": "select",
                    "object_id": f"start_up_on_off_{ep}",
                    "config": {
                        "name": f"Start Up Behaviour {ep}",
                        "entity_category": "config",
                        "options": ["OFF", "ON", "TOGGLE", "PREVIOUS"],
                        "value_template": f"{{{{ value_json.startup_behaviour_{ep} }}}}",
                        "command_topic": "CMD_TOPIC_PLACEHOLDER",
                        "command_template": f'{{"command": "startup", "value": "{{{{ value }}}}", "endpoint": {ep}}}'
                    }
                })

        return configs

    # Each returns whether the device took the command, and shows it only then.
    async def turn_on(self) -> bool:
        try:
            in_cluster = self.endpoint.in_clusters.get(0x0006)
            if not in_cluster:
                logger.error(f"[{self.device.ieee}] No OnOff INPUT cluster!")
                return False

            result = await in_cluster.on()
            logger.info(f"[{self.device.ieee}] ON result: {result}")

            if _check_success(result):
                self._update_state(True)
                return True
            else:
                logger.error(f"[{self.device.ieee}] ON FAILED: {result}")

        except Exception as e:
            logger.error(f"[{self.device.ieee}] ON exception: {e}", exc_info=True)
        return False


    async def turn_off(self, transition_time: Optional[int] = None) -> bool:
        """Turn off, optionally with transition via LevelControl."""
        try:
            in_cluster = self.endpoint.in_clusters.get(0x0006)
            if not in_cluster:
                logger.error(f"[{self.device.ieee}] No OnOff INPUT cluster!")
                return False

            if transition_time is not None and 0x0008 in self.endpoint.in_clusters:
                level_cluster = self.endpoint.in_clusters[0x0008]
                result = await level_cluster.move_to_level_with_on_off(0, transition_time)
                logger.info(f"[{self.device.ieee}] OFF with transition: {transition_time/10}s")
            else:
                result = await in_cluster.off()
                logger.info(f"[{self.device.ieee}] OFF (instant)")

            if _check_success(result):
                self._update_state(False)
                return True
            else:
                logger.error(f"[{self.device.ieee}] OFF FAILED: {result}")

        except Exception as e:
            logger.error(f"[{self.device.ieee}] OFF exception: {e}", exc_info=True)
        return False


    async def toggle(self) -> bool:
        try:
            in_cluster = self.endpoint.in_clusters.get(0x0006)
            if not in_cluster:
                logger.error(f"[{self.device.ieee}] No OnOff INPUT cluster!")
                return False

            result = await in_cluster.toggle()
            logger.info(f"[{self.device.ieee}] TOGGLE result: {result}")

            if _check_success(result):
                key = f"on_{self.endpoint.endpoint_id}"
                current = self.device.state.get(key, self.device.state.get("on", False))
                self._update_state(not current)
                return True
            else:
                logger.error(f"[{self.device.ieee}] TOGGLE FAILED: {result}")

        except Exception as e:
            logger.error(f"[{self.device.ieee}] TOGGLE exception: {e}", exc_info=True)
        return False


# LEVEL CONTROL CLUSTER (0x0008)
@register_handler(0x0008)
class LevelControlHandler(ClusterHandler):
    CLUSTER_ID = 0x0008
    REPORT_CONFIG = [("current_level", 1, 300, 5)]
    ATTR_CURRENT_LEVEL = 0x0000

    def attribute_updated(self, attrid: int, value: Any, timestamp=None):
        if attrid == self.ATTR_CURRENT_LEVEL:
            if value is not None and value != 0xFF:
                self._update_level(value)

    def _update_level(self, level):
        pct = round((level / 254) * 100)
        ep_id = self.endpoint.endpoint_id
        updates = {
            f"brightness_{ep_id}": pct,
            f"level_{ep_id}": level
        }
        if ep_id == (primary_onoff_endpoint(self.device) or 1):
            updates["brightness"] = pct
            updates["level"] = level
        self.device.update_state(updates, endpoint_id=ep_id)

    def get_pollable_attributes(self) -> Dict[int, str]:
        return {self.ATTR_CURRENT_LEVEL: "brightness"}

    async def set_level(self, level: int, transition_time: int = 10) -> bool:
        try:
            result = await self.cluster.move_to_level(level, transition_time)
            if _check_success(result):
                self._update_level(level)
                return True
            else:
                logger.error(f"[{self.device.ieee}] SET_LEVEL FAILED: {result}")
        except Exception as e:
            logger.error(f"[{self.device.ieee}] SET_LEVEL exception: {e}", exc_info=True)
        return False

    async def set_brightness_pct(self, percent: int, transition_time: int = 10) -> bool:
        level = round((percent / 100) * 254)
        return await self.set_level(level, transition_time)

    def get_discovery_configs(self) -> List[Dict]:
        # OnOff handler detects LevelControl and adds brightness to light entity
        return []


@register_handler(0x0004)
class GroupsHandler(ClusterHandler):
    CLUSTER_ID = 0x0004

    async def add_to_group(self, gid, name=""): await self.cluster.add(gid, name)

    async def remove_from_group(self, gid): await self.cluster.remove(gid)

    async def get_groups(self):
        res = await self.cluster.get_membership([])
        return res[1] if res else []


@register_handler(0x0005)
class ScenesHandler(ClusterHandler):
    CLUSTER_ID = 0x0005
    ATTR_SCENE_COUNT = 0x0000
    ATTR_CURRENT_SCENE = 0x0001

    async def recall_scene(self, gid, sid): await self.cluster.recall(gid, sid)

    async def store_scene(self, gid, sid): await self.cluster.store(gid, sid)
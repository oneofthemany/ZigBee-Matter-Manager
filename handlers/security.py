"""
Security cluster handlers for Zigbee devices.
Handles: IAS Zone (motion, door/window, smoke, leak sensors)

This is the PRIMARY handler for motion sensors that use IAS Zone cluster (0x0500).
Many sensors (including Philips Hue motion sensors) send motion events via
Zone Status Change Notification commands, NOT via attribute reports.
"""
import asyncio
import logging
from typing import Any, Dict, Optional

from modules import device_ops
from .base import ClusterHandler, register_handler

logger = logging.getLogger("handlers.security")


# IAS Zone Status Bits
class ZoneStatus:
    """IAS Zone Status bitmap values."""
    ALARM1 = 0x0001       # Motion detected / Door open / Alarm triggered
    ALARM2 = 0x0002       # Secondary alarm
    TAMPER = 0x0004       # Tamper detected
    BATTERY_LOW = 0x0008  # Low battery
    SUPERVISION = 0x0010  # Supervision reports
    RESTORE = 0x0020      # Restore reports
    TROUBLE = 0x0040      # Trouble/failure
    AC_MAINS = 0x0080     # AC mains fault
    TEST = 0x0100         # Test mode
    BATTERY_DEFECT = 0x0200  # Battery defect


# IAS Zone Types (ZCL 8.2.2.2.1.3)
ZONE_TYPES = {
    0x0000: "standard_cie",
    0x000D: "motion_sensor",
    0x0015: "contact_switch",
    0x0028: "fire_sensor",
    0x002A: "water_sensor",
    0x002B: "co_sensor",
    0x002C: "personal_emergency",
    0x002D: "vibration_sensor",
    0x010F: "remote_control",
    0x0115: "key_fob",
    0x021D: "keypad",
    0x0225: "standard_warning",
    0x0226: "glass_break",
    0x0229: "security_repeater",
}


@register_handler(0x0500)
class IASZoneHandler(ClusterHandler):
    """
    Handles IAS Zone cluster (0x0500).
    
    This is the CORRECT handler for motion sensors, door/window contacts,
    smoke detectors, and other security sensors.
    
    KEY INSIGHT: Motion sensors send Zone Status Change Notification COMMANDS,
    not attribute reports. This is handled in cluster_command(), not attribute_updated().
    
    Supported devices:
    - Philips Hue Motion Sensor (SML001, SML002, SML003, SML004)
    - Aqara Motion Sensors
    - Samsung SmartThings Motion Sensors
    - Door/Window contacts
    - Smoke/Leak detectors
    """
    CLUSTER_ID = 0x0500

    # IAS Zone Attributes
    ATTR_ZONE_STATE = 0x0000
    ATTR_ZONE_TYPE = 0x0001
    ATTR_ZONE_STATUS = 0x0002
    ATTR_CIE_ADDR = 0x0010
    ATTR_ZONE_ID = 0x0011

    def __init__(self, device, cluster):
        super().__init__(device, cluster)
        self._zone_type = None
        self._zone_id = None
        self._last_status = 0
        self._zone_type_read = None
        
        logger.info(f"[{self.device.ieee}] IAS Zone handler initialized")

    def _known_zone_type(self) -> Optional[int]:
        """The zone's own statement of what it senses, or None until it gives one."""
        if self._zone_type is None:
            try:
                zt = self.cluster.get(self.ATTR_ZONE_TYPE)
            except Exception:
                zt = None    # a cluster stub without a cache
            if zt is not None:
                self._zone_type = int(getattr(zt, "value", zt))
        return self._zone_type

    def _learn_zone_type(self, value) -> None:
        zt = int(getattr(value, "value", value))
        changed = zt != self._zone_type
        self._zone_type = zt
        type_name = ZONE_TYPES.get(zt, f"unknown_0x{zt:04x}")
        self.device.update_state({"zone_type": type_name})
        if changed:
            logger.info(f"[{self.device.ieee}] IAS Zone Type: {type_name}")
            # The device's class follows its zone type (modules/device_class.py).
            if hasattr(self.device, "capabilities"):
                self.device.capabilities._detect_capabilities()

    def _request_zone_type(self) -> None:
        """Read the zone type now: a sleepy device that just sent a frame is awake."""
        if self._zone_type_read is None:
            self._zone_type_read = asyncio.create_task(self._read_zone_type())

    async def _read_zone_type(self) -> None:
        try:
            result = await self.cluster.read_attributes([self.ATTR_ZONE_TYPE])
            zt = (result[0] or {}).get(self.ATTR_ZONE_TYPE) if result else None
            if zt is not None:
                self._learn_zone_type(zt)
        except Exception as e:
            logger.info(f"[{self.device.ieee}] Zone type read failed: {e}")
        finally:
            self._zone_type_read = None

    def cluster_command(self, tsn: int, command_id: int, args):
        """
        Handle IAS Zone cluster commands.
        
        Command 0x00: Zone Status Change Notification
        This is how motion sensors report motion - NOT via attribute updates!
        
        Command 0x01: Zone Enroll Request
        Device wants to enroll with the CIE (coordinator).
        """
        logger.info(f"[{self.device.ieee}] IAS Zone command received: "
                   f"cmd=0x{command_id:02x}, tsn={tsn}, args={args}")

        if command_id == 0x00:
            # Zone Status Change Notification - THIS IS THE MOTION EVENT
            self._handle_zone_status_change(args)

        elif command_id == 0x01:
            # Zone Enroll Request — MUST respond or device won't enrol
            logger.info(f"[{self.device.ieee}] IAS Zone Enroll Request received — responding")
            # Its first argument is the zone type: the device stating what it senses.
            if args:
                try:
                    self._learn_zone_type(args[0])
                except Exception as e:
                    logger.debug(f"[{self.device.ieee}] Enroll request zone type unusable: {e}")
            asyncio.create_task(self._send_enroll_response())
            
        else:
            logger.debug(f"[{self.device.ieee}] Unknown IAS Zone command: 0x{command_id:02x}")

    def _handle_zone_status_change(self, args):
        """
        Process Zone Status Change Notification.
        This is the MAIN method that detects motion events.
        
        Zone Status is a 16-bit bitmap:
        - Bit 0 (0x0001): Alarm 1 - Motion detected OR Door open
        - Bit 1 (0x0002): Alarm 2 - Secondary alarm
        - Bit 2 (0x0004): Tamper
        - Bit 3 (0x0008): Battery low
        - Bit 4 (0x0010): Supervision reports
        - Bit 5 (0x0020): Restore reports
        - Bit 6 (0x0040): Trouble
        - Bit 7 (0x0080): AC (Mains) fault
        """
        try:
            if not args:
                logger.warning(f"[{self.device.ieee}] Empty zone status change args")
                return

            # Extract zone status from args
            # Args format: (zone_status, extended_status, zone_id, delay)
            # or just: (zone_status,) depending on device
            status = args[0]
            
            # Handle zigpy wrapped types
            if hasattr(status, 'value'):
                status = status.value
            elif hasattr(status, '__int__'):
                status = int(status)
            else:
                try:
                    status = int(status)
                except:
                    logger.error(f"[{self.device.ieee}] Cannot parse zone status: {status}")
                    return

            self._last_status = status

            # Parse the status bitmap
            alarm1 = bool(status & ZoneStatus.ALARM1)
            alarm2 = bool(status & ZoneStatus.ALARM2)
            tamper = bool(status & ZoneStatus.TAMPER)
            battery_low = bool(status & ZoneStatus.BATTERY_LOW)
            trouble = bool(status & ZoneStatus.TROUBLE)

            # Build state update based on zone type
            updates = {
                "zone_status": status,
                "tamper": tamper,
                "battery_low": battery_low,
                "trouble": trouble,
            }

            # Only the zone's own type says what Alarm1 means; until it gives one,
            # the alarm is reported as itself and the type is read while it's awake.
            zone_type = self._known_zone_type()
            if zone_type is None:
                self._request_zone_type()

            if zone_type == 0x0015:
                # Contact switch (door/window sensor)
                # Alarm1 = True means OPEN (magnet separated)
                updates["contact"] = not alarm1  # True = closed, False = open
                updates["is_open"] = alarm1
                log_msg = f"OPEN" if alarm1 else "CLOSED"
                
            elif zone_type == 0x000D:
                # Alarm1 = True means MOTION DETECTED
                updates["occupancy"] = alarm1
                updates["motion"] = alarm1
                updates["presence"] = alarm1
                log_msg = "MOTION DETECTED" if alarm1 else "Motion cleared"
                
            elif zone_type == 0x002A:
                # Water/Leak sensor
                updates["water_leak"] = alarm1
                log_msg = "LEAK DETECTED" if alarm1 else "Leak cleared"
                
            elif zone_type == 0x0028:
                # Fire/Smoke sensor
                updates["smoke"] = alarm1
                log_msg = "SMOKE DETECTED" if alarm1 else "Smoke cleared"
                
            elif zone_type == 0x002B:
                # CO sensor
                updates["co_detected"] = alarm1
                log_msg = "CO DETECTED" if alarm1 else "CO cleared"
                
            elif zone_type == 0x002D:
                # Vibration sensor
                updates["vibration"] = alarm1
                log_msg = "VIBRATION" if alarm1 else "Vibration stopped"
                
            else:
                updates["alarm"] = alarm1
                log_msg = f"Alarm: {alarm1}"

            # Update device state
            self.device.update_state(updates)
            
            logger.info(f"[{self.device.ieee}] IAS Zone: {log_msg} "
                       f"(status=0x{status:04x}, tamper={tamper}, battery_low={battery_low})")

        except Exception as e:
            logger.error(f"[{self.device.ieee}] Failed to parse IAS zone status: {e}")
            import traceback
            traceback.print_exc()

    async def _send_enroll_response(self):
        """Send IAS Zone Enroll Response (command 0x00, server->client)."""
        try:
            # enroll_response(enroll_response_code, zone_id)
            # 0 = Success, zone_id = 0 (auto-assign)
            result = await self.cluster.enroll_response(0x00, 0)
            logger.info(f"[{self.device.ieee}] IAS Zone Enroll Response sent: {result}")
        except AttributeError:
            try:
                result = await self.cluster.command(0x00, 0x00, 0)
                logger.info(f"[{self.device.ieee}] IAS Zone Enroll Response sent (fallback): {result}")
            except Exception as e:
                logger.warning(f"[{self.device.ieee}] Enroll response fallback failed: {e}")
        except Exception as e:
            logger.warning(f"[{self.device.ieee}] IAS Zone Enroll Response failed: {e}")

    def attribute_updated(self, attrid: int, value: Any, timestamp: Optional[float] = None):
        """
        Handle IAS Zone attribute updates.
        Zone Status can also be reported via attribute (0x0002).
        """
        try:
            # Handle wrapped types
            if hasattr(value, 'value'):
                value = value.value

            if attrid == self.ATTR_ZONE_TYPE:
                self._learn_zone_type(value)
                
            elif attrid == self.ATTR_ZONE_STATUS:
                # Zone status reported as attribute (some devices do this)
                self._handle_zone_status_change([value])
                
            elif attrid == self.ATTR_ZONE_STATE:
                # Zone state: 0 = not enrolled, 1 = enrolled
                enrolled = bool(value)
                self.device.update_state({"zone_enrolled": enrolled})
                logger.debug(f"[{self.device.ieee}] Zone enrolled: {enrolled}")
                
            elif attrid == self.ATTR_ZONE_ID:
                self._zone_id = value
                logger.debug(f"[{self.device.ieee}] Zone ID: {value}")

        except Exception as e:
            logger.error(f"[{self.device.ieee}] Error processing IAS attribute "
                        f"0x{attrid:04x}: {e}")

    async def configure(self):
        """
        Configure IAS Zone cluster.
        
        This involves:
        1. Binding the cluster
        2. Writing the CIE address (coordinator IEEE) for enrollment
        3. Reading zone type to understand what kind of sensor this is
        """
        try:
            # Bind the cluster
            bound = await self.cluster.bind()
            logger.info(f"[{self.device.ieee}] IAS Zone cluster bound")
            device_ops.step_status("Bind IAS Zone", next(iter(bound or []), 0))

            # Get coordinator IEEE address for CIE enrollment
            try:
                coord = self.device.service.app.get_device(
                    self.device.service.app.state.node_info.ieee
                )
                
                # Write CIE address to enroll the zone
                await self.cluster.write_attributes({
                    'cie_addr': coord.ieee
                })
                logger.info(f"[{self.device.ieee}] IAS Zone enrolled with CIE address")
            except Exception as e:
                logger.warning(f"[{self.device.ieee}] Failed to write CIE address: {e}")
                device_ops.step_missed("Enrol IAS Zone", e)

            # Read zone type to understand what kind of sensor this is
            try:
                result = await self.cluster.read_attributes([
                    self.ATTR_ZONE_TYPE, 
                    self.ATTR_ZONE_STATE
                ])
                if result and result[0]:
                    if self.ATTR_ZONE_TYPE in result[0]:
                        self._learn_zone_type(result[0][self.ATTR_ZONE_TYPE])
            except Exception as e:
                logger.warning(f"[{self.device.ieee}] Failed to read zone type: {e}")
                device_ops.step_missed("Read IAS zone type", e)

            return True
            
        except Exception as e:
            logger.warning(f"[{self.device.ieee}] IAS Zone configuration failed: {e}")
            device_ops.step_missed("Bind IAS Zone", e)
            return False

    def get_attr_name(self, attrid: int) -> str:
        names = {
            self.ATTR_ZONE_STATE: "zone_state",
            self.ATTR_ZONE_TYPE: "zone_type",
            self.ATTR_ZONE_STATUS: "zone_status",
        }
        return names.get(attrid, super().get_attr_name(attrid))

    def get_pollable_attributes(self) -> Dict[int, str]:
        return {
            self.ATTR_ZONE_STATUS: "zone_status",
        }

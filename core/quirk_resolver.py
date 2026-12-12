"""Quirk resolution for zigpy 2.x.

zigpy 2.x applies quirks only through the device resolver passed to
ControllerApplication.new(); without one every device loads as its raw
signature. zhaquirks.setup() fills ZHA's registry (v1 and v2 quirks), so
resolve through that, as ZHA itself does.
"""

import logging

logger = logging.getLogger("core")


def quirk_resolver():
    """Return the resolver to pass as device_resolver, or None if unavailable."""
    try:
        from zha.quirks import DEVICE_REGISTRY
        return DEVICE_REGISTRY.resolve
    except Exception as e:
        logger.error(f"Quirk resolver unavailable, devices load unquirked: {e}")
        return None

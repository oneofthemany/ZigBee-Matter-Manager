"""
zigpy 2.x applies quirks only through the app's device resolver: a real
bellows app (no radio) given the Aqara E1 TRV signature must come back as the
zhaquirks AGL001 class with core.quirk_resolver, and raw without it.
"""

from __future__ import annotations

import asyncio

from harness import Checker

import zhaquirks
import zigpy.types as t
from bellows.zigbee.application import ControllerApplication
from zhaquirks.ikea import IKEA
from zhaquirks.xiaomi.aqara.thermostat_agl001 import AGL001

from core.quirk_resolver import quirk_resolver

IEEE = t.EUI64.convert("54:ef:44:10:00:aa:bb:cc")


AGL001_SIG = ("LUMI", "lumi.airrtc.agl001", 769, (0, 3, 513, 10, 1, 64704), (3, 513, 64704))
# zha-quirks 2.x v2 (QuirkBuilder) quirk: removes LevelControl (8).
OUTLET_SIG = (IKEA, "TRADFRI control outlet", 0x010A, (0, 3, 4, 5, 6, 8, 0x1000), (5, 0x19, 0x20, 0x1000))


def _resolve(resolver, sig=AGL001_SIG):
    manufacturer, model, device_type, inputs, outputs = sig

    async def go():
        app = ControllerApplication({"device": {"path": "/dev/null"}, "database_path": None})
        if resolver is not None:
            app.register_device_resolver(resolver)
        dev = app.add_device(IEEE, 0x1234)
        ep = dev.add_endpoint(1)
        ep.status = ep.status.ZDO_INIT
        ep.profile_id = 260
        ep.device_type = device_type
        for c in inputs:
            ep.add_input_cluster(c)
        for c in outputs:
            ep.add_output_cluster(c)
        dev.manufacturer = manufacturer
        dev.model = model
        return app._finalize_device(dev)
    return asyncio.run(go())


def run() -> Checker:
    c = Checker("quirk_resolver")
    zhaquirks.setup()
    resolver = quirk_resolver()
    c.check("a resolver is available", callable(resolver), resolver)
    raw = _resolve(None)
    c.check("without a resolver zigpy 2.x leaves the device unquirked",
            not isinstance(raw, AGL001), type(raw))
    quirked = _resolve(resolver)
    c.check("with it the Aqara E1 TRV resolves to the zhaquirks AGL001 quirk",
            isinstance(quirked, AGL001), type(quirked))
    c.check("the quirked device keeps its original signature",
            quirked.original_signature.get("endpoints", {}).get(1, {}).get("device_type") == 769,
            quirked.original_signature)
    outlet = _resolve(resolver, OUTLET_SIG)
    c.check("a v2 QuirkBuilder quirk (TRADFRI control outlet) resolves too",
            hasattr(outlet, "_quirk_registry_entry"), type(outlet))
    c.check("and its transform applies: LevelControl is removed",
            8 not in outlet.endpoints[1].in_clusters, sorted(outlet.endpoints[1].in_clusters))
    return c


if __name__ == "__main__":
    raise SystemExit(1 if run().failures else 0)

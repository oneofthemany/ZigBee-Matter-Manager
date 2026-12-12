"""
The classifier against every endpoint zhaquirks describes.

Quirk replacement signatures are the largest curated record of real devices
we have. Named models pin the cases that decided the rule order
(docs/endpoint-classification.md); the sweeps hold the invariants across all
of them, so a new rule that misfiles a family fails here first.
"""

from __future__ import annotations

import io
import logging
from contextlib import redirect_stderr

from harness import Checker

from modules.endpoint_kind import LIGHT, SWITCH, classify

# model -> expected kind for its On/Off EPs
KNOWN = {
    "DM2500ZB":              LIGHT,   # Sinopé wall dimmer: level + metering, 0x0101
    "VZM31-SN":              LIGHT,   # Inovelli dimmer: level + metering, 0x0101
    "lumi.light.acn014":     LIGHT,   # Aqara T1 bulb: colour + metering + multistate
    "SP 240":                SWITCH,  # Innr plug: level + metering, 0x010A
    "SP 120":                SWITCH,  # Innr plug: ZLL plug-in unit
    "TS0001":                SWITCH,  # Tuya relay: on/off only, reports On/Off Light
    "lumi.relay.c2acn01":    SWITCH,  # Aqara dual relay: on/off only, reports Dimmable Light
    "lumi.switch.n1aeu1":    SWITCH,  # Aqara H1 wall switch
    "TRADFRI control outlet": SWITCH,
}


def _kind(ids, prof, dt):
    k = classify(ids, prof, dt)
    return k.kind if k else None


def _quirk_endpoints():
    logging.disable(logging.WARNING)
    with redirect_stderr(io.StringIO()):
        import zhaquirks
        zhaquirks.setup()
        from zhaquirks.legacy import DEVICE_REGISTRY
    for models in DEVICE_REGISTRY.registry_v1.values():
        for model, quirks in models.items():
            for q in quirks:
                rep = getattr(q, "replacement", None) or {}
                for ep in (rep.get("endpoints") or {}).values():
                    ids = {c if isinstance(c, int) else c.cluster_id
                           for c in ep.get("input_clusters") or []}
                    yield str(model), ids, ep.get("profile_id"), ep.get("device_type")


def run() -> Checker:
    c = Checker("quirk_corpus")
    eps = list(_quirk_endpoints())
    c.check("the corpus loaded", len(eps) > 500, len(eps))

    c.section("the devices that decided the rule order")
    corpus_models = {m for m, _ids, _prof, _dt in eps}
    for model, want in KNOWN.items():
        if model not in corpus_models:
            # zha-quirks 2.x rewrote some quirks as v2 QuirkBuilder quirks, which
            # patch the real device instead of carrying a replacement signature,
            # so they aren't in this corpus (VZM31-SN, SP 240 and TRADFRI control
            # outlet as of 2.5.1).
            print(f"    skip {model} (v2 quirk: no replacement signature)")
            continue
        got = {_kind(ids, prof, dt) for m, ids, prof, dt in eps
               if m == model and _kind(ids, prof, dt)}
        c.check(f"{model} is a {want}", got == {want}, got)
    c.check("most of the named devices are still in the corpus",
            len(set(KNOWN) & corpus_models) >= 5, sorted(set(KNOWN) & corpus_models))

    c.section("invariants across every quirk")
    bad = sorted({m for m, ids, prof, dt in eps
                  if 0x0006 in ids and ids.isdisjoint({0x0008, 0x0300, 0x1000})
                  and _kind(ids, prof, dt) == LIGHT})
    c.check("nothing without level, colour or touchlink is a light", not bad, bad[:10])
    bad = sorted({m for m, ids, prof, dt in eps
                  if 0x0006 in ids and 0x0300 in ids
                  and not ids & {0x0201, 0x0102, 0x0101}
                  and _kind(ids, prof, dt) != LIGHT})
    c.check("everything with colour control is a light", not bad, bad[:10])
    bad = sorted({m for m, ids, prof, dt in eps
                  if ids & {0x0201, 0x0102, 0x0101} and classify(ids, prof, dt)})
    c.check("no thermostat, cover or lock endpoint is a light or a switch", not bad, bad[:10])
    claimed = [(m, ids) for m, ids, prof, dt in eps
               if 0x0006 in ids and ids & {0x0201, 0x0102, 0x0101}]
    c.check("that rule is doing real work in the corpus", len(claimed) >= 30, len(claimed))
    return c


if __name__ == "__main__":
    run()

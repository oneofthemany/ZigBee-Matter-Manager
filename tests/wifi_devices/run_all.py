#!/usr/bin/env python3
"""
Run every Shelly, ESPHome and Hue Sync test.

    python3 tests/wifi_devices/run_all.py

No hardware, and no network beyond this machine. The route tests run only where
FastAPI imports, and the sync box tests where the zmm_huesync wheel is
installed; elsewhere they report themselves skipped.
Exits non-zero if anything failed.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

PY_MODULES = ["test_shelly", "test_esphome", "test_lan_routes", "test_huesync", "test_huesync_wiring", "test_hue_stream", "test_hue_bridge", "test_hue_presets", "test_beat_tracker", "test_light_shows", "test_hue_music"]


def main() -> int:
    passed, failures = 0, []
    for name in PY_MODULES:
        print(f"\n{'=' * 62}\n{name}\n{'=' * 62}")
        checker = importlib.import_module(name).run()
        passed += checker.passed
        failures.extend(checker.failures)
    print(f"\n{'=' * 62}")
    print(f"{passed} passed, {len(failures)} failed")
    for f in failures:
        print(f"  FAIL {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""
Run every media test.

    python3 tests/media/run_all.py

No test framework and no network, matching tests/fuel and tests/swarm. Nothing
here imports tidalapi or FastAPI: these exercise the per-user Tidal account
registry, which is plain Python over the filesystem.

Exits non-zero if anything failed.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

PY_MODULES = ["test_tidal_accounts", "test_tidal_owner",
              "test_tidal_routes",
              "test_tidal_manifest_token", "test_tidal_automation",
              "test_tidal_token_refresh", "test_tidal_link_new_user",
              "test_sonos_player", "test_airplay_player",
              "test_zone_reload_probe", "test_zone_reload_fill",
              "test_zone_model_trim",
              "test_zone_trim_graph", "test_zone_align",
              "test_zone_now_playing", "test_zone_members", "test_zone_live_art", "test_zone_probe_sanity", "test_zone_slew_settle", "test_zone_capabilities",
              "test_zone_yield", "test_zone_lock", "test_zone_input", "test_zone_loop", "test_zone_receiver",
              "test_zone_source", "test_zone_join_loop", "test_zone_noisy_sensor", "test_zone_spectrum_watch", "test_zone_sample_batch",
              "test_wiim_panel", "test_zone_radio",
              "test_queue_overlay"]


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

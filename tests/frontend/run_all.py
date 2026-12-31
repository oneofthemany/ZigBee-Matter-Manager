#!/usr/bin/env python3
"""
Run every frontend test.

    python3 tests/frontend/run_all.py

Node scripts that import the shipped static/js modules with stand-in browser
globals. Skipped, not passed, when node isn't installed. Exits non-zero if
anything failed.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
JS_TESTS = ["test_utils.mjs", "test_manager_link.mjs", "test_drive_track.mjs", "test_tab_routing.mjs", "test_sw_cache.mjs", "test_last_devices.mjs", "test_frames_last.mjs", "test_occupancy_tiles.mjs", "test_overview_rows.mjs", "test_vendor_loader.mjs", "test_device_inputs.mjs", "test_tab_loader.mjs", "test_therapy_voices.mjs", "test_esp_serial_browser.mjs", "test_mesh_health.mjs", "test_live_state.mjs", "test_device_state.mjs",
         "test_slider_hold.mjs", "test_slider_screens.mjs", "test_groups_window.mjs", "test_huesync_screens.mjs", "test_hue_music.mjs", "test_lock_buttons.mjs", "test_cover_icon.mjs", "test_setup_missing.mjs", "test_unnamed_advice.mjs"]


def main() -> int:
    if not shutil.which("node"):
        print("SKIPPED: node not installed")
        return 0
    failures = []
    for name in JS_TESTS:
        print(f"\n{'=' * 62}\n{name}\n{'=' * 62}")
        result = subprocess.run(["node", str(HERE / "js" / name)], capture_output=True, text=True)
        print(result.stdout.rstrip() or result.stderr.rstrip())
        if result.returncode != 0:
            failures.append(name)
    print(f"\n{'=' * 62}")
    print(f"{len(JS_TESTS) - len(failures)} of {len(JS_TESTS)} test files passed")
    for f in failures:
        print(f"  FAIL {f}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

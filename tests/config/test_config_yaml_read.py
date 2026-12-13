#!/usr/bin/env python3
"""
modules/config_yaml.read: parse config.yaml only when it changes, hand out
copies callers may edit, and see every kind of write.

    python3 tests/config/test_config_yaml_read.py
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def main() -> int:
    import yaml
    from modules import config_yaml

    failures, passed = [], 0

    def check(label, ok, detail=""):
        nonlocal passed
        if ok:
            passed += 1
            print(f"    ok   {label}")
        else:
            failures.append(label)
            print(f"    FAIL {label}  <- {detail!r}")

    parses = []
    real = yaml.safe_load
    yaml.safe_load = lambda f: parses.append(1) or real(f)
    try:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.yaml"
            check("a missing file reads as {}", config_yaml.read(p) == {})

            p.write_text("security:\n  nuki:\n    poll_interval_seconds: 30\n")
            a = config_yaml.read(p)
            b = config_yaml.read(str(p))
            check("reads the file", a["security"]["nuki"]["poll_interval_seconds"] == 30, a)
            check("an unchanged file is parsed once", len(parses) == 1, len(parses))

            a["security"]["nuki"]["poll_interval_seconds"] = 99
            check("editing a result leaves the cache alone",
                  config_yaml.read(p)["security"]["nuki"]["poll_interval_seconds"] == 30)
            check("each call gets its own copy", a is not b and a["security"] is not b["security"])

            p.write_text("security:\n  nuki:\n    poll_interval_seconds: 45\n")
            check("an in-place write is seen",
                  config_yaml.read(p)["security"]["nuki"]["poll_interval_seconds"] == 45)

            st = os.stat(p)
            tmp = Path(d) / "config.yaml.tmp"
            tmp.write_text("security:\n  nuki:\n    poll_interval_seconds: 60\n")
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, p)
            check("a same-size rename with the old mtime is seen (inode)",
                  config_yaml.read(p)["security"]["nuki"]["poll_interval_seconds"] == 60)

            config_yaml.update_block(p, "security", {"enabled": True})
            check("a write through update_block is seen",
                  config_yaml.read(p)["security"].get("enabled") is True, config_yaml.read(p))

            p.unlink()
            check("a deleted file reads as {} again", config_yaml.read(p) == {})
    finally:
        yaml.safe_load = real

    print(f"\n{passed} passed, {len(failures)} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

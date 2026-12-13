"""
modules/config_yaml.read: parse config.yaml only when it changes, hand out
copies callers may edit, and see every kind of write.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from harness import Checker


def run() -> Checker:
    import yaml
    from modules import config_yaml

    c = Checker("config_yaml.read")
    parses = []
    real = yaml.safe_load
    yaml.safe_load = lambda f: parses.append(1) or real(f)
    try:
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.yaml"
            c.check("a missing file reads as {}", config_yaml.read(p) == {})

            c.section("parse once, hand out copies")
            p.write_text("security:\n  nuki:\n    poll_interval_seconds: 30\n")
            a = config_yaml.read(p)
            b = config_yaml.read(str(p))
            c.check("reads the file", a["security"]["nuki"]["poll_interval_seconds"] == 30, a)
            c.check("an unchanged file is parsed once", len(parses) == 1, len(parses))
            a["security"]["nuki"]["poll_interval_seconds"] = 99
            c.check("editing a result leaves the next read unchanged",
                    config_yaml.read(p)["security"]["nuki"]["poll_interval_seconds"] == 30)
            c.check("two reads share no nested object", a is not b and a["security"] is not b["security"])

            c.section("every kind of write is seen")
            p.write_text("security:\n  nuki:\n    poll_interval_seconds: 45\n")
            c.check("an in-place write",
                    config_yaml.read(p)["security"]["nuki"]["poll_interval_seconds"] == 45)
            st = os.stat(p)
            tmp = Path(d) / "config.yaml.tmp"
            tmp.write_text("security:\n  nuki:\n    poll_interval_seconds: 60\n")
            os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.replace(tmp, p)
            c.check("a same-size rename carrying the old mtime",
                    config_yaml.read(p)["security"]["nuki"]["poll_interval_seconds"] == 60)
            config_yaml.update_block(p, "security", {"enabled": True})
            c.check("a write through update_block",
                    config_yaml.read(p)["security"].get("enabled") is True, config_yaml.read(p))
            p.unlink()
            c.check("deleting the file reads as {} again", config_yaml.read(p) == {})
    finally:
        yaml.safe_load = real
    return c

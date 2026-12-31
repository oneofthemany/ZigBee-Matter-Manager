"""
The house's own colour sets and saved light shows (docs/hue-sync.md, "Light shows").

A show is how a strip follows music: pace, beats between patterns, which patterns in what order,
and colours. Both are kept under an id that outlives a change of name.
"""

import json
import os
import re
import secrets
from pathlib import Path
from typing import Any, Dict, List, Optional

from modules import hue_presets

PATTERNS = {"swap": "Swap", "burst": "Burst", "chase": "Chase", "sweep": "Sweep", "comet": "Comet",
            "collide": "Collide", "ripple": "Ripple", "fireworks": "Fireworks", "meter": "Meter"}
# The numbers: beats from one flash to the next. "glide" is called Flow; saved shows hold the older name.
PACES = ("auto", "glide", "4", "2", "1")
BEATS = (1, 2, 4, 8, 16, 32, 0)                    # before the pattern changes; 0 is never
DEFAULT = {"pace": "auto", "beats": 4, "patterns": list(PATTERNS), "shuffle": False}
FIELDS = (*DEFAULT, "preset")
MOST, LONGEST_NAME = 50, 40


def check(show: Dict[str, Any]) -> Dict[str, Any]:
    """The show, or ValueError."""
    patterns = show["patterns"]
    if show["pace"] not in PACES or isinstance(show["beats"], bool) or show["beats"] not in BEATS or not isinstance(show["shuffle"], bool):
        raise ValueError("No such pace or number of beats")
    if not isinstance(patterns, list) or not patterns or len(set(map(str, patterns))) != len(patterns) or not set(map(str, patterns)) <= set(PATTERNS):
        raise ValueError("Choose at least one pattern")
    if hue_presets.find(show["preset"]) is None:
        raise ValueError("No such colours")
    return {k: show[k] for k in FIELDS}


def _name(name: Any) -> str:
    name = " ".join(str(name or "").split())
    if not 0 < len(name) <= LONGEST_NAME:
        raise ValueError(f"Give it a name of up to {LONGEST_NAME} characters")
    return name


class Library:
    """Colour sets are read by hue_presets.find, wherever a preset's id is taken."""

    def __init__(self, data_dir: Optional[str] = None):
        self._file = Path(data_dir or os.environ.get("ZMM_DATA_DIR", "./data")) / "light_shows.json"
        self.shows: Dict[str, Dict[str, Any]] = {}
        try:
            stored = json.loads(self._file.read_text())
        except (OSError, ValueError):
            stored = {}
        hue_presets.OWN.clear()
        hue_presets.OWN.update(stored.get("sets") or {})
        self.shows.update(stored.get("shows") or {})

    def _save(self) -> None:
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"sets": hue_presets.OWN, "shows": self.shows}, indent=2))
        os.replace(tmp, self._file)

    @staticmethod
    def _key(kind: str, have: Dict[str, Any], key: Optional[str]) -> str:
        if key:
            if key not in have:
                raise ValueError("That no longer exists")
            return key
        if len(have) >= MOST:
            raise ValueError(f"There can be {MOST} at most. Delete one first")
        return f"{kind}-{secrets.token_hex(4)}"

    def save_set(self, name: Any, colours: Any, key: Optional[str] = None) -> str:
        colours = [str(c).lower() for c in colours] if isinstance(colours, list) else []
        if not 2 <= len(colours) <= 7 or len(set(colours)) < 2 or not all(re.fullmatch("#[0-9a-f]{6}", c) for c in colours):
            raise ValueError("Choose 2 to 7 colours, at least two of them different")
        if "#000000" in colours:
            raise ValueError("A light can't show black. Choose another colour")
        name, key = _name(name), self._key("set", hue_presets.OWN, key)
        hue_presets.OWN[key] = {"name": name, "colours": colours}
        self._save()
        return key

    def delete_set(self, key: str, playing: List[str]) -> None:
        """playing: the colours strips are set to."""
        shows = [s["name"] for s in self.shows.values() if s["preset"] == key]
        if shows:
            raise ValueError(f"The show {shows[0]} uses these colours")
        if key in playing:
            raise ValueError("A strip is set to these colours. Choose others for it first")
        if hue_presets.OWN.pop(key, None):
            self._save()

    def save_show(self, name: Any, show: Dict[str, Any], key: Optional[str] = None) -> str:
        name, show, key = _name(name), check(show), self._key("show", self.shows, key)
        self.shows[key] = {"name": name, **show}
        self._save()
        return key

    def delete_show(self, key: str) -> None:
        if self.shows.pop(key, None):
            self._save()

    def show(self, key: Any) -> Dict[str, Any]:
        if key not in self.shows:
            raise ValueError("No such show")
        return check(self.shows[key])

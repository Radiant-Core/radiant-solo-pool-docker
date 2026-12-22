"""Settings changed on the pool's page, kept in a JSON file and applied without a restart."""
import json
import logging
import os
import re

log = logging.getLogger("settings")

NAME_RE = re.compile(r"^[A-Za-z0-9 ._-]{0,32}$")
DEFAULTS = {"name": "", "startDifficulty": 256.0, "fixedDifficulty": False}
# Difficulty 256 suits an IceRiver RX0 at once; vardiff brings a GPU down within minutes.
# An RX0 mines best held at one difficulty, which fixedDifficulty does
START_MIN, START_MAX = 0.001, 1e9


class Settings:
    def __init__(self, path: str, default_start: float, default_fixed: bool = False):
        self.path = path
        self.values = dict(DEFAULTS, startDifficulty=default_start, fixedDifficulty=default_fixed)
        try:
            with open(path) as f:
                saved = json.load(f)
            if self.validate(saved) is None:
                # Files saved before fixedDifficulty existed keep the default
                self.values.update({k: saved[k] for k in DEFAULTS if k in saved})
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            log.warning("Could not read %s (%s); using the defaults", path, e)

    @staticmethod
    def validate(v) -> str | None:
        if not isinstance(v, dict):
            return "Expected the settings as JSON."
        name = v.get("name")
        if not isinstance(name, str) or not NAME_RE.match(name):
            return "The name may have up to 32 letters, digits, spaces, dots, dashes and underscores."
        d = v.get("startDifficulty")
        if not isinstance(d, (int, float)) or isinstance(d, bool) or not START_MIN <= d <= START_MAX:
            return f"The starting difficulty must be a number from {START_MIN:g} to {START_MAX:g}."
        if not isinstance(v.get("fixedDifficulty", False), bool):
            return "Fixed difficulty must be true or false."
        return None

    def save(self, v: dict) -> str | None:
        error = self.validate(v)
        if error:
            return error
        values = {"name": v["name"].strip(), "startDifficulty": float(v["startDifficulty"]),
                  "fixedDifficulty": v.get("fixedDifficulty", False)}
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(values, f)
        os.replace(tmp, self.path)
        self.values = values
        return None

    def coinbase_tag(self) -> bytes:
        name = self.values["name"]
        return f"/radiant-solo/{name}/".encode() if name else b"/radiant-solo/"

    def start_difficulty(self) -> float:
        return self.values["startDifficulty"]

    def fixed_difficulty(self) -> bool:
        return self.values["fixedDifficulty"]

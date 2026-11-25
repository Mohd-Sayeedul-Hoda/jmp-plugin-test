"""Where the add-in keeps its pairing and device id.

JMP runs on Windows and macOS (Linux only for development), so the config
directory follows each platform's convention. JMP_AGENT_CONFIG_DIR overrides it
(tests use that).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


def config_dir() -> Path:
    override = os.environ.get("JMP_AGENT_CONFIG_DIR")
    if override:
        path = Path(override)
    elif sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        path = Path(base) / "Tymeline" / "jmp"
    elif sys.platform == "darwin":
        path = Path.home() / "Library" / "Application Support" / "Tymeline" / "jmp"
    else:
        path = Path.home() / ".config" / "tymeline-jmp"
    path.mkdir(parents=True, exist_ok=True)
    return path


def pairing_path() -> Path:
    return config_dir() / "pairing.json"


def device_id_path() -> Path:
    return config_dir() / "device_id"

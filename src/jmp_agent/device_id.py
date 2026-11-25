"""Stable per-install device id, so a reconnect is the same workstation to the hub."""

from __future__ import annotations

import uuid
from pathlib import Path

from jmp_agent.paths import device_id_path


def get_or_create(path: Path | None = None) -> str:
    dest = path or device_id_path()
    try:
        existing = dest.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except OSError:
        pass
    ident = str(uuid.uuid4())
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(ident + "\n", encoding="utf-8")
    except OSError:
        pass
    return ident

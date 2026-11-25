"""Reconnect delay curve, identical to the AutoCAD and KiCad plugins.

1s, 2s, 4s ... capped at 60s, plus up to 25% jitter so a fleet reconnecting after a
deploy does not stampede the hub.
"""

from __future__ import annotations

import random

BASE_SECONDS = 1
MAX_SECONDS = 60

_RNG = random.Random()


def base_seconds(failed_attempts: int) -> int:
    if failed_attempts <= 1:
        return BASE_SECONDS
    return min(BASE_SECONDS * 2 ** (failed_attempts - 1), MAX_SECONDS)


def delay_seconds(failed_attempts: int, rng: random.Random | None = None) -> float:
    base = base_seconds(failed_attempts)
    return base + (rng or _RNG).uniform(0, base / 4)

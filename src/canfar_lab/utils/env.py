"""Read numeric settings from the environment without failing at import."""

from __future__ import annotations

import os


def env_int(name: str, default: int) -> int:
    """``int($name)``; ``default`` when unset, empty or not an integer.

    These are read when modules import, so a typo such as ``30m`` must not
    stop every command (including the shell profile's ``env export``).
    """
    raw = os.environ.get(name, "").strip()
    try:
        return int(raw) if raw else default
    except ValueError:
        return default

"""Keep the shared ``~/.canfar/config.yaml`` on /arc read-only from the manager.

canfar 1.6 rewrites an older (v2) config file in place the first time it loads
it. Every session of a user shares ``/arc/home/<user>/.canfar/config.yaml``,
so a ray-manager image with a newer canfar silently migrated the file under
sessions still running an older client (review item F10).

When ``CANFAR_LAB_PRIVATE_CONFIG_DIR`` is set (the manager startup sets it to a
pod-local directory), this copies the shared file there, points the canfar
client at the copy, and refreshes the copy when the shared file changes. Any
migration then happens on the copy. Credentials stay where they were: the
copy only refers to the same certificate paths.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ENV = "CANFAR_LAB_PRIVATE_CONFIG_DIR"


def shared_config_path() -> Path:
    return Path(os.environ.get("HOME", str(Path.home()))) / ".canfar" / "config.yaml"


def use_private_canfar_config() -> Path | None:
    """Point the canfar client at a private copy when ``ENV`` is set.

    Returns the private config path, or ``None`` when not enabled. Safe to call
    repeatedly; it re-copies only when the shared file is newer.
    """
    target_dir = os.environ.get(ENV, "").strip()
    if not target_dir:
        return None
    private_dir = Path(target_dir)
    private = private_dir / "config.yaml"
    shared = shared_config_path()
    try:
        private_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(private_dir, 0o700)
        if shared.is_file() and (
            not private.is_file() or shared.stat().st_mtime > private.stat().st_mtime
        ):
            tmp = private.with_name(".config.yaml.tmp")
            shutil.copyfile(shared, tmp)
            os.chmod(tmp, 0o600)
            os.replace(tmp, private)
            # Newer than the source, so the next call does not copy again.
            os.utime(private)
    except OSError:
        return None
    import canfar

    canfar.CONFIG_DIR = private_dir
    canfar.CONFIG_PATH = private
    module = sys.modules.get("canfar.models.config")
    if module is not None and hasattr(module, "CONFIG_PATH"):
        module.CONFIG_PATH = private  # type: ignore[attr-defined]
    return private

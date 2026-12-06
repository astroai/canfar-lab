"""How much of ``$SCRATCH`` this session uses, and how much it may still use.

On CANFAR, ``/scratch`` is a Kubernetes ``emptyDir: {}`` with no
``sizeLimit`` (Skaha's ``skaha.session.commonVolumes`` template), so it lives
on the node's kubelet disk. ``statvfs`` / ``df`` report that whole disk,
shared with every pod on the node (terabytes), not the session's share.

The share is the pod's ``ephemeral-storage`` limit (Skaha's
``deployment.skaha.sessions.maxEphemeralStorage``, chart default ``200Gi``;
the request is ``minEphemeralStorage``, default ``20Gi``). It counts the
``emptyDir``, the container's writable layer and its logs; the kubelet evicts
the pod when the total passes it. Nothing inside the container shows that
limit: ephemeral storage is not a cgroup controller, Skaha sets no variable or
downward-API file for it, and the Skaha session API (``canfar info``) reports
CPU, RAM and GPU only. So:

* ``CANFAR_LAB_SCRATCH_LIMIT`` (bytes, or ``200Gi`` / ``200G``), when an image
  or the user sets it, is the limit. (Skaha could export it with a downward-API
  ``resourceFieldRef: limits.ephemeral-storage``.)
* In a CANFAR session without it, the free figure is withheld: only what this
  session wrote to ``$SCRATCH`` is shown.
* Elsewhere (a laptop, a sized volume), ``statvfs`` is the session's own disk.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

LIMIT_ENV = "CANFAR_LAB_SCRATCH_LIMIT"
#: How long a measured ``du`` total is reused before it is measured again.
FAILED_RETRY_SEC = 30.0
USED_TTL_SEC = 120.0
DU_TIMEOUT_SEC = 300.0  # runs in the background at idle priority

_UNITS = {
    "": 1,
    "k": 1000,
    "m": 1000**2,
    "g": 1000**3,
    "t": 1000**4,
    "ki": 1024,
    "mi": 1024**2,
    "gi": 1024**3,
    "ti": 1024**4,
}
_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]i?)?b?\s*$", re.IGNORECASE)


def parse_size(text: str) -> int | None:
    """``200Gi`` -> bytes (Kubernetes quantities, plus ``200G`` / ``200GB``)."""
    match = _SIZE_RE.match(text or "")
    if not match:
        return None
    unit = (match.group(2) or "").lower()
    value = int(float(match.group(1)) * _UNITS[unit])
    return value if value > 0 else None


def scratch_limit() -> int | None:
    """The session's scratch limit in bytes, when something told us."""
    return parse_size(os.environ.get(LIMIT_ENV, ""))


def _on_canfar() -> bool:
    from canfar_lab.studio import detect_profile

    return detect_profile() == "canfar"


# --------------------------------------------------------------------------
# What this session wrote (du), measured off the request path
# --------------------------------------------------------------------------

_lock = threading.Lock()
_used: dict[str, tuple[float, int | None]] = {}
_running: dict[str, threading.Thread] = {}


def _du_cmd(path: Path) -> list[str]:
    """``du -sxk`` at idle I/O and CPU priority when ``ionice``/``nice`` exist."""
    cmd = ["du", "-sxk", str(path)]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "19", *cmd]
    if shutil.which("ionice"):
        cmd = ["ionice", "-c", "3", *cmd]
    return cmd


def _du_bytes(path: Path) -> int | None:
    """Disk use under *path* on its own filesystem, like the kubelet counts it."""
    try:
        proc = subprocess.run(
            _du_cmd(path),
            capture_output=True,
            text=True,
            timeout=DU_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    # du exits 1 when a subfolder is unreadable but still prints the total.
    first = proc.stdout.split(None, 1)
    try:
        return int(first[0]) * 1024
    except (IndexError, ValueError):
        return None


def _measure(key: str, path: Path) -> None:
    used = _du_bytes(path)
    with _lock:
        if used is None:
            # Keep the last good figure; try again sooner than a full TTL.
            stamp, last = _used.get(key, (0.0, None))
            retry_at = time.monotonic() - USED_TTL_SEC + FAILED_RETRY_SEC
            _used[key] = (retry_at if last is None else max(stamp, retry_at), last)
        else:
            _used[key] = (time.monotonic(), used)
        _running.pop(key, None)


def used_bytes(path: Path, *, wait_sec: float = 2.0) -> int | None:
    """Bytes under *path*; measured in the background, cached ``USED_TTL_SEC``.

    Waits up to *wait_sec* for a fresh measure, then returns the last known
    one (``None`` before the first finishes), so a large ``/scratch`` never
    stalls the Settings page.
    """
    key = str(path)
    with _lock:
        stamp, value = _used.get(key, (0.0, None))
        fresh = bool(stamp) and time.monotonic() - stamp < USED_TTL_SEC
        thread = _running.get(key)
        if not fresh and thread is None:
            thread = threading.Thread(target=_measure, args=(key, path), daemon=True)
            _running[key] = thread
            thread.start()
    if fresh:
        return value
    # Only the very first measure is worth waiting for: afterwards the last
    # figure is shown while a new one runs, so no page request stalls.
    if thread is not None and wait_sec > 0 and not stamp:
        thread.join(wait_sec)
    with _lock:
        return _used.get(key, (0.0, value))[1]


def _forget() -> None:
    """Drop cached measures (tests)."""
    with _lock:
        _used.clear()


# --------------------------------------------------------------------------
# The summary
# --------------------------------------------------------------------------


def scratch_space(
    path: Path | None,
    *,
    on_canfar: bool | None = None,
    limit: int | None = None,
    wait_sec: float = 2.0,
) -> dict[str, Any] | None:
    """Space on the session's scratch disk, without claiming the node's disk.

    ``free`` is ``None`` when it is not known (a CANFAR session with no
    ``CANFAR_LAB_SCRATCH_LIMIT``). ``shared`` says statvfs describes a disk
    bigger than this session's share; ``fs_free`` / ``fs_total`` are that
    disk's figures, for diagnostics only.
    """
    if path is None:
        return None
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    fs_total = st.f_blocks * st.f_frsize
    fs_free = st.f_bavail * st.f_frsize
    limit = limit if limit is not None else scratch_limit()
    on_canfar = _on_canfar() if on_canfar is None else on_canfar
    # Without a limit, a CANFAR session's statvfs is the node's disk (Skaha's
    # emptyDir has no sizeLimit); with one, a bigger disk is not all ours.
    shared = fs_total > limit if limit is not None else on_canfar
    used = used_bytes(path, wait_sec=wait_sec) if shared else None
    free: int | None
    if not shared:
        free = fs_free
    elif limit is not None and used is not None:
        free = max(0, min(fs_free, limit - used))
    else:
        free = None
    if not shared and limit is not None:
        # A volume no bigger than the limit is the session's own.
        used = max(0, fs_total - fs_free)
    return {
        "path": str(path),
        "used": used,
        "free": free,
        "limit": limit,
        "shared": shared,
        "fs_free": fs_free,
        "fs_total": fs_total,
    }

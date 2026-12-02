"""snapshot_parts.run_bounded: timeouts kill the whole process group."""

from __future__ import annotations

import subprocess
import time

import pytest

from canfar_lab.session import snapshot_parts


def test_run_bounded_kills_grandchildren_holding_the_pipe() -> None:
    """A timeout must not hang on output a grandchild still holds (tar | zstd)."""
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        snapshot_parts.run_bounded(["bash", "-c", "sleep 30 & sleep 30"], timeout=0.5)
    assert time.monotonic() - start < 10
    done = snapshot_parts.run_bounded(["bash", "-c", "echo out; echo err >&2"], timeout=10)
    assert (done.returncode, done.stdout, done.stderr) == (0, "out\n", "err\n")

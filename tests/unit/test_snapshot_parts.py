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


def test_run_bounded_reads_output_that_is_not_utf8() -> None:
    """git ls-files -z prints names as raw bytes; a latin-1 name must not crash a save."""
    done = snapshot_parts.run_bounded(
        ["bash", "-c", r"printf 'caf\xe9\0'; printf 'bad \xff\n' >&2"], timeout=10
    )
    assert done.returncode == 0
    assert done.stdout.encode("utf-8", "surrogateescape") == b"caf\xe9\0"
    assert "bad" in done.stderr

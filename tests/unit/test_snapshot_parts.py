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


def test_run_bounded_kills_the_group_on_ctrl_c(tmp_path) -> None:
    """The child runs in its own session, so Ctrl-C never reaches it: we must kill it."""
    import signal

    marker = tmp_path / "late"

    def _interrupt(*_a: object) -> None:
        raise KeyboardInterrupt

    old = signal.signal(signal.SIGALRM, _interrupt)
    signal.setitimer(signal.ITIMER_REAL, 0.3)
    try:
        with pytest.raises(KeyboardInterrupt):
            snapshot_parts.run_bounded(["sh", "-c", f"sleep 1; touch {marker}"], timeout=30)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    time.sleep(1.5)
    assert not marker.exists()


@pytest.mark.parametrize(
    "repo",
    [
        {"remote": "--upload-pack=touch {marker}"},
        {"remote": "-u touch {marker}"},
    ],
)
def test_restore_repo_never_takes_options_from_the_manifest(tmp_path, repo) -> None:
    """A snapshot in a shared folder can be edited by others: its remote is data."""
    marker = tmp_path / "PWNED"
    snap = tmp_path / "snap"
    snap.mkdir()
    entry = {"path": "proj", "branch": "main"}
    entry.update({k: v.format(marker=marker) for k, v in repo.items()})
    out = snapshot_parts.restore_repo(snap, entry, tmp_path / "code" / "proj")
    assert out["status"] == "failed"
    assert not marker.exists()

"""canfar_lab.core.scratch_space: never pass the node's disk off as the session's."""

from __future__ import annotations

import os
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from canfar_lab.core import scratch_space as ss

GIB = 1024**3
TIB = 1024**4


@pytest.fixture(autouse=True)
def fresh_cache() -> Iterator[None]:
    ss._forget()
    yield
    ss._forget()


@pytest.fixture
def node_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    """statvfs of a 7 TiB node disk with 6.5 TiB free (what CANFAR shows)."""
    frsize = 4096
    fake = SimpleNamespace(
        f_frsize=frsize, f_blocks=7 * TIB // frsize, f_bavail=int(6.5 * TIB) // frsize
    )
    monkeypatch.setattr(ss.os, "statvfs", lambda _p: fake)
    monkeypatch.setattr(ss, "_du_bytes", lambda _p: 3 * GIB)


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("200Gi", 200 * GIB),
        ("200G", 200 * 1000**3),
        ("200GB", 200 * 1000**3),
        ("1.5Ti", int(1.5 * TIB)),
        ("1048576", 1048576),
        ("", None),
        ("lots", None),
        ("0", None),
    ],
)
def test_parse_size(text: str, want: int | None) -> None:
    assert ss.parse_size(text) == want


def test_canfar_without_limit_hides_free(tmp_path: Path, node_disk: None) -> None:
    out = ss.scratch_space(tmp_path, on_canfar=True, limit=None)
    assert out is not None
    assert out["shared"] and out["free"] is None
    assert out["used"] == 3 * GIB
    assert out["fs_free"] > 6 * TIB  # kept for diagnostics, never as "free"


def test_limit_gives_free_as_limit_minus_used(tmp_path: Path, node_disk: None) -> None:
    out = ss.scratch_space(tmp_path, on_canfar=True, limit=200 * GIB)
    assert out is not None
    assert out["shared"] and out["free"] == 197 * GIB and out["limit"] == 200 * GIB


def test_limit_from_env(tmp_path: Path, node_disk: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ss.LIMIT_ENV, "50Gi")
    out = ss.scratch_space(tmp_path, on_canfar=True)
    assert out is not None and out["free"] == 47 * GIB


def test_laptop_uses_statvfs(tmp_path: Path, node_disk: None) -> None:
    out = ss.scratch_space(tmp_path, on_canfar=False, limit=None)
    assert out is not None
    assert not out["shared"] and out["free"] == int(6.5 * TIB) // 4096 * 4096


def test_small_volume_under_limit_is_the_sessions_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = SimpleNamespace(f_frsize=1024, f_blocks=10 * GIB // 1024, f_bavail=4 * GIB // 1024)
    monkeypatch.setattr(ss.os, "statvfs", lambda _p: fake)
    out = ss.scratch_space(tmp_path, on_canfar=True, limit=200 * GIB)
    assert out is not None
    assert not out["shared"] and out["free"] == 4 * GIB and out["used"] == 6 * GIB


def test_missing_path() -> None:
    assert ss.scratch_space(None) is None
    assert ss.scratch_space(Path("/no/such/scratch-astroai")) is None


def test_used_bytes_measures_real_tree(tmp_path: Path) -> None:
    (tmp_path / "blob").write_bytes(os.urandom(256 * 1024))
    used = ss.used_bytes(tmp_path, wait_sec=30)
    assert used is not None and used >= 256 * 1024


def test_used_bytes_is_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Path] = []
    monkeypatch.setattr(ss, "_du_bytes", lambda p: calls.append(p) or 42)
    assert ss.used_bytes(tmp_path, wait_sec=5) == 42
    assert ss.used_bytes(tmp_path, wait_sec=5) == 42
    assert len(calls) == 1


def test_session_info_header_does_not_claim_node_disk(
    tmp_path: Path, node_disk: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.web import server

    monkeypatch.setenv("SCRATCH", str(tmp_path))
    monkeypatch.setenv("skaha_sessionid", "zb6c8fny")
    info = server.session_info()
    assert info["scratch_free"] is None and info["scratch_shared"]
    assert info["scratch_used"] == 3 * GIB and info["scratch_limit"] is None
    monkeypatch.setenv(ss.LIMIT_ENV, "200Gi")
    ss._forget()
    assert server.session_info()["scratch_free"] == 197 * GIB


def test_studio_status_text() -> None:
    from canfar_lab.cli.studio import _scratch_text

    assert _scratch_text({"scratch_free_gb": 12.0}) == "12.0 GB free"
    assert _scratch_text({"scratch_free_gb": 5.0, "scratch_limit_gb": 20.0}) == (
        "5.0 GB free of 20.0 GB"
    )
    assert "limit not visible" in _scratch_text({"scratch_free_gb": None, "scratch_used_gb": 3.0})
    assert _scratch_text({}) == "unknown"


def test_a_failed_measure_keeps_the_last_figure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ss._forget()
    values = iter([42, None])
    monkeypatch.setattr(ss, "_du_bytes", lambda _p: next(values))
    assert ss.used_bytes(tmp_path, wait_sec=5) == 42
    monkeypatch.setattr(ss.time, "monotonic", lambda: 1e12)  # the figure is stale
    ss._measure(str(tmp_path), tmp_path)  # du times out: None
    assert ss._used[str(tmp_path)][1] == 42
    ss._forget()


def test_only_the_first_measure_is_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ss._forget()
    ss._used[str(tmp_path)] = (1.0, 7)  # an old figure exists
    started = []

    def slow(_p: Path) -> int:
        started.append(1)
        time.sleep(1.5)
        return 9

    monkeypatch.setattr(ss, "_du_bytes", slow)
    t0 = time.monotonic()
    assert ss.used_bytes(tmp_path, wait_sec=5) == 7
    assert time.monotonic() - t0 < 1.0
    ss._running.pop(str(tmp_path), None)
    ss._forget()

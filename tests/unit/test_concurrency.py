"""Concurrency primitives: atomic writes, path locks, shared-home safety."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

import pytest

from canfar_lab.agent.agent_targets import McpTarget, _read_config, _write_config
from canfar_lab.core.pathlock import path_lock
from canfar_lab.errors import LabError
from canfar_lab.utils.json_utils import write_json


def test_write_json_is_atomic_and_parseable(tmp_path: Path) -> None:
    target = tmp_path / "mcp.json"
    errors: list[Exception] = []

    def _writer(n: int) -> None:
        for i in range(25):
            try:
                write_json(target, {"mcpServers": {f"srv-{n}-{i}": {"command": "x"}}})
                data = json.loads(target.read_text(encoding="utf-8"))
                assert isinstance(data.get("mcpServers"), dict)
            except Exception as exc:  # noqa: BLE001 — collect for assertion
                errors.append(exc)

    threads = [threading.Thread(target=_writer, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    final = json.loads(target.read_text(encoding="utf-8"))
    assert final["mcpServers"]


def test_path_lock_excludes_second_holder(tmp_path: Path) -> None:
    lock = tmp_path / "control.lock"
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def _first() -> None:
        with path_lock(lock, timeout=1):
            order.append("first")
            entered.set()
            release.wait(timeout=5)

    t = threading.Thread(target=_first)
    t.start()
    entered.wait(timeout=5)
    with pytest.raises(LabError), path_lock(lock, timeout=0.3):
        order.append("second")
    release.set()
    t.join(timeout=5)
    assert order == ["first"]
    assert not lock.exists(), "lock must be released on exit"


def test_path_lock_breaks_stale_lock_from_dead_pid(tmp_path: Path) -> None:
    lock = tmp_path / "stale.lock"
    lock.write_text("999999 0\n", encoding="utf-8")  # pid almost certainly dead
    with path_lock(lock, timeout=1):
        pass


def test_path_lock_other_host_not_stale_by_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cross-pod locks on shared home must not look dead via local os.kill."""
    import time

    from canfar_lab.core import pathlock

    monkeypatch.setattr(pathlock, "_hostname", lambda: "pod-a")
    lock = tmp_path / "remote.lock"
    lock.write_text(f"pod-b 1 {time.time()}\n", encoding="utf-8")
    with pytest.raises(LabError), path_lock(lock, timeout=0.2):
        pass


def test_merge_mcp_config_roundtrip_yaml_and_json(tmp_path: Path) -> None:
    json_target = McpTarget("cursor", ".cursor/mcp.json")
    yaml_target = McpTarget("hermes", ".hermes/config.yaml", key="extensions", fmt="yaml")
    jpath = tmp_path / json_target.relpath
    ypath = tmp_path / yaml_target.relpath
    _write_config(jpath, {"mcpServers": {"a": {"command": "x"}}}, json_target.fmt)
    _write_config(ypath, {"extensions": {"b": {"command": "y"}}}, yaml_target.fmt)
    assert _read_config(jpath, json_target.fmt)["mcpServers"]["a"]["command"] == "x"
    assert _read_config(ypath, yaml_target.fmt)["extensions"]["b"]["command"] == "y"
    json_target = McpTarget("cursor", ".cursor/mcp.json")
    yaml_target = McpTarget("hermes", ".hermes/config.yaml", key="extensions", fmt="yaml")
    jpath = tmp_path / json_target.relpath
    ypath = tmp_path / yaml_target.relpath
    _write_config(jpath, {"mcpServers": {"a": {"command": "x"}}}, json_target.fmt)
    _write_config(ypath, {"extensions": {"b": {"command": "y"}}}, yaml_target.fmt)
    assert _read_config(jpath, json_target.fmt)["mcpServers"]["a"]["command"] == "x"
    assert _read_config(ypath, yaml_target.fmt)["extensions"]["b"]["command"] == "y"


def test_stale_takeover_never_deletes_a_fresh_lock(tmp_path: Path) -> None:
    """Two waiters judged the same lock stale; the first already replaced it
    with its own fresh lock. The second waiter's takeover must leave it."""
    import os
    import time

    from canfar_lab.core import pathlock

    lock = tmp_path / "race.lock"
    lock.write_text("999999 0\n", encoding="utf-8")
    judged = pathlock._snapshot(lock)
    # Waiter A wins: removes the stale file and writes its own fresh lock.
    lock.unlink()
    fresh = f"{pathlock._hostname()} {os.getpid()} {time.time()}\n"
    lock.write_text(fresh, encoding="utf-8")
    # Waiter B acts on its earlier (stale) judgement.
    pathlock._break_stale(lock, judged)
    assert lock.read_text(encoding="utf-8") == fresh
    assert [p.name for p in tmp_path.iterdir()] == ["race.lock"]
    # The judged file itself is removed.
    stale_judged = pathlock._snapshot(lock)
    pathlock._break_stale(lock, stale_judged)
    assert not lock.exists()


def test_empty_lock_is_not_stale_while_holder_writes(tmp_path: Path) -> None:
    """An O_EXCL file whose holder has not written its line yet is not stale."""
    import os
    import time

    from canfar_lab.core import pathlock

    lock = tmp_path / "new.lock"
    lock.touch()
    assert pathlock._lock_is_stale(lock) is False
    old = time.time() - 60
    os.utime(lock, (old, old))
    assert pathlock._lock_is_stale(lock) is True


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_a_stale_lock_that_cannot_be_moved_is_an_error_not_a_spin(tmp_path: Path) -> None:
    """Past the deadline, a stale lock whose rename fails used to busy-loop forever."""
    import socket
    import subprocess
    import sys

    locked = tmp_path / "locked"
    locked.mkdir()
    lock = locked / "x.lock"
    lock.write_text(f"{socket.gethostname()} 999999 {1.0}\n", encoding="utf-8")
    locked.chmod(0o555)
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from canfar_lab.core.pathlock import path_lock\n"
        "from canfar_lab.errors import LabError\n"
        "try:\n"
        f"    with path_lock(Path({str(lock)!r}), timeout=0.2):\n"
        "        sys.exit(3)\n"
        "except LabError:\n"
        "    sys.exit(0)\n"
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-c", code],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src")},
            timeout=30,
            check=False,
        )
    finally:
        locked.chmod(0o755)
    assert proc.returncode == 0


@pytest.mark.parametrize("value", ["", "30m", "abc"])
def test_bad_lock_timeout_env_does_not_break_import(value: str) -> None:
    import subprocess
    import sys

    proc = subprocess.run(
        [sys.executable, "-c", "import canfar_lab.core.pathlock as p; print(p.LOCK_TIMEOUT_SEC)"],
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[2] / "src"),
            "CANFAR_LAB_LOCK_TIMEOUT": value,
            "CANFAR_LAB_LOCK_STALE_AGE": value,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "30"

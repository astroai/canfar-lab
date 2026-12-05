"""`--json` always puts one JSON document on stdout, even when a command fails."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canfar_lab.cli.main import app
from canfar_lab.errors import LabError

runner = CliRunner()


@pytest.fixture(autouse=True)
def _home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("WORK", str(tmp_path / "work"))
    for name in ("CANFAR_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL", "RAY_ADDRESS"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def _json(argv: list[str]) -> tuple[int, dict]:
    res = runner.invoke(app, argv)
    return res.exit_code, json.loads(res.stdout)


def test_error_printed_then_exit_still_gives_json() -> None:
    """`resume` prints an error and exits 1 without JSON of its own."""
    code, data = _json(["--json", "resume", "no-such-save"])
    assert code == 1
    assert data["ok"] is False
    assert "Save not found" in data["error"]


def test_escaped_lab_error_is_json_and_exit_1(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise LabError("disk is read-only", hint="free some space")

    monkeypatch.setattr("canfar_lab.cli.config.config_file_path", boom)
    code, data = _json(["--json", "config", "path"])
    assert code == 1
    assert data == {
        "ok": False,
        "error": "disk is read-only",
        "exit_code": 1,
        "hint": "free some space",
    }
    # Without --json: a one-line error, not a traceback.
    res = runner.invoke(app, ["config", "path"])
    assert res.exit_code == 1
    assert "disk is read-only" in res.stderr
    assert not isinstance(res.exception, LabError)


def test_usage_error_under_json_is_json() -> None:
    code, data = _json(["--json", "sync", "watch", "--session", "--desk"])
    assert code == 2
    assert "mutually exclusive" in data["error"]


def test_unexpected_exception_still_yields_json(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise FileNotFoundError(2, "No such file or directory")

    monkeypatch.setattr("canfar_lab.cli.config.config_file_path", boom)
    res = runner.invoke(app, ["--json", "config", "path"])
    assert res.exit_code == 1
    assert json.loads(res.stdout)["error"].startswith("FileNotFoundError")


def test_subcommand_json_flag_counts_too() -> None:
    res = runner.invoke(app, ["config", "workspace", "path", "--json"])
    assert isinstance(json.loads(res.stdout), dict)  # even a usage error
    code, data = _json(["config", "show", "--json"])
    assert code == 0 and isinstance(data, dict)


def test_successful_json_is_not_doubled() -> None:
    code, data = _json(["--json", "config", "path"])
    assert code == 0
    assert data["ok"] is True and data["path"].endswith("config.yaml")


def test_workspace_without_subcommand_shows_it() -> None:
    res = runner.invoke(app, ["--json", "config", "workspace"])
    assert res.exit_code == 0, res.output
    assert "code_path" in json.loads(res.stdout)


def test_sync_status_honours_root_json_and_all(tmp_path: Path) -> None:
    root = tmp_path / "src"
    repo = root / "me" / "thesis"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    code, data = _json(["--json", "sync", "status", "--root", str(root), "--all"])
    assert code == 0
    names = [r["name"] for r in data["repos"]]
    assert "me/thesis" in names
    row = next(r for r in data["repos"] if r["name"] == "me/thesis")
    assert row["exists"] is True
    code, data = _json(["--json", "sync", "status", "--root", str(root)])
    assert "me/thesis" not in [r["name"] for r in data["repos"]]


def test_cluster_status_without_manager_is_exit_1_json() -> None:
    """No manager used to be a usage error (exit 2) via typer.BadParameter."""
    code, data = _json(["--json", "cluster", "status"])
    assert code == 1
    assert "No running Ray cluster found" in data["error"]


def test_cluster_status_unreachable_manager_is_an_error_not_a_traceback() -> None:
    res = runner.invoke(
        app, ["--json", "cluster", "status", "--address", "http://127.0.0.1:9/dashboard"]
    )
    assert res.exit_code == 1
    assert json.loads(res.stdout)["ok"] is False


def test_agent_update_dry_run_prints_json() -> None:
    code, data = _json(["--json", "--dry-run", "agent", "update"])
    assert code == 0
    assert data["ok"] is True and data["dry_run"] is True


def test_deleted_working_directory_is_a_clean_error(tmp_path: Path) -> None:
    """A shell left in a removed folder gets a message, not a traceback."""
    import os
    import sys

    gone = tmp_path / "gone"
    gone.mkdir()
    code = (
        "import os, sys; os.chdir(sys.argv[1]); os.rmdir(sys.argv[1]); "
        "sys.argv = ['canfar-lab', '--json', 'status']; "
        "from canfar_lab.cli.main import main_entry; main_entry()"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code, str(gone)],
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "HOME": str(tmp_path)},
    )
    assert proc.returncode == 1
    assert "Traceback" not in proc.stderr
    doc = json.loads(proc.stdout)
    assert doc["ok"] is False and "folder" in doc["error"]

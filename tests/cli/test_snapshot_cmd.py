"""`canfar lab save` / `canfar lab resume`: session snapshots from the shell."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canfar_lab.cli.main import app
from canfar_lab.config.settings import get_settings

runner = CliRunner()

pytestmark = pytest.mark.skipif(
    not (shutil.which("tar") and shutil.which("zstd") and shutil.which("git")),
    reason="needs tar, zstd and git",
)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch = tmp_path / "scratch"
    (scratch / "src" / "proj").mkdir(parents=True)
    (scratch / "src" / "proj" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (scratch / "src" / "proj" / "pixi.toml").write_text("[workspace]\n", encoding="utf-8")
    monkeypatch.setenv("SCRATCH", str(scratch))
    monkeypatch.setenv("USER", "tester")
    monkeypatch.setenv("CANFAR_LAB_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    get_settings.cache_clear()
    return scratch / "src"


def _ok(args: list[str]) -> str:
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    return result.output


def test_save_list_resume_round_trip(session: Path) -> None:
    out = _ok(["save", "first"])
    assert "Saved “first”: 1 project and 1 environment." in out
    assert "canfar lab resume" in out
    rows = json.loads(_ok(["save", "--list", "--json"]))
    assert rows[0]["type"] == "snapshot" and rows[0]["name"] == "first"
    assert rows[0]["summary"]["envs"] == 1
    assert "first — saved today" in _ok(["resume", "--list"])

    shutil.rmtree(session / "proj")
    out = _ok(["resume"])  # newest
    assert "Resumed “first”" in out and "pixi install" in out
    assert (session / "proj" / "a.py").is_file()
    again = json.loads(_ok(["resume", "--last", "--json"]))
    assert again["skipped"] == ["proj"]
    replaced = json.loads(_ok(["resume", "first", "--yes", "--json"]))
    assert replaced["replaced"] == ["proj"]


def test_resume_errors(session: Path) -> None:
    result = runner.invoke(app, ["resume"])
    assert result.exit_code == 1 and "No snapshots yet" in result.output
    _ok(["save", "one"])
    result = runner.invoke(app, ["resume", "one", "--last"])
    assert result.exit_code == 1 and "not both" in result.output


def test_dry_runs_write_nothing(session: Path, tmp_path: Path) -> None:
    assert "would save a snapshot" in _ok(["--dry-run", "save"])
    assert not (tmp_path / "snaps").exists()
    _ok(["save", "s"])
    assert "would resume “s”" in _ok(["--dry-run", "resume"])
    data = json.loads(_ok(["--dry-run", "--json", "save"]))
    assert data["dry_run"]


def test_save_to_and_resume_from_another_folder(session: Path, tmp_path: Path) -> None:
    group = tmp_path / "projects" / "g"
    data = json.loads(_ok(["save", "team", "--to", str(group), "--json", "--no-chats"]))
    assert Path(data["path"]) == group / "team"
    shutil.rmtree(session / "proj")
    _ok(["resume", "--from", str(group / "team")])
    assert (session / "proj" / "a.py").is_file()
    assert "team" in _ok(["resume", "--list", "--from", str(group)])


def test_old_env_only_saves_still_resume(session: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(session / "proj")
    out = _ok(["save", "envy", "--env-only"])
    assert "Saved 'envy'" in out
    rows = json.loads(_ok(["save", "--list", "--json"]))
    assert [r["type"] for r in rows] == ["env"]
    assert "environment only" in _ok(["save", "--list"])
    from canfar_lab.core import project

    calls: list[Path] = []
    monkeypatch.setattr(project, "restore_env", lambda _save, dest: calls.append(dest))
    target = session.parent / "restored"
    out = _ok(["resume", "envy", "--to", str(target)])
    assert "Restored in" in out and calls == [target]


def test_save_list_rejects_env_only(session: Path) -> None:
    result = runner.invoke(app, ["save", "--list", "--env-only"])
    assert result.exit_code == 1


def test_save_with_nothing_fails_clearly(session: Path) -> None:
    shutil.rmtree(session / "proj")
    result = runner.invoke(app, ["save"])
    assert result.exit_code == 1 and "Nothing to save" in result.output

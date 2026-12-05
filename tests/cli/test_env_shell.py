from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from canfar_lab.cli.main import app


def test_env_export(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WORK", str(tmp_path))
    runner = CliRunner()
    result = runner.invoke(app, ["env", "export", "--no-ensure"])
    assert result.exit_code == 0
    assert "CANFAR_LAB_BIN_DIR" in result.stdout
    assert "export WORK=" in result.stdout
    assert "export SRCDIR=" in result.stdout


def test_env_export_json(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("WORK", str(tmp_path))
    runner = CliRunner()
    result = runner.invoke(app, ["env", "export", "--no-ensure", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert isinstance(data, dict)
    assert data["WORK"] == str(tmp_path)
    assert data["SRCDIR"] == str(tmp_path)
    assert data["CANFAR_LAB_BIN_DIR"]


def test_env_export_json_global_flag(tmp_path: Path, monkeypatch) -> None:
    """The root `--json` flag must also produce JSON output (merge_opts)."""
    monkeypatch.setenv("WORK", str(tmp_path))
    runner = CliRunner()
    result = runner.invoke(app, ["--json", "env", "export", "--no-ensure"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert data["WORK"] == str(tmp_path)


def test_env_export_json_no_shell_syntax(tmp_path: Path, monkeypatch) -> None:
    """JSON mode must not emit `export KEY=...` lines."""
    monkeypatch.setenv("WORK", str(tmp_path))
    runner = CliRunner()
    result = runner.invoke(app, ["env", "export", "--no-ensure", "--json"])
    assert result.exit_code == 0
    assert "export " not in result.stdout


def test_env_export_json_matches_shell_values(tmp_path: Path, monkeypatch) -> None:
    """JSON and shell exports must carry identical resolved values."""
    monkeypatch.setenv("WORK", str(tmp_path))
    runner = CliRunner()
    shell = runner.invoke(app, ["env", "export", "--no-ensure"])
    js = runner.invoke(app, ["env", "export", "--no-ensure", "--json"])
    assert shell.exit_code == 0 and js.exit_code == 0
    data = json.loads(js.stdout)
    # Parse `export KEY=VALUE` lines and compare a few resolved keys.
    shell_env = {}
    for line in shell.stdout.splitlines():
        if line.startswith("export "):
            _, assignment = line.split("export ", 1)
            key, _, val = assignment.partition("=")
            shell_env[key] = val.strip("'\"")
    # Same key set in both modes, and identical values for the resolved paths.
    assert set(data) == set(shell_env)
    for key in (
        "SRCDIR",
        "WORK",
        "CANFAR_LAB_BIN_DIR",
        "CANFAR_LAB_RUNTIME_ROOT",
        "XDG_CACHE_HOME",
    ):
        assert data[key] == shell_env[key], f"{key} differs between JSON and shell export"


def test_env_install_shell_removed(tmp_path: Path) -> None:
    """install-shell moved to image builds — not an in-session command anymore."""
    runner = CliRunner()
    result = runner.invoke(app, ["env", "install-shell", str(tmp_path / "shell")])
    assert result.exit_code == 2  # usage error: unknown command


def test_env_export_includes_persisted_ray_address(tmp_path, monkeypatch) -> None:
    """A persisted connect-url shows up as CANFAR_RAY_JOBS_ADDRESS."""
    monkeypatch.setenv("WORK", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CANFAR_RAY_JOBS_ADDRESS", raising=False)
    monkeypatch.delenv("RAY_DASHBOARD_URL", raising=False)

    def _boom() -> tuple[None, bool]:
        raise AssertionError("env export must not call live canfar discovery")

    for name in ("_live_manager_connect", "_live_manager_lookup"):
        monkeypatch.setattr(f"canfar_workload.dashboard.{name}", _boom)
    url = tmp_path / ".canfar" / "lab" / "ray" / "clusters" / "default" / "connect-url"
    url.parent.mkdir(parents=True)
    url.write_text("https://mgr.example/", encoding="utf-8")
    runner = CliRunner()
    shell = runner.invoke(app, ["env", "export", "--no-ensure"])
    assert shell.exit_code == 0
    assert "CANFAR_RAY_JOBS_ADDRESS=https://mgr.example/dashboard" in shell.stdout
    as_json = runner.invoke(app, ["env", "export", "--no-ensure", "--json"])
    data = json.loads(as_json.stdout)
    assert data["CANFAR_RAY_JOBS_ADDRESS"] == "https://mgr.example/dashboard"


def test_env_export_skips_live_manager_discovery(tmp_path, monkeypatch) -> None:
    """Shell export must not block on canfar ps; live discovery is for jobs."""
    monkeypatch.setenv("WORK", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CANFAR_RAY_JOBS_ADDRESS", raising=False)
    monkeypatch.delenv("RAY_DASHBOARD_URL", raising=False)

    def _boom() -> tuple[None, bool]:
        raise AssertionError("env export must not call live canfar discovery")

    for name in ("_live_manager_connect", "_live_manager_lookup"):
        monkeypatch.setattr(f"canfar_workload.dashboard.{name}", _boom)
    runner = CliRunner()
    result = runner.invoke(app, ["env", "export", "--no-ensure", "--json"])
    assert result.exit_code == 0
    assert "CANFAR_RAY_JOBS_ADDRESS" not in json.loads(result.stdout)


def test_env_export_without_ray_state_has_no_ray_address(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("WORK", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CANFAR_RAY_JOBS_ADDRESS", raising=False)
    monkeypatch.delenv("RAY_DASHBOARD_URL", raising=False)

    def _boom() -> tuple[None, bool]:
        raise AssertionError("should not live-discover")

    for name in ("_live_manager_connect", "_live_manager_lookup"):
        monkeypatch.setattr(f"canfar_workload.dashboard.{name}", _boom)
    runner = CliRunner()
    result = runner.invoke(app, ["env", "export", "--no-ensure", "--json"])
    assert result.exit_code == 0
    assert "CANFAR_RAY_JOBS_ADDRESS" not in json.loads(result.stdout)


def test_env_export_rotates_a_large_boot_log(tmp_path: Path, monkeypatch) -> None:
    """profile.sh appends to ~/.canfar/lab/boot.log on /arc home in every shell.

    The `env export` the profile already runs rotates it past ~256 KB, keeping
    one `.1` backup, so the shared home stops growing without an extra fork.
    """
    from canfar_lab.shell.session_env import BOOT_LOG_MAX_BYTES

    home = tmp_path / "home"
    lab = home / ".canfar" / "lab"
    lab.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CANFAR_LAB_CONFIG_DIR", raising=False)
    monkeypatch.setenv("WORK", str(tmp_path))
    log, backup = lab / "boot.log", lab / "boot.log.1"
    backup.write_text("oldest\n")
    big = "x" * (BOOT_LOG_MAX_BYTES + 1)
    log.write_text(big)

    runner = CliRunner()
    assert runner.invoke(app, ["env", "export", "--no-ensure"]).exit_code == 0
    assert not log.exists()
    assert backup.read_text() == big  # one backup only: the older one is gone

    log.write_text("small\n")
    assert runner.invoke(app, ["env", "export", "--no-ensure"]).exit_code == 0
    assert log.read_text() == "small\n"
    assert backup.read_text() == big


def test_boot_log_rotation_follows_the_profile_config_dir(tmp_path: Path, monkeypatch) -> None:
    from canfar_lab.shell.session_env import BOOT_LOG_MAX_BYTES, rotate_boot_log

    custom = tmp_path / "cfg"
    custom.mkdir()
    monkeypatch.setenv("CANFAR_LAB_CONFIG_DIR", str(custom))
    (custom / "boot.log").write_bytes(b"y" * (BOOT_LOG_MAX_BYTES + 10))
    rotate_boot_log()
    assert (custom / "boot.log.1").stat().st_size == BOOT_LOG_MAX_BYTES + 10
    rotate_boot_log()  # nothing left to rotate: no error
    assert not (custom / "boot.log").exists()

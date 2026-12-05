"""Unit tests for CANFAR Studio launcher helpers."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canfar_lab import studio as studio_mod
from canfar_lab import studio_profile as sp
from canfar_lab.cli.main import app
from canfar_lab.errors import LabError
from canfar_lab.studio_layer import config_row, merge_patch_field

runner = CliRunner()


def test_laptop_studio_serves_the_sync_dock() -> None:
    from canfar_lab.cli.studio import studio_listen_plan

    laptop = studio_listen_plan("laptop", 3080)
    assert laptop == {"desk": True, "url_port": 3080, "dsh_port": 3081}
    session = studio_listen_plan("canfar", 3080)
    assert session == {"desk": False, "url_port": 3080, "dsh_port": 3080}


def test_port_probe_sees_a_listener() -> None:
    from canfar_lab.studio_doctor import _port_free

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    port = sock.getsockname()[1]
    try:
        assert _port_free(port) is False
    finally:
        sock.close()
    assert _port_free(port) is True


def test_detect_profile_laptop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("skaha_sessionid", raising=False)
    monkeypatch.delenv("SKAHA_SESSIONID", raising=False)
    monkeypatch.delenv("ASTROAI_SESSION_KIND", raising=False)
    assert studio_mod.detect_profile() == "laptop"


def test_detect_profile_canfar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("skaha_sessionid", "abc")
    assert studio_mod.detect_profile() == "canfar"


def _stub_bench(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("canfar_lab.agent.review_bench.ensure_review_bench", lambda *a, **k: False)
    monkeypatch.setattr("canfar_lab.agent.review_bench.ensure_dsh_dotenv", lambda *a, **k: {})
    monkeypatch.setattr("canfar_lab.agent.review_bench.ensure_dsh_settings", lambda *a, **k: [])
    monkeypatch.setattr(
        "canfar_lab.agent.support.fetch_openai_compat_model_ids",
        lambda *_args, **_kwargs: (),
    )
    monkeypatch.setattr(
        "canfar_lab.studio_skills.fetch_canfar_skill_files",
        lambda **_kwargs: None,
    )


def test_prepare_studio_writes_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("DSH_HOME", raising=False)
    _stub_bench(monkeypatch)
    result = studio_mod.prepare_studio(home=home, profile="laptop", install_bundles=False)
    assert result["ok"] is True
    assert result["profile"] == "laptop"

    profile = sp.managed_studio_dir(home) / "studio-profile.yaml"
    assert profile.is_file()
    text = profile.read_text(encoding="utf-8")
    assert "profile: laptop" in text
    assert "bash_timeout_sec:" in text

    patch = home / ".dsh" / "cordis.patch.yml"
    assert patch.is_file()
    patch_text = patch.read_text(encoding="utf-8")
    assert "bash-sandbox" in patch_text
    assert "timeoutMs: 600000" in patch_text

    # The owned dsh profile is written in full, from the shipped web template.
    assert result["dsh_profile"] == sp.STUDIO_PROFILE_NAME
    assert result["bundles"] == [
        "@deepseek-ai/dsh-base",
        "@deepseek-ai/dsh-web-app",
        "dsh-opencode-session",
        "dsh-astroai-brand",
    ]
    manifest = (sp.profile_dir(home) / "package.json").read_text(encoding="utf-8")
    assert "dsh-profile-astroai" in manifest

    # Idempotent refresh when switching profile.
    result2 = studio_mod.prepare_studio(home=home, profile="canfar", install_bundles=False)
    assert result2["ok"] is True
    patch_text2 = patch.read_text(encoding="utf-8")
    assert patch_text2.count("- id: bash-sandbox") == 1
    assert "timeoutMs: 300000" in patch_text2
    assert "timeoutMs: 600000" not in patch_text2
    profile_patch = sp.profile_dir(home) / "cordis.patch.yml"
    patch_body = profile_patch.read_text(encoding="utf-8")
    assert "agent-default-model" not in patch_body  # dsh picks its own default
    assert "canfar-session" in patch_body
    session_skill = home / ".agents" / "skills" / "canfar-session" / "SKILL.md"
    assert "images.canfar.net/astroai" in session_skill.read_text(encoding="utf-8")


def test_prepare_keeps_a_chosen_default_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("DSH_HOME", raising=False)
    _stub_bench(monkeypatch)
    studio_mod.prepare_studio(home=home, profile="laptop", install_bundles=False)
    patch = sp.profile_dir(home) / "cordis.patch.yml"
    merge_patch_field(patch, "agent-default-model", "provider", "google")
    merge_patch_field(patch, "agent-default-model", "model", "custom-1")
    studio_mod.prepare_studio(home=home, profile="laptop", install_bundles=False)
    assert config_row(patch, "agent-default-model") == {
        "provider": "google",
        "model": "custom-1",
    }


def test_studio_web_cmd_requires_a_real_dsh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No npx shim: npm >= 10 swallows the launcher flags Studio needs."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr("canfar_lab.studio.shutil.which", lambda *_: None)
    monkeypatch.setattr("canfar_lab.studio._DSH_SEARCH_PATHS", ())
    monkeypatch.delenv("ASTROAI_STUDIO_DSH", raising=False)
    assert studio_mod.dsh_binary() is None
    with pytest.raises(LabError) as excinfo:
        studio_mod.studio_web_cmd(repo, port=3099, profile="laptop")
    assert "npx" in str(excinfo.value)


def test_studio_web_cmd_boots_the_owned_profile(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".dsh").mkdir(parents=True)
    (repo / ".dsh" / "cordis.patch.yml").write_text("- id: x\n", encoding="utf-8")
    cmd = studio_mod.studio_web_cmd(
        repo, port=3099, profile="laptop", dsh_bin="/opt/astroai/bin/dsh"
    )
    assert cmd[:3] == ["/opt/astroai/bin/dsh", "--profile", sp.STUDIO_PROFILE_NAME]
    assert cmd[3:5] == ["--patch", str((repo / ".dsh" / "cordis.patch.yml").resolve())]
    assert cmd[-3:] == ["--no-open", "--port", "3099"]
    # No repo patch means no --patch flag rather than a dangling path.
    bare = studio_mod.studio_web_cmd(tmp_path, profile="laptop", dsh_bin="dsh")
    assert "--patch" not in bare


def test_canfar_adds_trusted_hosts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setenv("ASTROAI_STUDIO_TRUSTED_HOST", "ws-uv.canfar.net")
    monkeypatch.setenv("HOSTNAME", "pod-1")
    cmd = studio_mod.studio_web_cmd(repo, profile="canfar", dsh_bin="dsh")
    assert cmd.count("--trusted-host") == 2
    assert "ws-uv.canfar.net" in cmd
    # Loopback profiles must not advertise outside authorities.
    assert "--trusted-host" not in studio_mod.studio_web_cmd(repo, profile="laptop", dsh_bin="dsh")


def test_dsh_binary_prefers_the_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    binary = tmp_path / "dsh"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("ASTROAI_STUDIO_DSH", str(binary))
    assert studio_mod.dsh_binary() == str(binary)
    # A bogus override must not shadow a real binary on PATH.
    monkeypatch.setenv("ASTROAI_STUDIO_DSH", str(tmp_path / "nope"))
    assert studio_mod.dsh_binary() != str(tmp_path / "nope")


def test_dsh_binary_finds_scratch_managed_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch_bin = tmp_path / "scratch" / ".local" / "bin"
    scratch_bin.mkdir(parents=True)
    binary = scratch_bin / "dsh"
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.delenv("ASTROAI_STUDIO_DSH", raising=False)
    monkeypatch.setenv("CANFAR_LAB_BIN_DIR", str(scratch_bin))
    monkeypatch.setenv("SCRATCH", str(tmp_path / "scratch"))
    monkeypatch.setattr(studio_mod.shutil, "which", lambda _: None)
    assert studio_mod.dsh_binary() == str(binary)


def test_cli_studio_prepare_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("skaha_sessionid", raising=False)
    result = runner.invoke(app, ["--json", "--dry-run", "studio", "--prepare"])
    assert result.exit_code == 0
    assert "profile" in result.stdout


def test_cli_studio_skills() -> None:
    result = runner.invoke(app, ["studio", "--skills"])
    assert result.exit_code == 0
    assert "skills add" in result.stdout
    assert "opencadc/canfar" in result.stdout


def test_cli_studio_doctor_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTROAI_STUDIO_DSH", str(tmp_path / "missing-dsh"))
    result = runner.invoke(app, ["--json", "studio", "--doctor"])
    payload = json.loads(result.stdout)
    assert payload["profile"] == "laptop"
    assert isinstance(payload["checks"], list)
    assert payload["fatal"] is True  # the stub dsh path does not exist


def test_studio_env_routes_stores_off_home_on_canfar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("SCRATCH", str(scratch))
    monkeypatch.delenv("DSH_HOME", raising=False)
    env = studio_mod.studio_env(profile="canfar", home=tmp_path)
    assert env["ASTROAI_STUDIO_STATE"].startswith(str(scratch))
    assert env["npm_config_store_dir"].startswith(str(scratch))
    # dsh, its bash tool and node's os.tmpdir() fail on a TMPDIR that is missing.
    assert Path(env["TMPDIR"]).is_dir()
    # Laptop keeps the durable default rather than inventing a scratch.
    laptop = studio_mod.studio_env(profile="laptop", home=tmp_path)
    assert laptop["ASTROAI_STUDIO_STATE"] == str(tmp_path / ".dsh" / "state")
    assert "npm_config_store_dir" not in laptop


def test_dsh_is_not_pinned() -> None:
    """The agent catalog installs from a channel, and hints install the newest."""
    from importlib import resources

    import yaml

    text = (resources.files("canfar_lab") / "data" / "agent" / "agents" / "dsh.yaml").read_text(
        encoding="utf-8"
    )
    data = yaml.safe_load(text)
    source = data["install"]["source"]
    assert source == "@deepseek-ai/dsh@next"
    assert "--install-dsh" in sp.DSH_INSTALL_HINT


def test_studio_status_command(monkeypatch: pytest.MonkeyPatch) -> None:
    def _down(*_args: object, **_kwargs: object) -> None:
        raise OSError("proxy down")

    monkeypatch.setattr("canfar_lab.cli.studio.httpx.get", _down)
    monkeypatch.setattr("canfar_lab.cli.studio._check_port_open", lambda host, port: port == 3080)
    monkeypatch.delenv("SKAHA_SESSIONID", raising=False)
    monkeypatch.delenv("skaha_sessionid", raising=False)
    monkeypatch.delenv("SKAHA_HOSTNAME", raising=False)
    monkeypatch.delenv("skaha_hostname", raising=False)
    res = runner.invoke(app, ["--json", "studio", "status"])
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["laptop"] is True
    assert "services" in data
    assert "agent" in data["services"]
    assert data["services"]["terminal"]["session_only"] is True
    assert "session_only" not in data["services"]["agent"]
    text = runner.invoke(app, ["studio", "status"])
    assert text.exit_code == 0
    assert "Multiplexed on :5000" not in text.output
    assert "this computer" in text.output
    assert "session only" in text.output


def test_open_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("skaha_sessionid", "sess123")
    res = runner.invoke(app, ["--json", "open", "jupyter", "analysis.ipynb"])
    assert res.exit_code == 0
    data = json.loads(res.output)
    assert data["tool"] == "jupyter"
    assert "sess123/jupyter/lab/tree" in data["url"]

    res_code = runner.invoke(app, ["--json", "open", "vscode"])
    assert res_code.exit_code == 0
    data_code = json.loads(res_code.output)
    assert data_code["tool"] == "vscode"
    assert "sess123/vscode/" in data_code["url"]


def test_open_jupyter_uses_absolute_tree_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Studio's JupyterLab serves from / (root_dir=/), so tree paths are absolute."""
    monkeypatch.setenv("skaha_sessionid", "sess123")
    monkeypatch.setenv("CANFAR_LAB_SESSION_BASE_URL", "https://example.org")
    nb = tmp_path / "my nb.ipynb"
    data = json.loads(runner.invoke(app, ["--json", "open", str(nb)]).output)
    tree = str(nb.resolve()).lstrip("/").replace(" ", "%20")
    assert data["url"] == f"https://example.org/session/contrib/sess123/jupyter/lab/tree/{tree}"
    data = json.loads(runner.invoke(app, ["--json", "open", "marimo", str(nb)]).output)
    assert data["tool"] == "marimo" and "/marimo/?file=%2F" in data["url"]


def test_open_on_a_laptop(monkeypatch: pytest.MonkeyPatch) -> None:
    """No session and no Studio proxy: Chat is `canfar lab studio`; other tabs say why not."""
    monkeypatch.delenv("skaha_sessionid", raising=False)
    monkeypatch.delenv("SKAHA_SESSIONID", raising=False)
    monkeypatch.setattr("canfar_lab.cli.open_cmd._studio_proxy_up", lambda: False)
    data = json.loads(runner.invoke(app, ["--json", "open"]).output)
    assert data["url"] == "http://127.0.0.1:3080/"
    res = runner.invoke(app, ["open", "jupyter"])
    assert res.exit_code == 1 and "only in a CANFAR Studio session" in res.output


def test_studio_keeps_sessions_private_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("DSH_HOME", raising=False)
    _stub_bench(monkeypatch)
    studio_mod.prepare_studio(home=home, profile="canfar", install_bundles=False)
    patch = sp.profile_dir(home) / "cordis.patch.yml"
    assert config_row(patch, "session-log-deepseek") == {"enabled": False}
    body = patch.read_text(encoding="utf-8")
    assert "{{cwd}}" not in body  # dsh 0.2.1 fails every turn on unknown variables
    assert studio_mod.studio_env(profile="laptop", home=home)["DSH_TELEMETRY_DISABLED"] == "1"


def test_code_folder_is_a_studio_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import json

    monkeypatch.delenv("DSH_HOME", raising=False)
    home, code = tmp_path / "home", tmp_path / "scratch" / "src"
    assert studio_mod.ensure_code_workspace(home, code) == code
    doc = json.loads((home / ".dsh" / "storages" / "workspace.json").read_text())
    (key,) = doc["global"]["workspaceIds"]
    assert doc["tables"]["workspaces"][key]["path"] == str(code)
    assert code.is_dir()
    assert studio_mod.ensure_code_workspace(home, code) is None  # once only


def test_studio_subcommand_usage_has_no_repo_slot() -> None:
    res = runner.invoke(app, ["studio", "review", "--help"])
    assert res.exit_code == 0
    assert "studio [repo] review" not in res.output
    assert "studio review" in res.output

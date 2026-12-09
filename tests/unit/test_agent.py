from __future__ import annotations

import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canfar_lab.agent.inventory import list_bundles, verify_setup
from canfar_lab.agent.setup import agent_setup, install_file
from canfar_lab.cli.main import app

runner = CliRunner()


def test_bundle_root_exists() -> None:
    from canfar_lab.agent.bundle_path import bundle_root

    assert (bundle_root() / "manifest.json").is_file()


def test_list_bundles() -> None:
    bundles = list_bundles()
    assert "cursor" in bundles
    assert "muse" in bundles
    assert "all" in bundles


def test_install_file(tmp_path: Path) -> None:
    src = tmp_path / "a.txt"
    dst = tmp_path / "b.txt"
    src.write_text("x")
    assert install_file(src, dst, force=False, dry_run=False)
    assert dst.read_text() == "x"


def test_agent_setup_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    agent_setup(bundles=["cli"], dry_run=True)
    assert not (home / ".canfar" / "lab" / "agent-env.sh").is_file()


def test_agent_verify_fresh_home_ok(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No agents installed → verify passes (no Cursor nag)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(
        "canfar_lab.agent.install.classify_binary",
        lambda *a, **k: {
            "binary": "x",
            "path": None,
            "source": "missing",
            "managed": False,
            "home_install": False,
            "home_path": None,
        },
    )
    issues = verify_setup(home)
    assert issues == []


def test_agent_verify_goose_scaffold_without_provider_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Installed goose + lab scaffold must not fail verify for missing provider.

    ``goose configure`` writes GOOSE_PROVIDER/GOOSE_MODEL; ``verify --fix``
    cannot. Blocking on those keys made post-install ``verify --fix --all``
    fail on every image that actually installed goose.
    """
    home = tmp_path / "home"
    cfg = home / ".config" / "goose"
    cfg.mkdir(parents=True)
    (cfg / "config.yaml").write_text(
        "# AstroAI lab — run: goose configure\nextensions: {}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))

    def _classify(binary: str, *, home=None):
        if binary == "goose":
            return {
                "binary": binary,
                "path": "/tmp/goose",
                "source": "managed",
                "managed": True,
                "home_install": False,
                "home_path": None,
            }
        return {
            "binary": binary,
            "path": None,
            "source": "missing",
            "managed": False,
            "home_install": False,
            "home_path": None,
        }

    monkeypatch.setattr("canfar_lab.agent.install.classify_binary", _classify)
    issues = verify_setup(home)
    assert not any("Goose provider" in i for i in issues)


def test_agent_verify_cursor_required_when_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    def _classify(binary: str, *, home=None):
        # Cursor Agent upstream binary is still named `agent`.
        if binary in ("agent", "cursor"):
            return {
                "binary": binary,
                "path": "/tmp/agent",
                "source": "managed",
                "managed": True,
                "home_install": False,
                "home_path": None,
            }
        return {
            "binary": binary,
            "path": None,
            "source": "missing",
            "managed": False,
            "home_install": False,
            "home_path": None,
        }

    monkeypatch.setattr("canfar_lab.agent.install.classify_binary", _classify)
    issues = verify_setup(home)
    assert any("Cursor MCP not configured" in i for i in issues)


def test_agent_verify_reports_home_owned_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    def _classify(binary: str, *, home=None):
        if binary in ("agent", "cursor"):
            return {
                "binary": binary,
                "path": str(tmp_path / "home" / ".local" / "bin" / "agent"),
                "source": "home",
                "managed": False,
                "home_install": True,
                "home_path": str(tmp_path / "home" / ".local" / "bin" / "agent"),
                "legacy": False,
                "legacy_path": None,
            }
        return {
            "binary": binary,
            "path": None,
            "source": "missing",
            "managed": False,
            "home_install": False,
            "home_path": None,
            "legacy": False,
            "legacy_path": None,
        }

    monkeypatch.setattr("canfar_lab.agent.install.classify_binary", _classify)
    issues = verify_setup(home)
    assert any("/arc" in i or "$HOME" in i for i in issues)
    assert any("cursor" in i for i in issues)


def test_classify_binary_scratch_canonical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.agent import install as install_mod
    from canfar_lab.errors import LabError

    home = tmp_path / "home"
    home_bin = home / ".local" / "bin"
    scratch_bin = tmp_path / "scratch" / ".local" / "bin"
    home.mkdir()
    home_bin.mkdir(parents=True)
    scratch_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SCRATCH", str(tmp_path / "scratch"))
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: scratch_bin)
    monkeypatch.setattr(install_mod, "_npm_prefix", lambda: scratch_bin.parent)
    monkeypatch.setattr(
        install_mod,
        "resolve_session_env",
        lambda ensure=False: type(
            "E",
            (),
            {
                "canfar_lab_bin_dir": scratch_bin,
                "canfar_lab_npm_prefix": scratch_bin.parent,
            },
        )(),
    )

    managed = scratch_bin / "kilo"
    managed.write_text("#!/bin/sh\n", encoding="utf-8")
    managed.chmod(0o755)
    info = install_mod.classify_binary("kilo", home=home)
    assert info["source"] == install_mod.BINARY_SOURCE_MANAGED
    assert info["managed"] is True
    assert info["home_install"] is False

    home_cli = home_bin / "goose"
    home_cli.write_text("#!/bin/sh\n", encoding="utf-8")
    home_cli.chmod(0o755)
    info_home = install_mod.classify_binary("goose", home=home)
    assert info_home["source"] == install_mod.BINARY_SOURCE_HOME
    assert info_home["home_install"] is True

    with pytest.raises(LabError, match="already installed under your home"):
        install_mod.refuse_if_home_owned("goose", home=home)


def test_agent_verify_opencode_syntax(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.agent.inventory import verify_config_syntax

    home = tmp_path / "home"
    oc = home / ".config" / "opencode"
    oc.mkdir(parents=True)
    (oc / "opencode.json").write_text("{ mcp: { broken } }\n")  # invalid JSON
    monkeypatch.setenv("HOME", str(home))
    issues = verify_config_syntax(home)
    assert any("syntax error" in i and "opencode" in i for i in issues)


def test_agent_verify_jsonc_ok(tmp_path: Path) -> None:
    from canfar_lab.agent.inventory import verify_config_syntax

    home = tmp_path / "home"
    oc = home / ".config" / "opencode"
    oc.mkdir(parents=True)
    (oc / "opencode.json").write_text(
        '{\n  // comment\n  "mcp": { "a": {} },\n}\n',
        encoding="utf-8",
    )
    assert verify_config_syntax(home) == []


def test_agent_install_requires_name() -> None:
    result = runner.invoke(app, ["agent", "install"])
    assert result.exit_code == 0
    out = result.stdout + result.stderr
    assert "agent list" in out
    assert "agent install NAME" in out


def test_agent_list_overview() -> None:
    result = runner.invoke(app, ["agent", "list"])
    assert result.exit_code in (0, 1)
    out = result.stdout + result.stderr
    assert "Bin" in out and "Cfg" in out
    assert "Where" in out
    assert "agent install kilo" in out or "plugins list" in out.lower()
    plugins = runner.invoke(app, ["agent", "plugins", "list"])
    assert plugins.exit_code == 0
    bout = plugins.stdout + plugins.stderr
    assert "ray-manager-mcp" in bout or "Plugins" in bout or "token-efficient" in bout


def test_agent_setup_unknown_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    result = runner.invoke(app, ["--dry-run", "agent", "setup", "not-a-setup-name"])
    assert result.exit_code != 0


def test_agent_setup_cli_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    result = runner.invoke(app, ["--dry-run", "agent", "setup", "cli"])
    assert result.exit_code == 0


def test_install_tool_unknown() -> None:
    from canfar_lab.agent.install import install_tool
    from canfar_lab.errors import LabError

    with pytest.raises(LabError, match="Unknown tool"):
        install_tool("not-a-tool")


def test_install_tool_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.agent.install import install_tool

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("canfar_lab.agent.install.refuse_if_home_owned", lambda *a, **k: None)
    install_tool("node", dry_run=True)


def test_merge_mcp_servers(tmp_path: Path) -> None:
    from canfar_lab.agent.setup import merge_mcp_servers
    from canfar_lab.utils.json_utils import read_json, write_json

    src = tmp_path / "src.json"
    dst = tmp_path / "dst.json"
    src.write_text('{"mcpServers": {"a": {"url": "x"}}, "keepMe": false}')
    write_json(dst, {"mcpServers": {"b": {"url": "y"}}, "userKey": 1})
    merge_mcp_servers(src, dst, force=True, dry_run=False)
    data = read_json(dst)
    assert data["userKey"] == 1  # never clobber whole file
    assert data["mcpServers"]["a"]["url"] == "x"
    assert data["mcpServers"]["b"]["url"] == "y"


def test_npm_global_install_cmd_adds_allow_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent import install as install_mod

    monkeypatch.setattr(install_mod, "_npm_version_tuple", lambda: (11, 17))
    cmd = install_mod.npm_global_install_cmd(
        tmp_path / "prefix", "@oh-my-pi/pi-coding-agent@latest"
    )
    assert cmd[:4] == ["npm", "install", "-g", "--prefix"]
    assert "--dangerously-allow-all-scripts" in cmd
    assert cmd[-1] == "@oh-my-pi/pi-coding-agent@latest"


def test_npm_global_install_cmd_skips_flag_on_old_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent import install as install_mod

    monkeypatch.setattr(install_mod, "_npm_version_tuple", lambda: (10, 9))
    cmd = install_mod.npm_global_install_cmd(tmp_path / "prefix", "left-pad@1.3.0")
    assert "--dangerously-allow-all-scripts" not in cmd


def test_npm_install_environ_silences_update_notifier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from canfar_lab.agent import install as install_mod

    monkeypatch.setattr(
        install_mod,
        "_session_environ",
        lambda extra=None: {"PATH": "/usr/bin", **(extra or {})},
    )
    env = install_mod.npm_install_environ()
    assert env["NPM_CONFIG_UPDATE_NOTIFIER"] == "false"
    # A blanket env allow would override the per-package --allow-scripts list.
    assert "NPM_CONFIG_DANGEROUSLY_ALLOW_ALL_SCRIPTS" not in env


def test_npm_global_install_cmd_uses_per_package_allow_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent import install as install_mod

    monkeypatch.setattr(install_mod, "_npm_version_tuple", lambda: (11, 21))
    cmd = install_mod.npm_global_install_cmd(
        tmp_path / "prefix", "cline@latest", allow_scripts=["cline", "protobufjs", "cline"]
    )
    assert "--allow-scripts=cline,protobufjs" in cmd
    assert "--dangerously-allow-all-scripts" not in cmd
    assert cmd[-1] == "cline@latest"
    # Reviewed tree with no install scripts: no flag at all.
    bare = install_mod.npm_global_install_cmd(tmp_path / "p", "x@1", allow_scripts=[])
    assert not any(arg.startswith(("--allow-scripts", "--dangerously")) for arg in bare)


def test_npm_allow_scripts_flag_not_sent_to_old_npm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """npm < 11.16 has no allowScripts policy (and runs every script)."""
    from canfar_lab.agent import install as install_mod

    monkeypatch.setattr(install_mod, "_npm_version_tuple", lambda: (11, 15))
    cmd = install_mod.npm_global_install_cmd(
        tmp_path / "p", "cline@latest", allow_scripts=["cline"]
    )
    assert not any(arg.startswith("--allow-scripts") for arg in cmd)


def test_every_bundled_npm_agent_reviews_its_install_scripts() -> None:
    """npm >= 11.21 skips unlisted install scripts: each npm agent must say
    which packages need theirs (an empty list is a reviewed answer)."""
    from canfar_lab.agent.registry_store import load_registry

    for agent in load_registry():
        install = agent["install"]
        if install["method"] == "npm":
            assert isinstance(install.get("allow_scripts"), list), agent["id"]


def test_verify_runs_catches_a_shim_whose_binary_was_never_fetched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent.install_fetch import _verify_runs
    from canfar_lab.errors import LabError

    monkeypatch.delenv("CANFAR_LAB_PROBE_VERSION", raising=False)
    shim = tmp_path / "agent"
    shim.write_text("#!/bin/sh\necho 'binary missing: run postinstall' >&2\nexit 1\n")
    shim.chmod(0o755)
    with pytest.raises(LabError, match="does not run"):
        _verify_runs({"id": "fake", "binary": str(shim)})
    ok = tmp_path / "ok"
    ok.write_text('#!/bin/sh\n[ "$1" = -v ] && echo 1.2.3\n')
    ok.chmod(0o755)
    _verify_runs({"id": "fake", "binary": str(ok), "version": {"args": ["-v"]}})


def test_cursor_tool_and_binary() -> None:
    from canfar_lab.agent import install as install_mod

    assert install_mod.tool_binary("cursor") == "agent"
    assert "cursor" in install_mod.TOOLS
    assert "agent" not in install_mod.TOOLS


def test_cli_install_agent_name_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy name `agent` is not accepted; use `cursor`."""
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["--json", "--dry-run", "agent", "install", "agent"])
    assert result.exit_code == 1
    import json

    data = json.loads(result.stdout)
    assert data["ok"] is False
    assert "Unknown" in data["errors"][0]


def test_curl_installer_environ_sandboxes_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Curl installers get a scratch HOME so drops never hit /arc NFS."""
    from canfar_lab.agent import install as install_mod

    home = tmp_path / "home"
    bin_dir = tmp_path / "scratch" / ".local" / "bin"
    home.mkdir()
    bin_dir.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: bin_dir)
    monkeypatch.setattr(
        install_mod,
        "_session_environ",
        lambda extra=None: {"PATH": "/usr/bin", "HOME": str(home), **(extra or {})},
    )
    env = install_mod.curl_installer_environ({"GOOSE_BIN_DIR": str(bin_dir)})
    assert env["HOME"] == str(bin_dir.parent / "installer-home")
    assert env["XDG_CONFIG_HOME"] == str(home / ".config")
    assert env["XDG_BIN_DIR"] == str(bin_dir)
    assert env["GOOSE_BIN_DIR"] == str(bin_dir)


def test_find_curl_binary_prefers_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.agent import install as install_mod

    home = tmp_path / "home"
    bin_dir = tmp_path / "scratch" / ".local" / "bin"
    sandbox_bin = bin_dir.parent / "installer-home" / ".kilo" / "bin"
    home.mkdir()
    bin_dir.mkdir(parents=True)
    sandbox_bin.mkdir(parents=True)
    (sandbox_bin / "kilo").write_text("#!/bin/sh\nsandbox\n", encoding="utf-8")
    (bin_dir / "kilo").write_text("#!/bin/sh\nmanaged\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: bin_dir)
    found = install_mod.find_curl_binary("kilo")
    assert found == sandbox_bin / "kilo"


def test_link_copies_kilo_tree_sitter_sibling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent import install as install_mod

    scratch_bin = tmp_path / "scratch" / "bin"
    src_dir = tmp_path / "scratch" / "installer-home" / ".kilo" / "bin"
    scratch_bin.mkdir(parents=True)
    src_dir.mkdir(parents=True)
    kilo = src_dir / "kilo"
    kilo.write_text("#!/bin/sh\n", encoding="utf-8")
    kilo.chmod(0o755)
    (src_dir / "tree-sitter").mkdir()
    (src_dir / "tree-sitter" / "lib.so").write_text("x", encoding="utf-8")
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: scratch_bin)
    install_mod._link_into_local_bin(kilo, "kilo")
    assert (scratch_bin / "kilo").is_file()
    assert (scratch_bin / "tree-sitter" / "lib.so").is_file()


def test_link_moves_a_single_file_program_out_of_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenCode's 260 MB binary must not sit twice on $SCRATCH; scripts are copied."""
    from canfar_lab.agent import install as install_mod

    scratch_bin = tmp_path / "scratch" / "bin"
    src_dir = tmp_path / "scratch" / "installer-home" / ".opencode" / "bin"
    scratch_bin.mkdir(parents=True)
    src_dir.mkdir(parents=True)
    program = src_dir / "opencode"
    program.write_bytes(b"\x7fELF" + b"\0" * 64)
    program.chmod(0o755)
    (src_dir / "opencode2").write_text('#!/bin/sh\nexec "$(dirname "$0")/opencode"\n')
    script = src_dir / "helper"
    script.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: scratch_bin)
    install_mod._link_into_local_bin(program, "opencode")
    assert (scratch_bin / "opencode").read_bytes().startswith(b"\x7fELF")
    assert os.access(scratch_bin / "opencode", os.X_OK)
    assert not program.exists()
    assert (scratch_bin / "opencode2").is_file()
    install_mod._link_into_local_bin(script, "helper")
    assert script.is_file() and (scratch_bin / "helper").is_file()


def test_link_keeps_cursor_payload_next_to_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cursor's `agent` is a symlink into a version dir that also has `node`.

    Copying only the wrapper into bin/ makes it exec `$BIN_DIR/node`.
    """
    from canfar_lab.agent import install as install_mod

    scratch_bin = tmp_path / "scratch" / "bin"
    payload = (
        tmp_path
        / "scratch"
        / "installer-home"
        / ".local"
        / "share"
        / "cursor-agent"
        / "versions"
        / "2026.08.11-e8db854"
    )
    sandbox_bin = tmp_path / "scratch" / "installer-home" / ".local" / "bin"
    scratch_bin.mkdir(parents=True)
    payload.mkdir(parents=True)
    sandbox_bin.mkdir(parents=True)
    wrapper = payload / "cursor-agent"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        'SCRIPT_DIR="$(dirname "$(realpath "$0")")"\n'
        'exec "$SCRIPT_DIR/node" "$SCRIPT_DIR/index.js" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    (payload / "node").write_text("#!/bin/sh\n", encoding="utf-8")
    (payload / "node").chmod(0o755)
    (payload / "index.js").write_text("console.log('ok')\n", encoding="utf-8")
    agent = sandbox_bin / "agent"
    agent.symlink_to(wrapper)
    # Stale copied wrapper from a previous broken install.
    (scratch_bin / "agent").write_text(
        "#!/usr/bin/env bash\nexec /missing/node\n", encoding="utf-8"
    )
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: scratch_bin)
    install_mod._link_into_local_bin(agent, "agent")

    landed = scratch_bin / "agent"
    assert landed.is_symlink()
    real = landed.resolve()
    assert (real.parent / "node").is_file()
    assert (real.parent / "index.js").is_file()
    assert not (scratch_bin / "node").exists()


def test_remove_home_cli_requires_clean_home_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from canfar_lab.agent import install as install_mod

    home = tmp_path / "home"
    home_bin = home / ".local" / "bin"
    scratch_bin = tmp_path / "scratch" / ".local" / "bin"
    home.mkdir()
    home_bin.mkdir(parents=True)
    scratch_bin.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: scratch_bin)
    monkeypatch.setattr(install_mod, "_npm_prefix", lambda: scratch_bin.parent)
    monkeypatch.setattr(install_mod.shutil, "which", lambda _: None)
    session = SimpleNamespace(
        canfar_lab_bin_dir=scratch_bin,
        canfar_lab_npm_prefix=scratch_bin.parent,
    )
    session.exports = dict
    monkeypatch.setattr(install_mod, "resolve_session_env", lambda ensure=False: session)
    (home_bin / "copilot").write_text("#!/bin/sh\n", encoding="utf-8")

    # Without --clean-home, leave the /arc home CLI alone.
    results = install_mod.uninstall_tool("copilot", home=home, dry_run=False)
    assert (home_bin / "copilot").exists()
    assert not any("home-binary:" in r.target for r in results)

    results = install_mod.uninstall_tool("copilot", home=home, dry_run=False, clean_home=True)
    assert not (home_bin / "copilot").exists()
    assert any("home-binary:" in r.target for r in results)


def test_refuse_clears_symlink_landing_without_following(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Planted ~/.local/bin symlink must be unlinked, not written through."""
    from canfar_lab.agent import install as install_mod
    from canfar_lab.errors import LabError

    home = tmp_path / "home"
    home_bin = home / ".local" / "bin"
    ssh = home / ".ssh"
    home.mkdir()
    home_bin.mkdir(parents=True)
    ssh.mkdir()
    victim = ssh / "authorized_keys"
    victim.write_text("keep-me\n", encoding="utf-8")
    planted = home_bin / "kilo"
    planted.symlink_to(victim)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: home_bin)
    monkeypatch.setattr(install_mod.Path, "home", classmethod(lambda cls: home))

    install_mod.refuse_if_home_owned("kilo", home=home)
    assert not planted.exists() and not planted.is_symlink()
    assert victim.read_text(encoding="utf-8") == "keep-me\n"

    # Directory at landing site is refused.
    planted.mkdir()
    with pytest.raises(LabError, match="directory"):
        install_mod.refuse_if_home_owned("kilo", home=home)


def test_link_into_local_bin_unlinks_symlink_dst(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent import install as install_mod

    home = tmp_path / "home"
    home_bin = home / ".local" / "bin"
    home.mkdir()
    home_bin.mkdir(parents=True)
    victim = home / "secret"
    victim.write_text("secret\n", encoding="utf-8")
    dst = home_bin / "kilo"
    dst.symlink_to(victim)
    src = tmp_path / "payload" / "kilo"
    src.parent.mkdir()
    src.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    src.chmod(0o755)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(install_mod, "_bin_dir", lambda: home_bin)

    install_mod._link_into_local_bin(src, "kilo")
    assert dst.is_file() and not dst.is_symlink()
    assert victim.read_text(encoding="utf-8") == "secret\n"
    assert "echo ok" in dst.read_text(encoding="utf-8")

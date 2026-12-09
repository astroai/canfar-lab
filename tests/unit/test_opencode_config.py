"""OpenCode config semantic sanitize / verify."""

from __future__ import annotations

from pathlib import Path

import pytest

from canfar_lab.agent.fix import fix_agent_setup, repair_installed_agents
from canfar_lab.agent.inventory import verify_setup
from canfar_lab.agent.opencode_config import opencode_config_issues, sanitize_opencode_config
from canfar_lab.agent.registry import fix_registry_agent
from canfar_lab.utils.json_utils import read_jsonc


def test_sanitize_lsp_boolean_entries() -> None:
    data = {
        "lsp": {"pyright": True, "clangd": True, "bash": True},
        "mcp": {"x": {"type": "remote", "url": "https://example.com"}},
    }
    assert opencode_config_issues(data)
    cleaned, changes = sanitize_opencode_config(data)
    assert cleaned["lsp"] is True
    assert any("pyright" in c for c in changes)
    assert opencode_config_issues(cleaned) == []


def test_sanitize_lsp_false_becomes_disabled() -> None:
    cleaned, changes = sanitize_opencode_config({"lsp": {"pyright": False}})
    assert cleaned["lsp"] == {"pyright": {"disabled": True}}
    assert any("disabled" in c for c in changes)


def test_sanitize_preserves_valid_command_entries() -> None:
    entry = {"command": ["ty", "server"], "extensions": [".py"]}
    cleaned, changes = sanitize_opencode_config({"lsp": {"pyright": True, "ty": entry}})
    assert cleaned["lsp"] == {"ty": entry}
    assert changes
    assert "pyright" in "".join(changes)


def test_verify_reports_opencode_lsp_booleans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        '{\n  "lsp": {"pyright": true, "clangd": true, "bash": true},\n  "mcp": {}\n}\n',
        encoding="utf-8",
    )

    def _classify(binary: str, *, home=None):
        if binary == "opencode":
            return {
                "binary": binary,
                "path": "/tmp/opencode",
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
    assert any("lsp.pyright" in i for i in issues)
    assert any("lsp.clangd" in i for i in issues)


def test_verify_skips_opencode_lsp_when_not_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leftover opencode.json must not fail day-one verify without the binary."""
    home = tmp_path / "home"
    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        '{\n  "lsp": {"pyright": true},\n  "mcp": {}\n}\n',
        encoding="utf-8",
    )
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
    assert not any("lsp." in i or "OpenCode" in i for i in issues)


def test_fix_agent_setup_sanitizes_opencode_lsp(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        "{\n"
        '  "lsp": {"pyright": true, "clangd": true},\n'
        '  "mcp": {"a": {"type": "remote", "url": "u"}}\n'
        "}\n",
        encoding="utf-8",
    )
    results = fix_agent_setup(home=home, dry_run=False)
    assert any(r.fixed and "Sanitized OpenCode" in r.detail for r in results)
    data = read_jsonc(cfg)
    assert data["lsp"] is True
    assert data["mcp"]["a"]["url"] == "u"
    assert opencode_config_issues(data) == []
    assert not any("lsp.pyright" in i for i in verify_setup(home))


def test_fix_registry_opencode_sanitizes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"lsp": {"bash": true}, "mcp": {}}\n', encoding="utf-8")
    result = fix_registry_agent("opencode", home=home)
    assert result["ok"]
    assert any("sanitized OpenCode" in a for a in result["actions"])
    assert read_jsonc(cfg)["lsp"] is True


def test_repair_installed_includes_opencode_sanitize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CANFAR_LAB_BIN_DIR", str(bin_dir))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")

    def _classify(binary: str, *, home=None):
        if binary == "opencode":
            return {
                "binary": binary,
                "path": str(bin_dir / "opencode"),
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
    (bin_dir / "opencode").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    (bin_dir / "opencode").chmod(0o755)

    cfg = home / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"lsp": {"pyright": true}}\n', encoding="utf-8")

    repair = repair_installed_agents(home=home, dry_run=False)
    assert repair["ok"]
    assert read_jsonc(cfg)["lsp"] is True


def test_sanitize_turns_shell_vars_into_opencode_env_refs() -> None:
    """Older seeds wrote ${HOME}; OpenCode only substitutes {env:NAME}."""
    data = {
        "mcp": {
            "memory": {
                "type": "local",
                "command": ["npx", "-y", "server-memory"],
                "environment": {"MEMORY_FILE_PATH": "${HOME}/m.jsonl", "KEEP": "$HOME"},
            },
            "servers": {"db": {"type": "local", "command": ["uvx", "x", "${SCRATCH}/a"]}},
            "timeout": {"startup": 1000},
        }
    }
    cleaned, changes = sanitize_opencode_config(data)
    assert cleaned["mcp"]["memory"]["environment"] == {
        "MEMORY_FILE_PATH": "{env:HOME}/m.jsonl",
        "KEEP": "$HOME",
    }
    assert cleaned["mcp"]["servers"]["db"]["command"][-1] == "{env:SCRATCH}/a"
    assert cleaned["mcp"]["timeout"] == {"startup": 1000}
    assert len(changes) == 2
    assert sanitize_opencode_config(cleaned)[1] == []


def test_mcp_servers_both_layouts() -> None:
    from canfar_lab.agent.opencode_config import opencode_mcp_servers

    data = {
        "mcp": {
            "a": {"type": "remote", "url": "https://a"},
            "servers": {"b": {"type": "local", "command": ["b"]}},
            "timeout": {"startup": 1},
        }
    }
    assert sorted(opencode_mcp_servers(data)) == ["a", "b"]
    assert opencode_mcp_servers({}) == {}


def test_lab_mcp_writes_opencode2_servers(tmp_path: Path) -> None:
    """Lab servers go to mcp.servers with protocol legacy; nothing is defined twice."""
    import json

    from canfar_lab.agent.agent_targets import (
        cursor_to_opencode,
        mcp_server_present,
        merge_mcp_server,
        remove_mcp_server,
    )

    cfg = tmp_path / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {"git": {"type": "local", "command": ["mine"]}},
                    "old": {"type": "local", "command": ["o"], "enabled": True},
                }
            }
        ),
        encoding="utf-8",
    )
    entry = cursor_to_opencode({"command": "uvx", "args": ["x", "${SCRATCH}/db"]})
    assert entry == {"type": "local", "command": ["uvx", "x", "{env:SCRATCH}/db"]}
    assert mcp_server_present(tmp_path, "opencode", "git")
    assert mcp_server_present(tmp_path, "opencode", "old")
    assert not mcp_server_present(tmp_path, "opencode", "servers")
    assert merge_mcp_server(tmp_path, "opencode", "git", entry) is False
    assert merge_mcp_server(tmp_path, "opencode", "old", entry) is False
    assert merge_mcp_server(tmp_path, "opencode", "git", entry, force=True)
    assert merge_mcp_server(tmp_path, "opencode", "old", {**entry, "enabled": False}, force=True)
    v2 = {**entry, "protocol": "legacy"}
    assert read_jsonc(cfg)["mcp"] == {"servers": {"git": v2, "old": {**v2, "disabled": True}}}
    assert merge_mcp_server(tmp_path, "opencode", "ctx", {"type": "remote", "url": "https://c"})
    assert read_jsonc(cfg)["mcp"]["servers"]["ctx"] == {"type": "remote", "url": "https://c"}
    assert remove_mcp_server(tmp_path, "opencode", "git")
    assert remove_mcp_server(tmp_path, "opencode", "servers") is False
    assert sorted(read_jsonc(cfg)["mcp"]["servers"]) == ["ctx", "old"]


def test_sanitize_moves_only_the_labs_own_entries() -> None:
    """Only a name + command the Lab shipped moves; a user's uvx server stays put."""
    lab = {"type": "local", "command": ["uvx", "mcp-server-fetch"], "enabled": True}
    users = {"type": "local", "command": ["uvx", "my-2026-server"], "enabled": True}
    renamed = {"type": "local", "command": ["uvx", "mcp-server-fetch"], "enabled": True}
    extra = {"type": "local", "command": ["uvx", "mcp-server-git"], "timeout": 5000}
    npx = {"type": "local", "command": ["npx", "-y", "srv"], "enabled": True}
    data = {"mcp": {"fetch": lab, "mine": users, "f2": renamed, "git": extra, "m": npx}}
    cleaned, changes = sanitize_opencode_config(data)
    assert cleaned["mcp"] == {
        "mine": users,
        "f2": renamed,
        "git": extra,
        "m": npx,
        "servers": {
            "fetch": {"type": "local", "command": ["uvx", "mcp-server-fetch"], "protocol": "legacy"}
        },
    }
    assert changes == ["mcp.fetch → mcp.servers.fetch (protocol: legacy)"]
    assert sanitize_opencode_config(cleaned)[1] == []
    # A file with comments: repairs only, the Lab's own upgrades wait.
    assert sanitize_opencode_config(data, lab_upgrades=False)[1] == []


def test_sanitize_replaces_the_labs_broken_commands() -> None:
    """0.13.0 and earlier shipped sqlite/time commands that cannot start."""
    from canfar_lab.agent.opencode_config import LAB_V1_SERVERS

    data = {
        "mcp": {
            "sqlite": {
                "type": "local",
                "command": [
                    "npx",
                    "-y",
                    "@modelcontextprotocol/server-sqlite",
                    "${SCRATCH}/astroai-lab-mcp.sqlite",
                ],
                "enabled": True,
            },
            "time": {
                "type": "local",
                "command": ["npx", "-y", "@modelcontextprotocol/server-time"],
                "enabled": True,
            },
        }
    }
    servers = sanitize_opencode_config(data)[0]["mcp"]["servers"]
    assert servers["sqlite"]["command"] == LAB_V1_SERVERS["sqlite"][1]
    assert servers["time"]["command"] == ["uvx", "mcp-server-time"]


def test_lab_v1_servers_match_what_the_lab_ships_now() -> None:
    """The migration's current commands are the add-ons' OpenCode commands."""
    from canfar_lab.agent.bundle_path import bundle_root
    from canfar_lab.agent.opencode_config import LAB_V1_SERVERS, opencode_mcp_servers
    from canfar_lab.agent.plugins import get_plugin

    seed = opencode_mcp_servers(read_jsonc(bundle_root() / "opencode" / "opencode.json"))
    assert seed["fetch"]["command"] == LAB_V1_SERVERS["fetch"][1]
    for plugin_id, server in (("time", "time"), ("sqlite", "sqlite"), ("git-mcp", "git")):
        plugin = get_plugin(plugin_id)
        assert plugin is not None
        assert plugin["install"]["opencode"]["command"] == LAB_V1_SERVERS[server][1]


def test_fix_keeps_comments_in_a_hand_written_opencode_config(tmp_path: Path) -> None:
    from canfar_lab.agent.fix import fix_agent_setup

    cfg = tmp_path / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    text = (
        '{\n  // my servers\n  "mcp": {"fetch": {"type": "local",'
        ' "command": ["uvx", "mcp-server-fetch"], "enabled": true}}\n}\n'
    )
    cfg.write_text(text, encoding="utf-8")
    fix_agent_setup(home=tmp_path, dry_run=False)
    assert cfg.read_text(encoding="utf-8") == text


def test_remove_takes_a_server_out_of_both_layouts(tmp_path: Path) -> None:
    import json

    from canfar_lab.agent.agent_targets import mcp_server_present, remove_mcp_server

    cfg = tmp_path / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    git = {"type": "local", "command": ["uvx", "mcp-server-git"]}
    cfg.write_text(
        json.dumps({"mcp": {"git": git, "timeout": {"startup": 1}, "servers": {"git": git}}}),
        encoding="utf-8",
    )
    assert remove_mcp_server(tmp_path, "opencode", "git")
    assert not mcp_server_present(tmp_path, "opencode", "git")
    assert remove_mcp_server(tmp_path, "opencode", "timeout") is False
    assert read_jsonc(cfg)["mcp"] == {"timeout": {"startup": 1}, "servers": {}}


def test_seed_merge_writes_mcp_servers(tmp_path: Path) -> None:
    """The bundled seed lands under mcp.servers; a user's own entries stay."""
    import json

    from canfar_lab.agent.bundle_path import bundle_root
    from canfar_lab.agent.setup import merge_opencode_mcp

    dst = tmp_path / "opencode.json"
    dst.write_text(
        json.dumps({"model": "x/y", "mcp": {"fetch": {"type": "local", "command": ["mine"]}}}),
        encoding="utf-8",
    )
    merge_opencode_mcp(
        bundle_root() / "opencode" / "opencode.json", dst, force=False, dry_run=False
    )
    data = read_jsonc(dst)
    assert data["model"] == "x/y"
    assert data["mcp"]["fetch"] == {"type": "local", "command": ["mine"]}
    servers = data["mcp"]["servers"]
    assert "fetch" not in servers and {"context7", "memory", "github"} <= set(servers)
    assert servers["memory"]["protocol"] == "legacy"
    assert "protocol" not in servers["context7"]
    assert data["mcp"]["timeout"] == {"startup": 120000}
    # A timeout the user set is theirs.
    data["mcp"]["timeout"] = {"startup": 5000}
    dst.write_text(json.dumps(data), encoding="utf-8")
    merge_opencode_mcp(bundle_root() / "opencode" / "opencode.json", dst, force=True, dry_run=False)
    assert read_jsonc(dst)["mcp"]["timeout"] == {"startup": 5000}


def test_claude_context7_gains_its_type(tmp_path: Path) -> None:
    """Claude skips a url server without `type`; an older Lab entry is upgraded."""
    import json

    from canfar_lab.agent.bundle_path import bundle_root
    from canfar_lab.agent.setup import merge_claude_json

    dst = tmp_path / ".claude.json"
    mine = {"command": "npx", "args": ["-y", "my-memory"]}
    dst.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "context7": {"url": "https://mcp.context7.com/mcp"},
                    "memory": mine,
                    "github": {
                        "command": "npx",
                        "args": ["-y", "@modelcontextprotocol/server-github"],
                    },
                },
                "theme": "dark",
            }
        ),
        encoding="utf-8",
    )
    merge_claude_json(bundle_root() / "claude" / "mcp.json", dst, force=False, dry_run=False)
    data = json.loads(dst.read_text(encoding="utf-8"))
    assert data["mcpServers"]["context7"] == {"type": "http", "url": "https://mcp.context7.com/mcp"}
    assert data["mcpServers"]["memory"] == mine
    # A user who removed the Lab's token env keeps it removed.
    assert "env" not in data["mcpServers"]["github"]
    assert data["theme"] == "dark"

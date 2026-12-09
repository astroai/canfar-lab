"""connect.apply: a saved key makes each agent start without its own login step."""

from __future__ import annotations

import json
import stat
import tomllib
from pathlib import Path

import pytest

from canfar_lab.agent import connect

ANTHROPIC = "sk-ant-api03-" + "a" * 40
OPENAI = "sk-proj-" + "b" * 40


def _keys(home: Path, **values: str) -> None:
    path = home / ".canfar" / "lab" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")


def _json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _private(path: Path) -> bool:
    return stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.fixture(autouse=True)
def _outside_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect, "_in_session", lambda: False)


def test_no_keys_changes_nothing(tmp_path: Path) -> None:
    assert connect.apply(tmp_path) == []
    assert not (tmp_path / ".claude.json").exists()
    assert not (tmp_path / ".codex").exists()


def test_claude_key_is_preapproved_and_onboarding_skipped(tmp_path: Path) -> None:
    _keys(tmp_path, ANTHROPIC_API_KEY=ANTHROPIC)
    (tmp_path / ".claude.json").write_text(
        json.dumps({"theme": "dark", "customApiKeyResponses": {"rejected": [ANTHROPIC[-20:]]}})
    )
    assert connect.apply(tmp_path, ["claude"]) == ["claude: API key approved"]
    data = _json(tmp_path / ".claude.json")
    assert data["theme"] == "dark"
    assert data["hasCompletedOnboarding"] is True
    assert data["customApiKeyResponses"] == {"approved": [ANTHROPIC[-20:]], "rejected": []}
    assert ANTHROPIC not in (tmp_path / ".claude.json").read_text()  # only the tail
    assert connect.apply(tmp_path, ["claude"]) == []  # idempotent


def test_claude_subscription_login_is_left_alone(tmp_path: Path) -> None:
    _keys(tmp_path, ANTHROPIC_API_KEY=ANTHROPIC)
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / ".credentials.json").write_text("{}")
    assert connect.apply(tmp_path, ["claude"]) == []
    assert not (tmp_path / ".claude.json").exists()


def test_codex_api_key_login_follows_the_saved_key(tmp_path: Path) -> None:
    auth = tmp_path / ".codex" / "auth.json"
    _keys(tmp_path, OPENAI_API_KEY=OPENAI)
    assert connect.apply(tmp_path, ["codex"]) == ["codex: API key login written"]
    assert _json(auth) == {"auth_mode": "apikey", "OPENAI_API_KEY": OPENAI}
    assert _private(auth)
    _keys(tmp_path, OPENAI_API_KEY=OPENAI + "x")
    assert connect.apply(tmp_path, ["codex"]) == ["codex: API key login written"]
    _keys(tmp_path)
    assert connect.apply(tmp_path, ["codex"]) == ["codex: API key login removed"]
    assert not auth.exists()
    state = (tmp_path / ".canfar" / "lab" / "connect.json").read_text()
    assert OPENAI not in state


def test_codex_chatgpt_login_is_never_replaced_or_removed(tmp_path: Path) -> None:
    auth = tmp_path / ".codex" / "auth.json"
    auth.parent.mkdir()
    auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"id": "t"}}))
    _keys(tmp_path, OPENAI_API_KEY=OPENAI)
    assert connect.apply(tmp_path, ["codex"]) == []
    _keys(tmp_path)
    assert connect.apply(tmp_path, ["codex"]) == []
    assert _json(auth)["auth_mode"] == "chatgpt"


def test_codex_update_prompt_off_in_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connect, "_in_session", lambda: True)
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text('model = "x"\n\n[mcp_servers.canfar]\ncommand = "c"\n')
    assert connect.apply(tmp_path, ["codex"]) == [
        "codex: update prompt off (the Lab updates it)",
        "codex: background daemon off (starts reliably)",
        "codex: MCP servers use the $SCRATCH caches (canfar)",
    ]
    text = cfg.read_text()
    assert tomllib.loads(text)["features"]["daemon_auto_start"] is False
    # A top-level key, so before the first table (inside it, Codex would ignore it).
    assert text.index("check_for_update_on_startup = false") < text.index("[mcp_servers.canfar]")
    assert connect.apply(tmp_path, ["codex"]) == []


def test_agy_selects_the_gemini_key_unless_signed_in(tmp_path: Path) -> None:
    base = tmp_path / ".gemini" / "antigravity-cli"
    _keys(tmp_path, GEMINI_API_KEY="AIzaX")
    assert connect.apply(tmp_path, ["agy"]) == ["agy: Gemini API key selected"]
    assert _json(base / "settings.json")["modelProvider"] == "gemini"
    _keys(tmp_path)
    assert connect.apply(tmp_path, ["agy"]) == ["agy: Gemini API key unselected"]
    assert "modelProvider" not in _json(base / "settings.json")
    (base / "antigravity-oauth-token").write_text("t")
    _keys(tmp_path, GEMINI_API_KEY="AIzaX")
    assert connect.apply(tmp_path, ["agy"]) == []


def test_opencode_gets_a_model_only_when_openrouter_is_the_only_key(tmp_path: Path) -> None:
    cfg = tmp_path / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"$schema": "https://opencode.ai/config.json"}')
    _keys(tmp_path, OPENROUTER_API_KEY="sk-or-x")
    assert connect.apply(tmp_path, ["opencode"])
    assert _json(cfg)["model"] == connect.OPENCODE_OPENROUTER_MODEL
    _keys(tmp_path, OPENROUTER_API_KEY="sk-or-x", ANTHROPIC_API_KEY=ANTHROPIC)
    assert connect.apply(tmp_path, ["opencode"]) == ["opencode: model left to OpenCode"]
    assert "model" not in _json(cfg)


def test_opencode_user_model_is_kept(tmp_path: Path) -> None:
    cfg = tmp_path / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('{"model": "anthropic/claude-x"}')
    _keys(tmp_path, OPENROUTER_API_KEY="sk-or-x")
    assert connect.apply(tmp_path, ["opencode"]) == []
    assert _json(cfg)["model"] == "anthropic/claude-x"


def test_opencode_hand_written_jsonc_is_not_rewritten(tmp_path: Path) -> None:
    cfg = tmp_path / ".config" / "opencode" / "opencode.json"
    cfg.parent.mkdir(parents=True)
    text = '{\n  // my servers\n  "mcp": {},\n}\n'
    cfg.write_text(text)
    _keys(tmp_path, OPENROUTER_API_KEY="sk-or-x")
    assert connect.apply(tmp_path, ["opencode"]) == []
    assert cfg.read_text() == text


def test_pi_drops_retired_model_and_syncs_its_openrouter_key(tmp_path: Path) -> None:
    agent = tmp_path / ".pi" / "agent"
    agent.mkdir(parents=True)
    stale = sorted(connect.STALE_PI_MODELS)[0]
    (agent / "settings.json").write_text(
        json.dumps({"defaultModel": stale, "defaultProvider": "openrouter", "theme": "x"})
    )
    (agent / "auth.json").write_text(
        json.dumps({"openrouter": {"type": "api_key", "key": "sk-or-old"}})
    )
    # Pi holds the key the Lab saved: the Lab owns that entry from now on.
    _keys(tmp_path, OPENROUTER_API_KEY="sk-or-old")
    assert connect.apply(tmp_path, ["pi"]) == ["pi: retired model removed"]
    assert _json(agent / "settings.json") == {"theme": "x"}
    _keys(tmp_path, OPENROUTER_API_KEY="sk-or-new")
    assert connect.apply(tmp_path, ["pi"]) == ["pi: OpenRouter key updated"]
    assert _json(agent / "auth.json")["openrouter"]["key"] == "sk-or-new"
    _keys(tmp_path)
    assert connect.apply(tmp_path, ["pi"]) == ["pi: OpenRouter key removed"]
    assert "openrouter" not in _json(agent / "auth.json")


def test_pi_keeps_a_key_the_user_gave_pi(tmp_path: Path) -> None:
    """A Pi /login key (or one seeded from an export) is not the Lab's to drop."""
    agent = tmp_path / ".pi" / "agent"
    agent.mkdir(parents=True)
    mine = {"openrouter": {"type": "api_key", "key": "sk-or-mine"}}
    (agent / "auth.json").write_text(json.dumps(mine))
    _keys(tmp_path)
    assert connect.apply(tmp_path, ["pi"]) == []
    _keys(tmp_path, OPENROUTER_API_KEY="sk-or-lab")
    assert connect.apply(tmp_path, ["pi"]) == []
    assert _json(agent / "auth.json") == mine


def test_unreadable_agent_file_is_left_alone(tmp_path: Path) -> None:
    (tmp_path / ".claude.json").write_text("{not json")
    _keys(tmp_path, ANTHROPIC_API_KEY=ANTHROPIC, OPENAI_API_KEY=OPENAI)
    actions = connect.apply(tmp_path)
    assert (tmp_path / ".claude.json").read_text() == "{not json"
    assert "codex: API key login written" in actions  # the others still run


def test_codex_mcp_servers_get_the_cache_variables_in_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setattr(connect, "_in_session", lambda: True)
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    cfg.write_text(
        "check_for_update_on_startup = false\n\n"
        '[mcp_servers.fetch]\ncommand = "uvx"\nargs = ["mcp-server-fetch"]\n\n'
        '[mcp_servers.remote]\nurl = "https://example.org/mcp"\n\n'
        '[mcp_servers.mine]\ncommand = "x"\nenv_vars = ["FOO"]\n\n'
        '[mcp_servers.memory.env]\nA = "b"\n\n'
        '[mcp_servers.memory]\ncommand = "npx"\n'
    )
    assert connect.apply(tmp_path, ["codex"]) == [
        "codex: background daemon off (starts reliably)",
        "codex: MCP servers use the $SCRATCH caches (fetch, memory)",
    ]
    servers = tomllib.loads(cfg.read_text())["mcp_servers"]
    assert servers["fetch"]["env_vars"] == list(connect.CODEX_MCP_ENV_VARS)
    assert servers["memory"]["env_vars"] == list(connect.CODEX_MCP_ENV_VARS)
    assert servers["memory"]["env"] == {"A": "b"}
    assert "env_vars" not in servers["remote"]  # not started by Codex
    assert servers["mine"]["env_vars"] == ["FOO"]  # the user's choice
    assert connect.apply(tmp_path, ["codex"]) == []


def test_codex_user_daemon_choice_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(connect, "_in_session", lambda: True)
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    text = "check_for_update_on_startup = true\n\n[features]\ndaemon_auto_start = true\n"
    cfg.write_text(text)
    assert connect.apply(tmp_path, ["codex"]) == []
    assert cfg.read_text() == text


def test_codex_inline_mcp_server_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(connect, "_in_session", lambda: True)
    cfg = tmp_path / ".codex" / "config.toml"
    cfg.parent.mkdir()
    text = (
        "check_for_update_on_startup = false\n"
        'mcp_servers = { x = { command = "y" } }\n\n'
        "[features]\ndaemon_auto_start = false\n"
    )
    cfg.write_text(text)
    assert connect.apply(tmp_path, ["codex"]) == []
    assert cfg.read_text() == text

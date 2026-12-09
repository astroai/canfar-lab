"""Make a saved provider key work in each agent with no extra step.

Most agent CLIs read their key from the environment (``~/.canfar/lab/.env``,
sourced by every shell). A few need one more thing before an interactive
session uses it, and the Lab does that for the user:

* **Claude Code** asks "Do you want to use this API key?" on first use and runs
  a theme/onboarding screen: the key is pre-approved in ``~/.claude.json``
  (only when no Claude subscription login exists, so a subscription is never
  silently replaced by API billing).
* **Codex**'s TUI ignores ``OPENAI_API_KEY``: it needs ``~/.codex/auth.json``
  in API-key mode (what ``codex login --with-api-key`` writes). A ChatGPT
  login is never replaced.
* **Antigravity** reads ``GEMINI_API_KEY`` only with ``"modelProvider":
  "gemini"`` in its settings (not set when a Google login exists).
* **OpenCode** with only an OpenRouter key picks an arbitrary model (an image
  model, in testing): a coding model is set while nothing else is chosen.
* **Pi** keeps an OpenRouter copy in ``~/.pi/agent/auth.json``: it follows
  the saved key, and a model the Lab once set that no longer exists goes.

Every change the Lab makes is recorded (as a hash, never a value) in
``~/.canfar/lab/connect.json`` so it can undo exactly that when the key is
cleared, and leave anything the user set alone.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

#: OpenRouter model OpenCode gets when OpenRouter is its only provider (the
#: same coding model Pi picks for OpenRouter by default).
OPENCODE_OPENROUTER_MODEL = "openrouter/moonshotai/kimi-k2.7-code"
#: Model ids older Lab bundles wrote that OpenRouter no longer serves.
STALE_PI_MODELS = frozenset({"openrouter/google/gemini-2.5-flash", "google/gemini-2.5-flash"})
#: Keys that give OpenCode a provider of its own (then it chooses a model itself).
OPENCODE_OTHER_KEYS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENCODE_API_KEY",
    "GEMINI_API_KEY",
    "DEEPSEEK_API_KEY",
)


def _state_path(home: Path) -> Path:
    return home / ".canfar" / "lab" / "connect.json"


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _load_state(home: Path) -> dict[str, Any]:
    try:
        data = json.loads(_state_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(home: Path, state: dict[str, Any]) -> None:
    from canfar_lab.agent.keys import _write_private

    _write_private(_state_path(home), json.dumps(state, indent=2, sort_keys=True) + "\n")


def _read_json(path: Path) -> dict[str, Any] | None:
    """A JSON object, ``{}`` when the file is missing, ``None`` when unreadable."""
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_json(path: Path, data: dict[str, Any], *, private: bool = False) -> None:
    text = json.dumps(data, indent=2) + "\n"
    if private:
        from canfar_lab.agent.keys import _write_private

        _write_private(path, text)
        return
    from canfar_lab.utils.json_utils import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, text)


def key_values(home: Path) -> dict[str, str]:
    """The saved keys (``~/.canfar/lab/.env``): what a new Terminal shell exports."""
    from canfar_lab.agent.setup import _read_dotenv_value, openrouter_dotenv_path
    from canfar_lab.agent.support import load_support

    dotenv = openrouter_dotenv_path(home)
    names = {r.key for r in load_support().routers} | {k.key for k in load_support().shared_keys}
    out: dict[str, str] = {}
    for name in sorted(names):
        value = _read_dotenv_value(dotenv, name)
        if value:
            out[name] = value
    return out


# --------------------------------------------------------------------------
# Per agent. Each returns action lines; *keys* holds the saved values.
# --------------------------------------------------------------------------


def _claude(home: Path, keys: dict[str, str], state: dict[str, Any]) -> list[str]:
    key = keys.get("ANTHROPIC_API_KEY")
    if not key or (home / ".claude" / ".credentials.json").is_file():
        return []  # no key, or a subscription login that must keep working
    path = home / ".claude.json"
    data = _read_json(path)
    if data is None:
        return []
    tail = key[-20:]
    responses = data.get("customApiKeyResponses")
    if not isinstance(responses, dict):
        responses = {}
    approved = [x for x in responses.get("approved") or [] if isinstance(x, str)]
    rejected = [x for x in responses.get("rejected") or [] if isinstance(x, str) and x != tail]
    changed = tail not in approved or len(rejected) != len(responses.get("rejected") or [])
    if tail not in approved:
        approved.append(tail)
    if not data.get("hasCompletedOnboarding"):
        data["hasCompletedOnboarding"] = True
        changed = True
    if not changed:
        return []
    data["customApiKeyResponses"] = {"approved": approved[-20:], "rejected": rejected}
    _write_json(path, data, private=True)
    return ["claude: API key approved"]


def _in_session() -> bool:
    from canfar_lab.shell.session_env import install_scratch_dir

    return install_scratch_dir() is not None


#: Codex settings for a session, each set only when the user has not set it:
#: no "Update now" prompt (it would install a second Codex in $HOME), and no
#: background app-server daemon. The daemon downloads its own ~450 MB release
#: into ~/.codex/packages at the first start of each session, and the first
#: TUI often fails to reach it while it starts ("rerun with --no-daemon");
#: without it the TUI runs its app server in-process (checked with 0.174).
CODEX_SESSION_SETTINGS: dict[str, tuple[Any, str]] = {
    "check_for_update_on_startup": (False, "update prompt off (the Lab updates it)"),
    "features.daemon_auto_start": (False, "background daemon off (starts reliably)"),
}


def _codex_no_update_prompt(home: Path) -> list[str]:
    """Apply :data:`CODEX_SESSION_SETTINGS` in a session."""
    from canfar_lab.agent.agent_config import _edit_toml
    from canfar_lab.utils.json_utils import atomic_write_text
    from canfar_lab.utils.toml_compat import tomllib

    cfg = home / ".codex" / "config.toml"
    if not cfg.is_file() or not _in_session():
        return []
    text = cfg.read_text(encoding="utf-8")
    try:
        data = tomllib.loads(text)
    except Exception:  # noqa: BLE001 — a broken config is left to `agent verify --fix`
        return []
    edits: dict[str, Any] = {}
    actions: list[str] = []
    for dotted, (value, note) in CODEX_SESSION_SETTINGS.items():
        node: Any = data
        for part in dotted.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        if node is None:
            edits[dotted] = value
            actions.append(f"codex: {note}")
    if not edits:
        return []
    new = _edit_toml(text, edits, [])
    try:
        tomllib.loads(new)
    except Exception:  # noqa: BLE001 — never write a config Codex cannot read
        return []
    atomic_write_text(cfg, new)
    return actions


#: Codex starts MCP servers with a trimmed environment (HOME, PATH, …), so
#: npx/uvx servers would fill ~/.npm and ~/.cache/uv on the home disk
#: (~160 MB) instead of the session's caches on $SCRATCH. Forwarded by name;
#: a name unset in the shell is skipped by Codex.
CODEX_MCP_ENV_VARS: tuple[str, ...] = (
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "UV_CACHE_DIR",
    "UV_TOOL_DIR",
    "UV_PYTHON_INSTALL_DIR",
    "npm_config_cache",
    "TMPDIR",
)


def _codex_mcp_env(home: Path) -> list[str]:
    """In a session, forward the cache variables to Codex's local MCP servers."""
    import re

    from canfar_lab.agent.agent_config import _edit_toml
    from canfar_lab.utils.json_utils import atomic_write_text
    from canfar_lab.utils.toml_compat import tomllib

    cfg = home / ".codex" / "config.toml"
    if not cfg.is_file() or not _in_session():
        return []
    text = cfg.read_text(encoding="utf-8")
    try:
        servers = tomllib.loads(text).get("mcp_servers")
    except Exception:  # noqa: BLE001 — a broken config is left to `agent verify --fix`
        return []
    if not isinstance(servers, dict):
        return []
    edits: dict[str, Any] = {}
    for name, server in servers.items():
        # Only servers Codex starts itself, written as their own [table] (an
        # inline table cannot take one more key with a line edit).
        if not (isinstance(server, dict) and server.get("command")) or "env_vars" in server:
            continue
        if not re.fullmatch(r"[A-Za-z0-9_-]+", name):
            continue
        if not re.search(rf"(?m)^\s*\[mcp_servers\.{re.escape(name)}\]\s*(#.*)?$", text):
            continue
        edits[f"mcp_servers.{name}.env_vars"] = list(CODEX_MCP_ENV_VARS)
    if not edits:
        return []
    new = _edit_toml(text, edits, [])
    try:
        if tomllib.loads(new).get("mcp_servers", {}).keys() != servers.keys():
            return []
    except Exception:  # noqa: BLE001 — never write a config Codex cannot read
        return []
    atomic_write_text(cfg, new)
    names = ", ".join(sorted(k.split(".")[1] for k in edits))
    return [f"codex: MCP servers use the $SCRATCH caches ({names})"]


def _codex(home: Path, keys: dict[str, str], state: dict[str, Any]) -> list[str]:
    actions = _codex_no_update_prompt(home) + _codex_mcp_env(home)
    return actions + _codex_login(home, keys, state)


def _codex_login(home: Path, keys: dict[str, str], state: dict[str, Any]) -> list[str]:
    key = keys.get("OPENAI_API_KEY")
    path = home / ".codex" / "auth.json"
    data = _read_json(path)
    ours = state.get("codex_auth")
    if key:
        if data is None or (data and data.get("auth_mode") != "apikey"):
            return []  # a ChatGPT login (or a file we cannot read): leave it
        if data.get("OPENAI_API_KEY") == key:
            state["codex_auth"] = _digest(key)
            return []
        _write_json(path, {"auth_mode": "apikey", "OPENAI_API_KEY": key}, private=True)
        state["codex_auth"] = _digest(key)
        return ["codex: API key login written"]
    if ours and data and data.get("auth_mode") == "apikey":
        stored = data.get("OPENAI_API_KEY")
        if isinstance(stored, str) and _digest(stored) == ours:
            path.unlink(missing_ok=True)
            state.pop("codex_auth", None)
            return ["codex: API key login removed"]
    state.pop("codex_auth", None)
    return []


def _agy(home: Path, keys: dict[str, str], state: dict[str, Any]) -> list[str]:
    base = home / ".gemini" / "antigravity-cli"
    path = base / "settings.json"
    if keys.get("GEMINI_API_KEY"):
        if (base / "antigravity-oauth-token").exists():
            return []  # signed in with Google: that login stays in charge
        data = _read_json(path)
        if data is None or data.get("modelProvider"):
            return []
        data["modelProvider"] = "gemini"
        _write_json(path, data)
        state["agy_provider"] = True
        return ["agy: Gemini API key selected"]
    if state.pop("agy_provider", None):
        data = _read_json(path)
        if data and data.get("modelProvider") == "gemini":
            del data["modelProvider"]
            _write_json(path, data)
            return ["agy: Gemini API key unselected"]
    return []


def _opencode(home: Path, keys: dict[str, str], state: dict[str, Any]) -> list[str]:
    from canfar_lab.utils.json_utils import parse_jsonc, strip_jsonc, write_json

    path = home / ".config" / "opencode" / "opencode.json"
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
        data = parse_jsonc(text)
    except (OSError, ValueError):
        return []
    # A file with comments was written by hand: rewriting it would drop them.
    if not isinstance(data, dict) or strip_jsonc(text) != text:
        return []
    only_openrouter = bool(keys.get("OPENROUTER_API_KEY")) and not any(
        keys.get(k) for k in OPENCODE_OTHER_KEYS
    )
    ours = state.get("opencode_model")
    if only_openrouter and not data.get("model"):
        data["model"] = OPENCODE_OPENROUTER_MODEL
        write_json(path, data)
        state["opencode_model"] = OPENCODE_OPENROUTER_MODEL
        return [f"opencode: model {OPENCODE_OPENROUTER_MODEL}"]
    if not only_openrouter and ours and data.get("model") == ours:
        del data["model"]
        write_json(path, data)
        state.pop("opencode_model", None)
        return ["opencode: model left to OpenCode"]
    return []


def _pi(home: Path, keys: dict[str, str], state: dict[str, Any]) -> list[str]:
    actions: list[str] = []
    settings = home / ".pi" / "agent" / "settings.json"
    data = _read_json(settings)
    if data and data.get("defaultModel") in STALE_PI_MODELS:
        data.pop("defaultModel", None)
        if data.get("defaultProvider") == "openrouter":
            data.pop("defaultProvider", None)
        _write_json(settings, data)
        actions.append("pi: retired model removed")
    auth_path = home / ".pi" / "agent" / "auth.json"
    auth = _read_json(auth_path)
    entry = auth.get("openrouter") if auth else None
    if auth is None or not (isinstance(entry, dict) and entry.get("type") == "api_key"):
        return actions
    # Only an entry holding a key the Lab saved is the Lab's to change: a key
    # the user gave Pi's own /login (or an exported one) stays as it is.
    key = keys.get("OPENROUTER_API_KEY")
    have = str(entry.get("key") or "")
    if key and have == key:
        state["pi_openrouter"] = _digest(key)
        return actions
    if not have or state.get("pi_openrouter") != _digest(have):
        return actions
    if key:
        auth["openrouter"] = {"type": "api_key", "key": key}
        state["pi_openrouter"] = _digest(key)
        actions.append("pi: OpenRouter key updated")
    else:
        del auth["openrouter"]
        state.pop("pi_openrouter", None)
        actions.append("pi: OpenRouter key removed")
    _write_json(auth_path, auth, private=True)
    return actions


CONNECTORS: dict[str, Callable[[Path, dict[str, str], dict[str, Any]], list[str]]] = {
    "claude": _claude,
    "codex": _codex,
    "agy": _agy,
    "opencode": _opencode,
    "pi": _pi,
}


def apply(home: Path | None = None, agent_ids: list[str] | None = None) -> list[str]:
    """Bring each agent's own files in line with the saved keys. Never raises.

    *agent_ids* limits the work (an install); default is every agent. Values
    are read from the dotenv and written only into the agent's own login
    file, owner-only, as its own login command would.
    """
    home = home or Path.home()
    try:
        keys = key_values(home)
    except Exception:  # noqa: BLE001 — a broken key file must not break an install
        return []
    state = _load_state(home)
    before = dict(state)
    actions: list[str] = []
    for agent_id, fn in CONNECTORS.items():
        if agent_ids is not None and agent_id not in agent_ids:
            continue
        with contextlib.suppress(Exception):  # one agent's odd file never blocks the rest
            actions.extend(fn(home, keys, state))
    if state != before:
        with contextlib.suppress(Exception):
            _save_state(home, state)
    return actions

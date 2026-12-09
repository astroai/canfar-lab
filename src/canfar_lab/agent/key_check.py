"""Ask the provider whether a key works, before the agents rely on it.

One cheap authenticated GET per provider (a models list, or "who am I"). Three
outcomes, from the provider's own answer:

* ``ok`` — the provider accepted the key;
* ``invalid`` — the provider rejected it: ``message`` is the provider's own
  error text (with the key itself masked out), shown to the user as is;
* ``unknown`` — no answer (network, timeout, rate limit, server error): the
  key is kept, it just could not be checked.

Results are remembered in ``~/.canfar/lab/key-checks.json`` against a short
hash of the value (never the value), so the page shows the last answer for the
key that is saved now and drops it when the key changes.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OK = "ok"
INVALID = "invalid"
UNKNOWN = "unknown"
TIMEOUT_SEC = 10.0


@dataclass(frozen=True)
class Probe:
    url: str
    provider: str
    auth: str  # bearer | x-api-key | goog | basic
    headers: tuple[tuple[str, str], ...] = ()


PROBES: dict[str, Probe] = {
    "ANTHROPIC_API_KEY": Probe(
        "https://api.anthropic.com/v1/models?limit=1",
        "Anthropic",
        "x-api-key",
        (("anthropic-version", "2023-06-01"),),
    ),
    "OPENAI_API_KEY": Probe("https://api.openai.com/v1/models", "OpenAI", "bearer"),
    "OPENROUTER_API_KEY": Probe("https://openrouter.ai/api/v1/key", "OpenRouter", "bearer"),
    "GEMINI_API_KEY": Probe(
        "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1", "Google", "goog"
    ),
    "DEEPSEEK_API_KEY": Probe("https://api.deepseek.com/models", "DeepSeek", "bearer"),
    # Zen lists its models without a key too, but a key that is sent is checked.
    "OPENCODE_API_KEY": Probe("https://opencode.ai/zen/v1/models", "OpenCode", "bearer"),
    "CURSOR_API_KEY": Probe("https://api.cursor.com/v0/me", "Cursor", "basic"),
    "COPILOT_GITHUB_TOKEN": Probe(
        "https://api.github.com/user",
        "GitHub",
        "bearer",
        (("Accept", "application/vnd.github+json"), ("X-GitHub-Api-Version", "2022-11-28")),
    ),
}


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:16]


def _user_agent() -> str:
    try:
        from canfar_lab import __version__

        return f"canfar-lab/{__version__}"
    except Exception:  # noqa: BLE001
        return "canfar-lab"


def _request(probe: Probe, value: str) -> urllib.request.Request:
    headers = {"User-Agent": _user_agent(), "Accept": "application/json", **dict(probe.headers)}
    if probe.auth == "bearer":
        headers["Authorization"] = f"Bearer {value}"
    elif probe.auth == "x-api-key":
        headers["x-api-key"] = value
    elif probe.auth == "goog":
        headers["x-goog-api-key"] = value
    elif probe.auth == "basic":
        token = base64.b64encode(f"{value}:".encode()).decode()
        headers["Authorization"] = f"Basic {token}"
    return urllib.request.Request(probe.url, headers=headers, method="GET")


def _provider_message(body: bytes, value: str) -> str:
    """The provider's own error text, from the usual JSON shapes; key masked."""
    text = body.decode("utf-8", "replace").strip()
    message = ""
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or err.get("type") or "")
        elif isinstance(err, str):
            message = err
        if not message:
            message = str(data.get("message") or data.get("detail") or "")
    if not message and data is None and "<" not in text[:50]:
        message = text
    message = " ".join(message.split())
    if value and value in message:
        message = message.replace(value, "…" + value[-4:])
    return message[:300]


def _rejects(status: int, message: str) -> bool:
    """401/403 always; 400 when it is about the key (Google and xAI answer 400)."""
    if status in (401, 403):
        return True
    low = message.lower()
    return status == 400 and ("key" in low or "credential" in low or "token" in low)


def precheck(name: str, value: str) -> dict[str, Any] | None:
    """Rejections the provider would give anyway, without a network call."""
    if name == "COPILOT_GITHUB_TOKEN" and value.startswith("ghp_"):
        return {
            "status": INVALID,
            "provider": "GitHub",
            "message": "Classic tokens (ghp_…) do not work with Copilot CLI. Create a "
            "fine-grained token with the “Copilot Requests” permission.",
        }
    return None


def check(name: str, value: str, *, timeout: float = TIMEOUT_SEC) -> dict[str, Any]:
    """Ask the provider about *value*. Never raises; never returns the value."""
    probe = PROBES.get(name)
    early = precheck(name, value)
    if early is not None:
        return early
    if probe is None:
        return {"status": UNKNOWN, "provider": "", "message": "No check for this key."}
    try:
        with urllib.request.urlopen(_request(probe, value), timeout=timeout) as resp:  # noqa: S310 — fixed https URLs
            resp.read(1 << 16)
        return {
            "status": OK,
            "provider": probe.provider,
            "message": f"{probe.provider} accepted it.",
        }
    except urllib.error.HTTPError as exc:
        body = b""
        with contextlib.suppress(Exception):
            body = exc.read(1 << 16) or b""
        message = _provider_message(body, value)
        if _rejects(exc.code, message):
            return {
                "status": INVALID,
                "provider": probe.provider,
                "code": exc.code,
                "message": message or f"{probe.provider} refused the key (HTTP {exc.code}).",
            }
        why = "busy, try again later" if exc.code == 429 else f"HTTP {exc.code}"
        return {
            "status": UNKNOWN,
            "provider": probe.provider,
            "code": exc.code,
            "message": f"Could not check with {probe.provider} ({why}).",
        }
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return {
            "status": UNKNOWN,
            "provider": probe.provider,
            "message": f"Could not reach {probe.provider} ({reason}).",
        }


# --------------------------------------------------------------------------
# Remembered results
# --------------------------------------------------------------------------


def _record_path(home: Path) -> Path:
    return home / ".canfar" / "lab" / "key-checks.json"


def _load(home: Path) -> dict[str, Any]:
    try:
        data = json.loads(_record_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def remember(home: Path, name: str, value: str | None, result: dict[str, Any] | None) -> None:
    """Store *result* for this value of *name* (or forget it)."""
    from canfar_lab.agent.keys import _file_lock, _write_private

    path = _record_path(home)
    with _file_lock(path):
        data = _load(home)
        if value and result:
            data[name] = {
                "status": result.get("status", UNKNOWN),
                "provider": result.get("provider", ""),
                "message": result.get("message", ""),
                "checked_at": int(time.time()),
                "digest": _digest(value),
            }
        else:
            data.pop(name, None)
        _write_private(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


def last_results(home: Path) -> dict[str, dict[str, Any]]:
    """The last check of each key, only when it is about the value saved now."""
    from canfar_lab.agent.setup import _read_dotenv_value, openrouter_dotenv_path

    dotenv = openrouter_dotenv_path(home)
    out: dict[str, dict[str, Any]] = {}
    for name, row in _load(home).items():
        if not isinstance(row, dict):
            continue
        value = _read_dotenv_value(dotenv, name) or os.environ.get(name, "").strip()
        if value and row.get("digest") == _digest(value):
            out[name] = {k: row.get(k) for k in ("status", "provider", "message", "checked_at")}
    return out


def saved_value(home: Path, name: str) -> str | None:
    from canfar_lab.agent.setup import _read_dotenv_value, openrouter_dotenv_path

    return _read_dotenv_value(openrouter_dotenv_path(home), name) or None

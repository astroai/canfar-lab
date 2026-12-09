"""Model API keys shared by agent CLIs, marimo, and dsh.

Two stores hold the same secrets:

* ``~/.canfar/lab/.env`` — sourced by every login shell (CLI agents, marimo).
* ``$DSH_HOME/.credentials.yaml`` ``refs`` — hot-reloaded by a running dsh.

``set_key``/``unset_key`` write both; ``sync_keys`` reconciles them at Studio
prepare (newest file wins on conflict). Values never leave this module: every
public return value reports presence only.
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
import time
from collections.abc import Generator
from pathlib import Path
from typing import Any

import yaml

from canfar_lab.agent.setup import _read_dotenv_value, openrouter_dotenv_path
from canfar_lab.agent.support import load_support
from canfar_lab.errors import LabError

KEY_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
# The dotenv is sourced by bash: refuse anything a shell would reinterpret.
KEY_VALUE_RE = re.compile(r"^[A-Za-z0-9._~+/=:@-]{8,512}$")
LOCK_WAIT_SEC = 10.0
STALE_LOCK_SEC = 30.0


def credentials_path(home: Path) -> Path:
    from canfar_lab.studio_profile import dsh_home

    return dsh_home(home) / ".credentials.yaml"


def agent_key_map(root: Path | None = None) -> dict[str, tuple[str, list[str]]]:
    """Agent id -> (display name, provider keys it reads). The one mapping.

    A key counts when ``lab-agents.yaml`` lists it for the agent (Settings)
    or the registry wires it into the agent's config (``config.provider_key``
    / ``provider_keys``). The Settings agents, their key hints, the provider
    list's "used by" and ``canfar lab agent keys list`` all read this, so they
    cannot disagree. A Settings agent is named by its Settings label.
    """
    from canfar_lab.agent.registry import load_registry

    lab = _lab_agent_entries(root)
    out: dict[str, tuple[str, list[str]]] = {}
    for agent in load_registry(root):
        config = agent.get("config") or {}
        agent_id = str(agent["id"])
        label, lab_keys = lab.get(agent_id, (str(agent.get("name") or agent_id), []))
        wired = [config.get("provider_key"), *(config.get("provider_keys") or [])]
        names = [*lab_keys, *(str(k) for k in wired if k)]
        out[agent_id] = (label, list(dict.fromkeys(names)))
    return out


def _lab_agent_entries(root: Path | None = None) -> dict[str, tuple[str, list[str]]]:
    """``lab-agents.yaml`` as id -> (label, keys), unvalidated (see session.agents)."""
    from canfar_lab.agent.bundle_path import bundle_root

    try:
        raw = yaml.safe_load(((root or bundle_root()) / "lab-agents.yaml").read_text("utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    entries = raw.get("agents") if isinstance(raw, dict) else None
    out: dict[str, tuple[str, list[str]]] = {}
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("id"):
            agent_id = str(entry["id"])
            keys = [str(k) for k in entry.get("keys") or ()]
            out[agent_id] = (str(entry.get("label") or agent_id), keys)
    return out


def catalog() -> list[dict[str, Any]]:
    """Every key the UI can manage, with the agents that read it."""
    support = load_support()
    used_by: dict[str, list[str]] = {}
    labels: dict[str, str] = {}
    for name, agent_keys in agent_key_map().values():
        for key in agent_keys:
            used_by.setdefault(key, []).append(name)
            labels.setdefault(key, name)

    rows: list[dict[str, Any]] = []
    for shared in support.shared_keys:
        rows.append(
            {
                "key": shared.key,
                "label": shared.label,
                "signup_url": shared.signup_url,
                "notes": shared.notes,
                "dsh_route": None,
                "used_by": sorted(used_by.get(shared.key, [])),
            }
        )
    for router in support.routers:
        rows.append(
            {
                "key": router.key,
                "label": router.label or router.id,
                "signup_url": router.signup_url,
                "notes": router.notes,
                "dsh_route": router.provider_id,
                "used_by": ["Chat", *sorted(used_by.get(router.key, []))],
            }
        )
    known = {row["key"] for row in rows}
    secrets = {k for k in used_by if k.endswith(("_KEY", "_TOKEN"))}
    for key in sorted(secrets - known):
        rows.append(
            {
                "key": key,
                "label": labels[key],
                "signup_url": "",
                "notes": "",
                "dsh_route": None,
                "used_by": sorted(used_by[key]),
            }
        )
    return rows


def _dsh_keys() -> set[str]:
    return set(load_support().dsh_keys)


def _validate(name: str, value: str | None = None) -> None:
    known = {row["key"] for row in catalog()}
    if not KEY_NAME_RE.match(name) or name not in known:
        raise LabError(
            f"Unknown key name {name!r}.",
            hint="See `canfar lab agent keys list` for the supported names.",
        )
    if value is not None and not KEY_VALUE_RE.match(value):
        raise LabError(
            "That does not look like an API key (8-512 characters, no spaces or quotes).",
            hint="Paste the key exactly as the provider shows it.",
        )


def _write_private(path: Path, text: str) -> None:
    """Atomic replace; the temp file is born 0600 so the secret is never wider."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@contextlib.contextmanager
def _file_lock(path: Path, *, wait: float = LOCK_WAIT_SEC) -> Generator[None, None, None]:
    """dsh's writer lock: a ``wx``-created ``<file>.lock`` holding our pid."""
    lock = path.with_name(path.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + wait
    delay = 0.02
    while True:
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            with contextlib.suppress(OSError, ValueError):
                age = time.time() - lock.stat().st_mtime
                raw = lock.read_text(encoding="utf-8").strip()
                # /arc/home is shared across pods: a pid we cannot see may be
                # alive elsewhere, so also require the lock to be old.
                if age > STALE_LOCK_SEC and (not raw or not _pid_alive(int(raw))):
                    lock.unlink(missing_ok=True)
                    continue
            if time.monotonic() >= deadline:
                raise LabError(
                    f"Timed out waiting for {lock}.",
                    hint="Another writer holds it; retry, or delete the lock if stale.",
                ) from None
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
            continue
        with os.fdopen(fd, "w") as fh:
            fh.write(f"{os.getpid()}\n")
        break
    try:
        yield
    finally:
        lock.unlink(missing_ok=True)


def _read_credentials(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        # Never the parser's message: it can quote the offending line, i.e. a key.
        mark = getattr(exc, "problem_mark", None)
        where = f" (line {mark.line + 1})" if mark is not None else ""
        raise LabError(
            f"Cannot parse {path}{where}.",
            hint="Fix or remove the file; dsh refuses to start with it broken too.",
        ) from exc
    if doc is None:
        return {}
    if not isinstance(doc, dict) or doc.get("version", 1) != 1:
        raise LabError(
            f"{path} is not a version-1 dsh credentials document.",
            hint="Upgrade dsh or let it migrate the file first.",
        )
    return doc


def _credential_refs(home: Path) -> dict[str, str]:
    refs = _read_credentials(credentials_path(home)).get("refs") or {}
    return {str(k): str(v) for k, v in refs.items() if v} if isinstance(refs, dict) else {}


def _write_credential_ref(home: Path, name: str, value: str | None) -> bool:
    path = credentials_path(home)
    with _file_lock(path):
        doc = _read_credentials(path)
        raw = doc.get("refs")
        refs: dict[str, Any] = raw if isinstance(raw, dict) else {}
        if refs.get(name) == value or (value is None and name not in refs):
            return False
        if value is None:
            refs.pop(name, None)
        else:
            refs[name] = value
        out: dict[str, Any] = {"version": 1}
        if refs:
            out["refs"] = refs
        if doc.get("records"):
            out["records"] = doc["records"]
        _write_private(path, yaml.safe_dump(out, sort_keys=False, default_flow_style=False))
    return True


def _write_dotenv(home: Path, name: str, value: str | None) -> bool:
    path = openrouter_dotenv_path(home)
    # Settings serves /api/keys on several threads and the CLI may write at
    # the same time: an unlocked read-modify-write drops the other key.
    with _file_lock(path):
        return _write_dotenv_locked(path, name, value)


def _write_dotenv_locked(path: Path, name: str, value: str | None) -> bool:
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    out: list[str] = []
    found = False
    for raw in lines:
        stripped = raw.strip()
        key = stripped.partition("=")[0].strip()
        if not stripped.startswith("#") and "=" in stripped and key == name:
            if value is not None and not found:
                out.append(f"{name}={value}")
            found = True
            continue
        out.append(raw)
    if value is not None and not found:
        if out and out[-1].strip():
            out.append("")
        out.append(f"{name}={value}")
    if out == lines:
        return False
    _write_private(path, "\n".join(out) + "\n" if out else "")
    return True


#: The old hook: loads the keys once, when the shell starts.
LEGACY_DOTENV_HOOK = (
    "# astroai openrouter dotenv\n"
    '_astroai_dotenv="${HOME}/.canfar/lab/.env"\n'
    'if [[ -f "${_astroai_dotenv}" ]]; then\n'
    "  set -a\n"
    "  # shellcheck disable=SC1090\n"
    '  source "${_astroai_dotenv}"\n'
    "  set +a\n"
    "fi\n"
)

#: Sourced by every shell (``agent-env.sh``). Loads the saved keys, and in an
#: interactive shell reloads them before each prompt when Settings changed the
#: file, so a key saved in Settings works in a Terminal tab that is already
#: open (a cleared key is unset). Costs one file-date test per prompt.
DOTENV_HOOK = (
    "# astroai openrouter dotenv\n"
    '_astroai_dotenv="${HOME}/.canfar/lab/.env"\n'
    "_astroai_keys_load() {\n"
    '  local _n _stamp="${TMPDIR:-/tmp}/.astroai-keys.${USER:-u}.$$"\n'
    '  for _n in ${_astroai_key_names-}; do unset "${_n}"; done\n'
    "  _astroai_key_names=\n"
    '  [[ -f "${_astroai_dotenv}" ]] || return 0\n'
    '  _astroai_key_names="$(sed -n \'s/^\\([A-Z][A-Z0-9_]*\\)=.*/\\1/p\' "${_astroai_dotenv}"'
    " 2>/dev/null | tr '\\n' ' ')\"\n"
    "  set -a\n"
    "  # shellcheck disable=SC1090\n"
    '  source "${_astroai_dotenv}"\n'
    "  set +a\n"
    '  : > "${_stamp}" 2>/dev/null || true\n'
    "}\n"
    "_astroai_keys_refresh() {\n"
    '  local _stamp="${TMPDIR:-/tmp}/.astroai-keys.${USER:-u}.$$"\n'
    '  if [[ -f "${_astroai_dotenv}" && "${_astroai_dotenv}" -nt "${_stamp}" ]] \\\n'
    '     || [[ ! -f "${_astroai_dotenv}" && -n "${_astroai_key_names-}" ]]; then\n'
    "    _astroai_keys_load\n"
    "  fi\n"
    "}\n"
    "_astroai_keys_load\n"
    'if [[ $- == *i* && ";${PROMPT_COMMAND-};" != *";_astroai_keys_refresh;"* ]]; then\n'
    '  PROMPT_COMMAND="_astroai_keys_refresh${PROMPT_COMMAND:+;${PROMPT_COMMAND}}"\n'
    "fi\n"
)


def ensure_shell_hook(home: Path) -> None:
    """Make shells that read ``.bashrc`` load the saved keys, and reload them on change."""
    from canfar_lab.utils.json_utils import atomic_write_text

    hook = home / ".canfar" / "lab" / "agent-env.sh"
    text = hook.read_text(encoding="utf-8") if hook.is_file() else ""
    if "_astroai_keys_refresh" in text:
        return
    if LEGACY_DOTENV_HOOK in text:
        atomic_write_text(hook, text.replace(LEGACY_DOTENV_HOOK, DOTENV_HOOK, 1))
        return
    atomic_write_text(hook, DOTENV_HOOK + (("\n" + text) if text else ""))


def status(home: Path | None = None) -> list[dict[str, Any]]:
    """Catalog rows plus where each key is set (never the value)."""
    home = home or Path.home()
    dotenv = openrouter_dotenv_path(home)
    try:
        refs = _credential_refs(home)
    except LabError:
        refs = {}
    rows = []
    for row in catalog():
        name = row["key"]
        sources = []
        if _read_dotenv_value(dotenv, name):
            sources.append("studio")
        if name in refs:
            sources.append("assistant")
        if os.environ.get(name, "").strip():
            sources.append("environment")
        rows.append({**row, "present": bool(sources), "sources": sources})
    return rows


def _checks_on() -> bool:
    return os.environ.get("CANFAR_LAB_KEY_CHECK", "1").strip().lower() not in ("0", "false", "no")


def set_key(home: Path | None, name: str, value: str, *, check: bool = True) -> dict[str, Any]:
    """Save one key; first ask its provider, and save nothing when it says no.

    The provider's own error text comes back in the :class:`LabError`. When
    the provider cannot be reached the key is saved and the result says so.
    """
    from canfar_lab.agent import key_check

    home = home or Path.home()
    value = value.strip()
    _validate(name, value)
    result: dict[str, Any] | None = None
    if check and _checks_on():
        result = key_check.check(name, value)
        if result["status"] == key_check.INVALID:
            provider = result.get("provider") or "The provider"
            raise LabError(
                f"{provider} rejected this key: {result['message']}",
                hint="Nothing was saved. Copy the whole key again from the provider, "
                "or create a new one.",
            )
    changed = _write_dotenv(home, name, value)
    if name in _dsh_keys():
        changed = _write_credential_ref(home, name, value) or changed
        _remember_synced(home, name, value)
    ensure_shell_hook(home)
    from canfar_lab.agent import connect

    with contextlib.suppress(Exception):  # the check record is a nicety
        key_check.remember(home, name, value, result)
    return {
        "key": name,
        "present": True,
        "changed": changed,
        "check": result,
        "connected": connect.apply(home),
    }


def check_saved_key(home: Path | None, name: str) -> dict[str, Any]:
    """Ask the provider about the key saved now (Settings "Check" button)."""
    from canfar_lab.agent import key_check

    home = home or Path.home()
    _validate(name)
    value = key_check.saved_value(home, name)
    if not value:
        raise LabError(f"{name} is not saved.", hint="Paste the key first.")
    result = key_check.check(name, value)
    with contextlib.suppress(Exception):
        key_check.remember(home, name, value, result)
    return {"key": name, "check": result}


def unset_key(home: Path | None, name: str) -> dict[str, Any]:
    home = home or Path.home()
    _validate(name)
    changed = _write_dotenv(home, name, None)
    if name in _dsh_keys():
        changed = _write_credential_ref(home, name, None) or changed
        _remember_synced(home, name, None)
    from canfar_lab.agent import connect, key_check

    with contextlib.suppress(Exception):
        key_check.remember(home, name, None, None)

    return {"key": name, "present": False, "changed": changed, "connected": connect.apply(home)}


def _sync_record_path(home: Path) -> Path:
    return home / ".canfar" / "lab" / "key-sync.json"


def _digest(value: str | None) -> str | None:
    import hashlib

    return hashlib.sha256(value.encode()).hexdigest() if value else None


def _load_sync_record(home: Path) -> dict[str, str]:
    import json

    try:
        data = json.loads(_sync_record_path(home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in data.items()} if isinstance(data, dict) else {}


def _save_sync_record(home: Path, record: dict[str, str]) -> None:
    import json

    _write_private(_sync_record_path(home), json.dumps(record, indent=2, sort_keys=True) + "\n")


def _remember_synced(home: Path, name: str, value: str | None) -> None:
    with _file_lock(_sync_record_path(home)):
        record = _load_sync_record(home)
        digest = _digest(value)
        if record.get(name) == digest:
            return
        if digest:
            record[name] = digest
        else:
            record.pop(name, None)
        _save_sync_record(home, record)


def sync_keys(home: Path | None = None) -> list[str]:
    """Reconcile dsh-route keys between the shared dotenv and dsh credentials.

    A three-way merge against the value both stores last agreed on (kept as a
    hash in ``key-sync.json``): a key added or changed in one store is copied
    to the other, and a key deleted from one store is deleted from the other.
    Only when both changed does the more recently modified file win. Returns
    the key names that changed.
    """
    home = home or Path.home()
    dotenv = openrouter_dotenv_path(home)
    creds = credentials_path(home)
    refs = _credential_refs(home)
    record = _load_sync_record(home)
    dotenv_newer = dotenv.is_file() and (
        not creds.is_file() or dotenv.stat().st_mtime >= creds.stat().st_mtime
    )
    changed: list[str] = []
    for name in sorted(_dsh_keys()):
        env_val = _read_dotenv_value(dotenv, name) or None
        ref_val = refs.get(name) or None
        last = record.get(name)
        if env_val == ref_val:
            agreed = _digest(env_val)
            if agreed:
                record[name] = agreed
            else:
                record.pop(name, None)
            continue
        env_changed = _digest(env_val) != last
        ref_changed = _digest(ref_val) != last
        take_env = env_changed and (not ref_changed or dotenv_newer)
        value = env_val if take_env else ref_val
        if value is not None and not KEY_VALUE_RE.match(value):
            continue
        if take_env:
            _write_credential_ref(home, name, value)
        else:
            _write_dotenv(home, name, value)
        if value:
            record[name] = _digest(value) or ""
        else:
            record.pop(name, None)
        changed.append(name)
    if record != _load_sync_record(home):
        _save_sync_record(home, record)
    return changed

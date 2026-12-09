"""The Settings agents: status, install/update/remove, setup, keys, restore.

The list lives in ``data/agent/lab-agents.yaml``; install, config and verify
details come from the agent registry (``data/agent/agents/*.yaml``). Which
provider keys an agent reads comes from one mapping,
:func:`canfar_lab.agent.keys.agent_key_map`, and the provider rows from
:func:`providers`: the AI Agents tab renders both from the same state.
Binaries land on ``$SCRATCH`` and die with the session; the list of agents the
user installed is remembered on ``$HOME`` so :func:`restore` can reinstall
them at the next session start. Key values never leave
:mod:`canfar_lab.agent.keys`; everything here reports presence only.
"""

from __future__ import annotations

import contextlib
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from canfar_lab.agent.bundle_path import bundle_root
from canfar_lab.errors import LabError

SPEC_FILE = "lab-agents.yaml"


@dataclass(frozen=True)
class LabAgent:
    id: str
    label: str
    keys: tuple[str, ...]
    login: str
    auth_files: tuple[str, ...] = ()
    home_installs: tuple[str, ...] = ()
    account: str = ""
    login_after: str = ""


def _auth_path(raw: str, home: Path) -> Path:
    """The file an ``auth_files`` entry names (a ``#table`` suffix dropped)."""
    data = os.environ.get("XDG_DATA_HOME", "").strip() or str(home / ".local" / "share")
    text = raw.partition("#")[0].replace("{data}", data)
    if text.startswith("~/"):
        return home / text[2:]
    return Path(text)


def _db_has_rows(path: Path, table: str) -> bool | None:
    """Whether an SQLite table has a row: None when the file cannot be read."""
    import sqlite3

    if not table.isidentifier():
        return None
    try:
        # Read-only, so a running agent keeps its lock; the WAL is still read.
        with contextlib.closing(
            sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
        ) as db:
            return db.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return None


def signed_in(agent: LabAgent, home: Path) -> bool | None:
    """True when a login is saved, False when none is, None when undetectable.

    An ``auth_files`` entry is a file whose presence means signed in, or
    ``FILE#table``: an SQLite database where any row in ``table`` does
    (OpenCode 2 keeps logins in its database).
    """
    if not agent.auth_files:
        return None
    unreadable = False
    for raw in agent.auth_files:
        path = _auth_path(raw, home)
        if not path.exists():
            continue
        _file, sep, table = raw.partition("#")
        if not sep:
            return True
        rows = _db_has_rows(path, table)
        if rows:
            return True
        unreadable = unreadable or rows is None
    return None if unreadable else False


def _tree_bytes(path: Path) -> int:
    if path.is_symlink() or path.is_file():
        try:
            return path.lstat().st_size
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += (Path(root) / name).lstat().st_size
    return total


def _resolves_into(path: Path, roots: list[Path]) -> bool:
    """True when *path*, with every symlink on the way resolved, is under a root.

    ``Path.is_symlink`` only sees the last component: on CANFAR the Lab links
    ``~/.local/bin`` itself to ``$SCRATCH/.local/bin``, so ``~/.local/bin/agy``
    is the Lab's own scratch copy although no link is named ``agy``.
    """
    try:
        real = Path(os.path.realpath(path))
    except OSError:
        return False
    for root in roots:
        with contextlib.suppress(OSError):
            if real == root or real.is_relative_to(root):
                return True
    return False


def _home_root(home: Path, scratch: Path) -> bool:
    """The user chose to install agents in $HOME: copies there are the real ones."""
    from canfar_lab.agent.bin_root import ROOT_HOME, effective_root

    try:
        return effective_root(home, scratch) == ROOT_HOME
    except Exception:  # noqa: BLE001
        return False


def _lab_roots(scratch: Path) -> list[Path]:
    """Where the Lab's own agent copies live: $SCRATCH and the managed bin dirs."""
    roots = [scratch]
    with contextlib.suppress(Exception):
        from canfar_lab.agent.install_bins import managed_bin_roots

        roots.extend(Path(os.path.realpath(p)) for p in managed_bin_roots())
    return roots


def _home_install_paths(agent: LabAgent, home: Path) -> list[tuple[str, Path]]:
    """``(display, path)`` for each existing ``home_installs`` entry; ``*`` globs one name."""
    out: list[tuple[str, Path]] = []
    for raw in agent.home_installs:
        if not raw.startswith("~/"):
            continue
        rel = raw[2:]
        if "*" in rel:
            parent = home / rel.rpartition("/")[0]
            with contextlib.suppress(OSError):
                for path in sorted(parent.glob(rel.rpartition("/")[2])):
                    out.append(("~/" + str(path.relative_to(home)), path))
            continue
        path = home / rel
        if path.exists() or path.is_symlink():
            out.append((raw, path))
    return out


def home_copies(agent: LabAgent, home: Path | None = None) -> list[dict[str, Any]]:
    """Program copies of *agent* that really sit on $HOME (not the Lab's $SCRATCH one).

    Only in a session with ``$SCRATCH``: on a laptop the home *is* where the
    Lab installs, so nothing there is a stray copy. A path that resolves into
    $SCRATCH (directly, or through a linked parent such as ``~/.local/bin``)
    is the Lab's copy and is never reported.
    """
    home = _home(home)
    scratch = scratch_root()
    if scratch is None or _home_root(home, scratch):
        return []
    roots = _lab_roots(scratch)
    rows: list[dict[str, Any]] = []
    for raw, path in _home_install_paths(agent, home):
        if _resolves_into(path, roots):
            continue
        if path.is_symlink() and not path.exists():
            # A dangling link left by a removed self-update: harmless but stray.
            rows.append({"path": raw, "bytes": 0})
            continue
        rows.append({"path": raw, "bytes": _tree_bytes(path)})
    return rows


def remove_home_copies(agent_id: str, home: Path | None = None) -> dict[str, Any]:
    """Delete *agent_id*'s program copies from $HOME. Config and logins stay.

    Re-checks each path right before deleting it: anything that resolves into
    $SCRATCH is the Lab's own copy and is left alone.
    """
    agent = get_lab_agent(agent_id)
    home = _home(home)
    scratch = scratch_root()
    roots = _lab_roots(scratch) if scratch is not None else []
    removed: list[str] = []
    errors: list[str] = []
    freed = 0
    for row in home_copies(agent, home):
        path = home / row["path"][2:]
        if roots and _resolves_into(path, roots):
            continue
        print(f"Removing {row['path']}", flush=True)
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as exc:
            errors.append(f"{row['path']}: {exc}")
            continue
        removed.append(row["path"])
        freed += int(row["bytes"])
    return {
        "ok": not errors,
        "agent": agent_id,
        "removed": removed,
        "freed": freed,
        "errors": errors,
    }


def rehome(agent_id: str, home: Path | None = None) -> dict[str, Any]:
    """Remove *agent_id*'s home copies, then install it on $SCRATCH (one job)."""
    cleaned = remove_home_copies(agent_id, home)
    if not cleaned["ok"]:
        return cleaned
    result = install(agent_id)
    return {**result, "removed": cleaned["removed"], "freed": cleaned["freed"]}


def scratch_root() -> Path | None:
    raw = os.environ.get("SCRATCH", "").strip()
    return Path(raw).resolve() if raw and Path(raw).is_dir() else None


def lab_agents(root: Path | None = None) -> list[LabAgent]:
    """Load and check the Lab agent list against the registry and key catalog."""
    from canfar_lab.agent.keys import agent_key_map, catalog
    from canfar_lab.agent.registry_store import registry_ids

    path = (root or bundle_root()) / SPEC_FILE
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise LabError(f"Cannot read Lab agent list {path}: {exc}") from exc
    entries = raw.get("agents") if isinstance(raw, dict) else None
    if not isinstance(entries, list) or not entries:
        raise LabError(f"Lab agent list {path} has no agents")
    known_ids = registry_ids(root)
    known_keys = {row["key"] for row in catalog()}
    key_map = agent_key_map(root)
    agents: list[LabAgent] = []
    for entry in entries:
        if not isinstance(entry, dict) or not entry.get("id"):
            raise LabError(f"Lab agent entry needs an id: {entry!r}")
        agent_id = str(entry["id"])
        if agent_id not in known_ids:
            raise LabError(f"Lab agent {agent_id!r} is not in the agent registry")
        listed = [str(k) for k in entry.get("keys") or ()]
        unknown = [k for k in listed if k not in known_keys]
        if unknown:
            raise LabError(f"Lab agent {agent_id!r} lists unknown key(s): {', '.join(unknown)}")
        # The listed keys, then any the registry wires into its config.
        keys = tuple(k for k in key_map.get(agent_id, ("", listed))[1] if k in known_keys)
        agents.append(
            LabAgent(
                id=agent_id,
                label=str(entry.get("label") or agent_id),
                keys=keys,
                login=str(entry.get("login") or ""),
                auth_files=tuple(str(p) for p in entry.get("auth_files") or ()),
                home_installs=tuple(str(p) for p in entry.get("home_installs") or ()),
                account=str(entry.get("account") or "your account"),
                login_after=str(entry.get("login_after") or ""),
            )
        )
    if len({a.id for a in agents}) != len(agents):
        raise LabError(f"Lab agent list {path} repeats an id")
    return agents


def get_lab_agent(agent_id: str) -> LabAgent:
    from canfar_lab.agent.registry_store import resolve_agent_id

    agent_id = resolve_agent_id(agent_id)  # grok-build -> cursor
    for agent in lab_agents():
        if agent.id == agent_id:
            return agent
    raise LabError(
        f"{agent_id!r} is not an agent Settings offers.",
        hint="Agents: " + ", ".join(a.id for a in lab_agents()),
    )


def _home(home: Path | None) -> Path:
    return home or Path.home()


def _key_rows(home: Path) -> dict[str, dict[str, Any]]:
    """Catalog rows by key, with every label that key goes by.

    The catalog repeats a key once per router that reads it (OpenCode Go and
    OpenCode Zen share ``OPENCODE_API_KEY``): one row, both names.
    """
    from canfar_lab.agent.keys import status

    rows: dict[str, dict[str, Any]] = {}
    for row in status(home):
        first = rows.setdefault(row["key"], {**row, "labels": []})
        if row["label"] not in first["labels"]:
            first["labels"].append(row["label"])
    return rows


def _provider_label(labels: list[str]) -> str:
    """``OpenCode Go`` + ``OpenCode Zen`` -> ``OpenCode Go / Zen``."""
    if len(labels) < 2:
        return labels[0] if labels else ""
    head = labels[0].split(" ")[0]
    if all(lab.startswith(head + " ") for lab in labels):
        return labels[0] + "".join(f" / {lab[len(head) + 1 :]}" for lab in labels[1:])
    return " / ".join(labels)


def studio_keys() -> list[str]:
    """Keys the Chat tab (dsh) can use (catalog routes dsh serves), DeepSeek first."""
    from canfar_lab.agent.support import load_support

    names = dict.fromkeys(r.key for r in load_support().routers if r.dsh_route)
    return sorted(names, key=lambda k: k != "DEEPSEEK_API_KEY")


def providers(home: Path | None = None) -> list[dict[str, Any]]:
    """The provider API keys Settings manages: one row per key.

    Chat's keys (``support.yaml`` routes dsh serves) first, then the keys the
    Settings agents read (:func:`lab_agents`). Label and sign-up link come from
    the key catalog; ``used_by`` from the same agent list the page shows.
    Presence only, never a value.
    """
    from canfar_lab.agent import key_check

    home = _home(home)
    rows = _key_rows(home)
    try:
        checks = key_check.last_results(home)
    except Exception:  # noqa: BLE001 — the page renders without check results
        checks = {}
    studio = studio_keys()
    agents = lab_agents()
    names = dict.fromkeys([*studio, *(k for agent in agents for k in agent.keys)])
    return [
        {
            "key": name,
            "label": _provider_label(rows[name]["labels"]),
            "signup_url": rows[name].get("signup_url") or "",
            "present": bool(rows[name]["present"]),
            "sources": list(rows[name].get("sources") or []),
            "studio": name in studio,
            "used_by": (["Chat"] if name in studio else [])
            + [a.label for a in agents if name in a.keys],
            "agents": [a.id for a in agents if name in a.keys],
            "notes": rows[name].get("notes") or "",
            # The provider's last answer about the key saved now (or None).
            "check": checks.get(name) if rows[name]["present"] else None,
        }
        for name in names
        if name in rows
    ]


#: Older name of :func:`providers`.
lab_keys = providers


def status(home: Path | None = None, *, probe_version: bool = False) -> dict[str, Any]:
    """Every Lab agent with install/config state, plus the keys they read."""
    from canfar_lab.agent.registry_probe import registry_agent_status
    from canfar_lab.agent.registry_store import get_registry_agent
    from canfar_lab.agent.setup_state import remembered_agents

    home = _home(home)
    provider_rows = providers(home)
    by_key = {row["key"]: row for row in provider_rows}
    remembered = set(remembered_agents(home))
    rows: list[dict[str, Any]] = []
    for agent in lab_agents():
        reg = get_registry_agent(agent.id)
        assert reg is not None  # lab_agents() checked the registry
        probe = registry_agent_status(reg, home, probe_ver=probe_version)
        # The same rows as the provider list: one label, one presence.
        agent_keys: list[dict[str, Any]] = [
            {
                "key": k,
                "label": by_key[k]["label"] if k in by_key else k,
                "present": bool(by_key.get(k, {}).get("present")),
                "check": (by_key.get(k) or {}).get("check"),
                "signup_url": (by_key.get(k) or {}).get("signup_url") or "",
                "notes": (by_key.get(k) or {}).get("notes") or "",
            }
            for k in agent.keys
        ]
        login_ok = signed_in(agent, home)
        # A key the provider rejected does not count.
        has_key = any(
            k["present"] and (k["check"] or {}).get("status") != "invalid" for k in agent_keys
        )
        bad_key = any(
            k["present"] and (k["check"] or {}).get("status") == "invalid" for k in agent_keys
        )
        copies = home_copies(agent, home)
        # A copy the Lab flags as stray (home, off PATH in the image) does not
        # count: the Lab installs its own on $SCRATCH.
        installed = bool(probe["binary_ok"]) and not (copies and not probe["managed"])
        rows.append(
            {
                "id": agent.id,
                "label": agent.label,
                "summary": probe["summary"],
                "homepage": reg.get("homepage") or "",
                "installed": installed,
                "binary": probe["binary"],
                "binary_path": probe["binary_path"],
                "managed": probe["managed"],
                "home_install": probe["home_install"],
                "config": probe["config"],
                "config_ok": bool(probe["config_ok"]),
                "version": probe["version"],
                "remembered": agent.id in remembered,
                "needs_restore": agent.id in remembered and not installed,
                "login": agent.login,
                "login_after": agent.login_after,
                "account": agent.account,
                "home_copies": copies,
                "signed_in": login_ok,
                "keys": agent_keys,
                "has_key": has_key,
                "bad_key": bad_key,
                # Installed and able to call a model: a working key or a login
                # file. A login the Lab cannot see (keyring) is "maybe": the
                # page says how to sign in instead of claiming it is ready.
                "ready": installed and (has_key or login_ok is True),
                "connection": _connection(installed, has_key, bad_key, login_ok),
            }
        )
    return {"ok": True, "agents": rows, "keys": provider_rows}


def _connection(installed: bool, has_key: bool, bad_key: bool, login: bool | None) -> str:
    """One word for the page: what the agent will use to reach a model.

    ``key`` / ``login`` (ready), ``bad-key`` (the provider rejected the saved
    key and there is no login), ``unknown`` (a login the Lab cannot see may
    exist), ``none`` (nothing yet), ``-`` (not installed).
    """
    if not installed:
        return "-"
    if has_key:
        return "key"
    if login is True:
        return "login"
    if bad_key:
        return "bad-key"
    return "unknown" if login is None else "none"


def install(agent_id: str, *, setup: bool = True, dry_run: bool = False) -> dict[str, Any]:
    """Install one Lab agent's CLI, write its MCP/skills/config, remember it."""
    from canfar_lab.agent.registry_lifecycle import (
        install_registry_agent,
        setup_registry_agent,
    )
    from canfar_lab.agent.setup_state import remember_agent

    agent = get_lab_agent(agent_id)  # an alias (grok-build) is stored by id
    agent_id = agent.id
    actions: list[str] = []
    errors: list[str] = []
    if not dry_run:
        # Older copies in $HOME would make the installer refuse and shadow the
        # new $SCRATCH copy: they are programs only, so they simply go.
        cleaned = remove_home_copies(agent_id)
        actions.extend(f"removed from home:{path}" for path in cleaned["removed"])
    install_registry_agent(agent_id, dry_run=dry_run)
    actions.append(f"install:{agent_id}")
    if setup:
        result = setup_registry_agent(agent_id, dry_run=dry_run)
        actions.extend(str(a) for a in result.get("actions") or [])
        errors.extend(str(e) for e in result.get("errors") or [])
    if not dry_run:
        remember_agent(None, agent_id, installed=True)
        _connect(agent_id, actions)
        _lock_down(actions)
    return {"ok": not errors, "agent": agent_id, "actions": actions, "errors": errors}


def _connect(agent_id: str, actions: list[str]) -> None:
    """Wire the saved keys into this agent's own files (see :mod:`canfar_lab.agent.connect`)."""
    from canfar_lab.agent import connect

    actions.extend(f"key:{line}" for line in connect.apply(None, [agent_id]))


def _lock_down(actions: list[str]) -> None:
    """Owner-only access on the config/login dirs an install just created."""
    from canfar_lab.session import secrets

    with contextlib.suppress(Exception):  # never fail an install over a chmod
        actions.extend(f"private:{line}" for line in secrets.lock_down()["changed"])


def update(agent_id: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Refresh one Lab agent's CLI and re-apply its MCP/skills/config."""
    from canfar_lab.agent.registry_lifecycle import update_registry_agent
    from canfar_lab.agent.setup_state import remember_agent

    agent_id = get_lab_agent(agent_id).id  # an alias (grok-build) is stored by id
    result = update_registry_agent(agent_id, dry_run=dry_run)
    actions = [str(a) for a in result.get("actions") or []]
    if not dry_run and result.get("ok"):
        remember_agent(None, agent_id, installed=True)
        _connect(agent_id, actions)
        _lock_down(actions)
    return {
        "ok": bool(result.get("ok")),
        "agent": agent_id,
        "actions": actions,
        "errors": [str(e) for e in result.get("errors") or []],
    }


def remove(agent_id: str, *, purge: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Uninstall one Lab agent's CLI and forget it. Config on $HOME stays unless *purge*."""
    from canfar_lab.agent.registry_lifecycle import remove_registry_agent
    from canfar_lab.agent.setup_state import remember_agent

    agent_id = get_lab_agent(agent_id).id  # an alias (grok-build) is stored by id
    results = remove_registry_agent(agent_id, purge=purge, dry_run=dry_run)
    if not dry_run:
        remember_agent(None, agent_id, installed=False)
    errors = [str(r.get("detail")) for r in results if r.get("status") == "error"]
    return {"ok": not errors, "agent": agent_id, "actions": results, "errors": errors}


def setup(agent_id: str, *, force: bool = False, dry_run: bool = False) -> dict[str, Any]:
    """Write CANFAR MCP, skills and config into one Lab agent (no install)."""
    from canfar_lab.agent.registry_lifecycle import setup_registry_agent

    agent_id = get_lab_agent(agent_id).id  # an alias (grok-build) is stored by id
    result = setup_registry_agent(agent_id, force=force, dry_run=dry_run)
    errors = [str(e) for e in result.get("errors") or []]
    actions = [str(a) for a in result.get("actions") or []]
    if not dry_run:
        _connect(agent_id, actions)
    return {"ok": not errors, "agent": agent_id, "actions": actions, "errors": errors}


def pending_restore(home: Path | None = None) -> list[str]:
    """Remembered Lab agents whose CLI is missing from this session."""
    return [row["id"] for row in status(home)["agents"] if row["needs_restore"]]


def agent_names(agent_ids: list[str]) -> str:
    """``Claude Code``, ``Claude Code and Codex``, ``A, B and C`` for log lines."""
    labels = {a.id: a.label for a in lab_agents()}
    names = [labels.get(i, i) for i in agent_ids]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"


def restore(home: Path | None = None, *, dry_run: bool = False) -> dict[str, Any]:
    """Reinstall every remembered Lab agent missing from this session.

    Configs, MCP and skills persist on ``$HOME``, so only the binary is
    reinstalled. One failure does not stop the others.
    """
    names = pending_restore(home)
    results: list[dict[str, Any]] = []
    for agent_id in names:
        try:
            results.append(install(agent_id, setup=False, dry_run=dry_run))
        except LabError as exc:
            results.append({"ok": False, "agent": agent_id, "actions": [], "errors": [str(exc)]})
    return {
        "ok": all(r["ok"] for r in results),
        "agents": names,
        "results": results,
        "dry_run": dry_run,
    }


def _check_lab_key(name: str) -> None:
    if name not in studio_keys() and not any(name in agent.keys for agent in lab_agents()):
        raise LabError(f"{name!r} is not a key Chat or the Settings agents read.")


def set_key(name: str, value: str, home: Path | None = None) -> dict[str, Any]:
    """Store one key (both the shell dotenv and dsh refs). Returns presence only."""
    from canfar_lab.agent import keys

    _check_lab_key(name)
    return {"ok": True, **keys.set_key(_home(home), name, value)}


def check_key(name: str, home: Path | None = None) -> dict[str, Any]:
    """Ask the provider about the saved key again."""
    from canfar_lab.agent import keys

    _check_lab_key(name)
    return {"ok": True, **keys.check_saved_key(_home(home), name)}


def unset_key(name: str, home: Path | None = None) -> dict[str, Any]:
    from canfar_lab.agent import keys

    _check_lab_key(name)
    return {"ok": True, **keys.unset_key(_home(home), name)}

"""Review-bench (dsh panel) provisioning + credential plumbing.

Ships the ``~/dsh`` review bench inside the pip package so CANFAR images and
laptops get it without cloning ``~/dsh``. Single source of truth remains
``~/dsh``; ``data/review-bench/`` is a build-time copy
(``scripts/sync-review-bench.sh``).

Layout after ``canfar lab agent setup``::

    ~/.canfar/lab/review-bench/      # presets/ + skills/ + bin/ + validate.mjs
    ~/.dsh/profiles/web/cordis.patch.yml   # web preset root (idempotent)
    ~/.dsh/profiles/headless/cordis.yml    # empty list (presets are web-only)
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from pathlib import Path
from typing import TypedDict

import yaml

from canfar_lab.agent.bundle_path import review_bench_root as _vendored_root
from canfar_lab.agent.support import load_support
from canfar_lab.errors import LabError


class PanelRouteHealth(TypedDict):
    pinned: str | None
    keys_present: list[str]
    usable: bool


def __getattr__(name: str):
    """Expose ``DSH_KEYS`` / ``_KEY_TO_ROUTE`` from ``support.yaml``."""
    if name == "DSH_KEYS":
        return load_support().dsh_keys
    if name == "_KEY_TO_ROUTE":
        return load_support().key_to_route()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def vendored_review_bench_root() -> Path:
    """Vendored ``data/review-bench`` tree; LabError when sync is missing."""
    try:
        return _vendored_root()
    except FileNotFoundError as exc:
        raise LabError(
            str(exc),
            hint="Run scripts/sync-review-bench.sh (or reinstall canfar-lab)",
        ) from exc


def managed_bench_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".canfar" / "lab" / "review-bench"


def validate_preset(root: Path | None = None) -> tuple[list[str], list[str]]:
    """Python-side preset check (mirrors ``validate.mjs`` without node).

    astroai never presets models: any ``agentOptions.model`` pin is a
    failure (real schema validation lives in ``validate.mjs``).
    """
    root = root or vendored_review_bench_root()
    checks: list[str] = []
    failures: list[str] = []
    preset = root / "presets" / "review-bench" / "agent.cordis.yml"
    skill = root / "skills" / "review-panel" / "SKILL.md"
    for path, label in (
        (preset, "preset"),
        (skill, "skill"),
        (root / "skills" / "review-panel" / "references" / "rubric.md", "rubric"),
        (
            root / "skills" / "review-panel" / "references" / "panel-round1.js",
            "round1 workflow",
        ),
        (
            root / "skills" / "review-panel" / "references" / "brief-template.md",
            "brief template",
        ),
        (
            root / "skills" / "review-panel" / "references" / "report-template.md",
            "report template",
        ),
    ):
        if path.is_file():
            checks.append(f"{label}: {path.name} present")
        else:
            failures.append(f"{label}: missing {path}")
    if not preset.is_file():
        return checks, failures
    try:
        text = preset.read_text(encoding="utf-8")
    except OSError as exc:
        return checks, [f"preset: unreadable ({exc})"]

    # Tolerate the loader's `!!js <expr>` extension tag like install.sh does.
    class _Loader(yaml.SafeLoader):  # type: ignore[valid-type,misc]
        pass

    _Loader.add_multi_constructor("tag:yaml.org,2002:js", lambda _l, _s, _n: "__js__")
    try:
        entries = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as exc:
        return checks, [f"preset: invalid YAML ({exc})"]
    if not isinstance(entries, list):
        return checks, ["preset: composition is not a top-level list of rows"]
    checks.append("preset: top-level list parses")

    def _rows(items: list) -> list:
        out = []
        for entry in items:
            if not isinstance(entry, dict):
                continue
            out.append(entry)
            config = entry.get("config")
            if isinstance(config, list):
                out.extend(_rows(config))
        return out

    rows = _rows(entries)
    checks.append(f"preset: {len(rows)} rows")
    ids = {r.get("id") for r in rows if isinstance(r.get("id"), str)}
    for want in ("persona", "skill-filesystem", "tool-skill"):
        if want in ids:
            checks.append(f"preset: row {want} present")
        else:
            failures.append(f"preset: row {want} missing")
    lenses = sorted(i for i in ids if i.startswith(("ask-", "ask_")))
    if len(lenses) >= 14:
        checks.append(f"preset: {len(lenses)} persona lenses")
    else:
        failures.append(f"preset: only {len(lenses)} ask_* lenses (want 14)")
    for row in rows:
        config = row.get("config")
        agent_opts = config.get("agentOptions") if isinstance(config, dict) else None
        model = agent_opts.get("model") if isinstance(agent_opts, dict) else None
        if model is not None:
            failures.append(
                f"preset: row {row.get('id')} presets model ({model!r}) — "
                "canfar lab does not preset models"
            )
    if not any(".canfar/lab" in line for line in text.splitlines()):
        failures.append("preset: customSkillDirs does not mention the managed ~/.canfar/lab path")
    else:
        checks.append("preset: customSkillDirs points at the managed bench")
    return checks, failures


def ensure_review_bench(
    home: Path | None = None, *, dry_run: bool = False, force: bool = False
) -> bool:
    """Install the vendored bench to ``~/.canfar/lab/review-bench`` + dsh layers.

    Returns True when files were (or would be, under ``dry_run``) written.
    The web patch layer keeps user edits: a differing installed layer is left
    alone with a warning unless ``force`` (same semantics as ``~/dsh/install.sh``).
    """
    from canfar_lab.agent.setup import install_tree

    home = home or Path.home()
    src = vendored_review_bench_root()
    dst = managed_bench_dir(home)
    wrote = False
    for sub in ("presets", "skills", "bin"):
        if install_tree(src / sub, dst / sub, force=force, dry_run=dry_run):
            wrote = True
    for name in ("validate.mjs", "cordis.bench.patch.yml", "HOWTO.md", "README.md"):
        s, d = src / name, dst / name
        if not s.is_file():
            continue
        if d.is_file() and not force:
            continue
        wrote = True
        if not dry_run:
            d.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(s, d)

    # Legacy shim: ~/dsh remains usable when it matches the vendored copy.
    legacy = home / "dsh" / "presets" / "review-bench"
    link = dst / "presets" / "review-bench"
    if legacy.is_dir() and not dry_run:
        try:
            with contextlib.suppress(OSError):
                identical = _trees_identical(legacy, src / "presets" / "review-bench")
                if identical and (link.is_symlink() or not link.exists()):
                    if link.is_symlink():
                        link.unlink()
                    elif link.is_dir():
                        shutil.rmtree(link)
                    link.symlink_to(legacy, target_is_directory=True)
                    wrote = True
        except OSError:
            pass

    # Web preset root: managed bench. Idempotent; never clobber user edits.
    patch_src = src / "cordis.bench.patch.yml"
    target = home / ".dsh" / "profiles" / "web" / "cordis.patch.yml"
    if patch_src.is_file():
        if target.is_file() and _files_equal(target, patch_src):
            pass
        elif target.is_file() and not force:
            import warnings

            warnings.warn(
                f"Refusing to overwrite differing {target} "
                "(re-run with --force to replace; "
                "legacy ~/dsh/install.sh --force keeps a .bak)"
            )
        else:
            wrote = True
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(patch_src, target)

    headless = home / ".dsh" / "profiles" / "headless" / "cordis.yml"
    if not headless.is_file():
        wrote = True
        if not dry_run:
            headless.parent.mkdir(parents=True, exist_ok=True)
            headless.write_text("[]\n", encoding="utf-8")
    return wrote


def _files_equal(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _trees_identical(a: Path, b: Path) -> bool:
    files_a = sorted(p.relative_to(a) for p in a.rglob("*") if p.is_file())
    files_b = sorted(p.relative_to(b) for p in b.rglob("*") if p.is_file())
    if files_a != files_b:
        return False
    return all(_files_equal(a / rel, b / rel) for rel in files_a)


def _read_dotenv_value(path: Path, name: str) -> str | None:
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        if key.strip() == name:
            return val.strip().strip("'\"") or None
    return None


def _auth_json_key(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        node = data.get("opencode-go")
        if isinstance(node, dict) and node.get("key"):
            return str(node["key"]).strip() or None
    return None


def _opencode_db_key(path: Path) -> str | None:
    """The OpenCode Go key OpenCode 2 saved in its database (``opencode auth login``)."""
    import contextlib
    import sqlite3

    if not path.is_file():
        return None
    try:
        with contextlib.closing(
            sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=1)
        ) as db:
            rows = db.execute(
                "SELECT value FROM credential WHERE integration_id = 'opencode-go'"
                " ORDER BY active DESC, time_updated DESC"
            ).fetchall()
    except sqlite3.Error:
        return None
    for (raw,) in rows:
        try:
            node = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(node, dict) and node.get("key"):
            return str(node["key"]).strip() or None
    return None


def discover_dsh_keys(home: Path | None = None) -> dict[str, str]:
    """Find dsh provider keys: env → shared .env → opencode/Codex auth files."""
    home = home or Path.home()
    from canfar_lab.agent.setup import openrouter_dotenv_path

    dotenv = openrouter_dotenv_path(home)
    xdg = Path(os.environ.get("XDG_DATA_HOME", "") or home / ".local" / "share")
    found: dict[str, str] = {}
    for name in load_support().dsh_keys:
        candidates = [
            os.environ.get(name),
            _read_dotenv_value(dotenv, name),
        ]
        if name == "OPENCODE_API_KEY":
            candidates.append(_opencode_db_key(xdg / "opencode" / "opencode.db"))
            candidates.append(_auth_json_key(xdg / "opencode" / "auth.json"))
            candidates.append(_auth_json_key(home / ".local" / "share" / "opencode" / "auth.json"))
        for candidate in candidates:
            if candidate and candidate.strip():
                found[name] = candidate.strip()
                break
    return found


def ensure_dsh_dotenv(home: Path | None = None, *, dry_run: bool = False) -> dict[str, str]:
    """Import dsh keys found elsewhere (env, opencode auth) into ``~/.canfar/lab/.env``.

    Only a key neither store has ever held: once a key was synced, the Settings
    tab and dsh own it, so a removed or rotated key is not brought back from an
    old ``export`` or auth file. Returns the keys imported.
    """
    from canfar_lab.agent import keys as _keys
    from canfar_lab.agent.setup import openrouter_dotenv_path

    home = home or Path.home()
    dotenv = openrouter_dotenv_path(home)
    try:
        held = set(_keys._credential_refs(home)) | set(_keys._load_sync_record(home))
    except LabError:
        return {}  # unreadable credentials: sync_keys reports it
    imported = {
        name: value
        for name, value in discover_dsh_keys(home).items()
        if name not in held and _read_dotenv_value(dotenv, name) is None
    }
    if imported and not dry_run:
        for name, value in imported.items():
            _keys._write_dotenv(home, name, value)
        _keys.ensure_shell_hook(home)
    return imported


def read_dsh_pinned_provider(home: Path | None = None) -> str | None:
    """Return ``agent-default-model.provider`` from ``~/.dsh/settings.yaml``, if any."""
    home = home or Path.home()
    settings = home / ".dsh" / "settings.yaml"
    if not settings.is_file():
        return None
    try:
        loaded = yaml.safe_load(settings.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(loaded, dict):
        return None
    current = loaded.get("agent-default-model")
    if isinstance(current, dict) and current.get("provider"):
        return str(current["provider"])
    return None


def resolve_panel_route(
    home: Path | None = None,
    *,
    keys: dict[str, str] | None = None,
) -> PanelRouteHealth:
    """Key health for doctor/routers (read-only; never chooses a model).

    ``pinned`` is the user's ``agent-default-model.provider`` if set, reported
    as-is. ``usable`` means at least one provider key is present.
    """
    home = home or Path.home()
    present = keys if keys is not None else discover_dsh_keys(home)
    pinned = read_dsh_pinned_provider(home)
    return PanelRouteHealth(
        pinned=pinned,
        keys_present=sorted(present),
        usable=bool(present),
    )


def unserviceable_keys() -> set[str]:
    """Keys whose router dsh cannot accept as written.

    A hand-declared route (one the installed provider catalog does not ship)
    needs ``api`` and ``base_url``; dsh rejects an incomplete one where it is
    written, which would take the whole ``settings.yaml`` with it.
    """
    return {router.key for router in load_support().unserviceable_routes()}


def ensure_provider_entry(
    home: Path | None = None,
    *,
    route_id: str,
    dry_run: bool = False,
) -> str | None:
    """Ensure one provider credential reference exists; never touches agent-default-model.

    The key itself is not required at write time. ``apiKeyEnv`` is only a
    name — the secret can arrive later via Settings → Models,
    ``~/.canfar/lab/.env``, or ``$DSH_HOME/.credentials.yaml`` after the
    session is already up (CANFAR first-boot has no pre-session place to
    set it).
    """
    home = home or Path.home()
    catalog = load_support()
    router = catalog.router_by_id(route_id)
    if router is None or not router.serviceable():
        return None

    model_ids: tuple[str, ...] | None = None
    if router.hand_declared and router.base_url:
        from canfar_lab.agent.support import fetch_openai_compat_model_ids

        fetched = fetch_openai_compat_model_ids(router.base_url, timeout=3.0)
        # Live catalog wins; yaml seed is offline fallback only.
        model_ids = fetched if fetched else router.models
        if not model_ids:
            return None

    if dry_run:
        return router.provider_id

    from canfar_lab.studio_layer import (
        merge_llm_provider,
        settings_yaml_imported,
        studio_patch_path,
    )

    if settings_yaml_imported(home):
        # Live store is the profile patch. Recreating settings.yaml would make
        # the next dsh start import it again and replace the user's providers.
        patch = studio_patch_path(home)
        if router.native:
            merge_llm_provider(patch, router.provider_id, None)
            return router.provider_id
        wanted = router.provider_entry(model_ids=model_ids)
        if not wanted.get("models") and router.hand_declared:
            return None
        merge_llm_provider(patch, router.provider_id, wanted)
        return router.provider_id

    settings = home / ".dsh" / "settings.yaml"
    doc: dict = {}
    if settings.is_file():
        try:
            loaded = yaml.safe_load(settings.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                doc = loaded
        except (OSError, yaml.YAMLError):
            doc = {}
    providers = doc.setdefault("llm-pi-ai", {}).setdefault("providers", {})
    if not isinstance(providers, dict):
        providers = doc["llm-pi-ai"]["providers"] = {}
    if router.native:
        # Served by a dsh adapter of its own; an llm-pi-ai twin collides with it.
        if router.provider_id in providers:
            del providers[router.provider_id]
            _write_settings(settings, doc)
        return router.provider_id
    wanted = router.provider_entry(model_ids=model_ids)
    if not wanted.get("models") and router.hand_declared:
        return None
    if providers.get(router.provider_id) != wanted:
        providers[router.provider_id] = wanted
        _write_settings(settings, doc)
    return router.provider_id


def _write_settings(settings: Path, doc: dict) -> None:
    settings.parent.mkdir(parents=True, exist_ok=True)
    backup = settings.with_suffix(settings.suffix + ".pre-astroai.bak")
    if settings.is_file():
        with contextlib.suppress(OSError):
            shutil.copy2(settings, backup)
    settings.write_text(yaml.safe_dump(doc, sort_keys=True), encoding="utf-8")


def ensure_dsh_settings(
    home: Path | None = None,
    *,
    dry_run: bool = False,
) -> list[str]:
    """Seed provider credential refs for every serviceable support.yaml route.

    Writes ``llm-pi-ai.providers.<id> = {apiKeyEnv[, api, baseURL, models]}``.
    Never reads or writes ``agent-default-model``. ``ensure_default_model``
    fills that row later, and only when it is still empty. Hand-declared routes
    include a models catalog
    (dsh requires it). Keys are not required here: first-boot CANFAR has
    nowhere to put ``OPENCODE_API_KEY`` before Connect; the user pastes it
    in Settings after the session starts. Returns the ensured provider ids.
    """
    home = home or Path.home()
    catalog = load_support()
    ensured: list[str] = []
    for router in catalog.routers:
        if not router.serviceable():
            continue
        if dry_run:
            ensured.append(router.provider_id)
            continue
        if ensure_provider_entry(home, route_id=router.id, dry_run=False):
            ensured.append(router.provider_id)
    return ensured


FREE_ZEN_ROUTE = "opencode-zen"
#: Defaults older Studio releases wrote. Zen's free models answer only the
#: OpenCode client, so in dsh they fail every turn; dsh's own DeepSeek default
#: is the right fallback.
_OLD_SEEDED_DEFAULTS = {
    (FREE_ZEN_ROUTE, "deepseek-v4.1-flash-free"),
    (FREE_ZEN_ROUTE, "big-pickle"),
}
DEFAULT_MODEL_ROW = "agent-default-model"


def _complete_selection(raw: object) -> tuple[str, str] | None:
    if not isinstance(raw, dict):
        return None
    provider = str(raw.get("provider") or "").strip()
    model = str(raw.get("model") or "").strip()
    if provider and model:
        return provider, model
    return None


def drop_seeded_default_model(home: Path | None = None, *, dry_run: bool = False) -> bool:
    """Remove the free-Zen default an older Studio wrote; keep any real choice."""
    from canfar_lab.studio_layer import config_row, dsh_home, remove_patch_row, studio_patch_path

    home = home or Path.home()
    dropped = False
    patch = studio_patch_path(home)
    if _complete_selection(config_row(patch, DEFAULT_MODEL_ROW)) in _OLD_SEEDED_DEFAULTS:
        dropped = dry_run or remove_patch_row(patch, DEFAULT_MODEL_ROW)
    settings = dsh_home(home) / "settings.yaml"
    try:
        doc = yaml.safe_load(settings.read_text(encoding="utf-8")) if settings.is_file() else None
    except (OSError, yaml.YAMLError):
        doc = None
    if isinstance(doc, dict) and _complete_selection(doc.get(DEFAULT_MODEL_ROW)) in (
        _OLD_SEEDED_DEFAULTS
    ):
        if not dry_run:
            del doc[DEFAULT_MODEL_ROW]
            _write_settings(settings, doc)
        dropped = True
    return dropped


def next_fallback_provider(
    failed: str | None,
    keys: dict[str, str],
) -> str | None:
    """First key-present route that is not ``opencode-go`` (headless-safe).

    ``failed`` is informational: when the first attempt used the user's dsh
    default and hit an opencode-go session error, fall back to the first
    usable non-Go route. Never returns ``opencode-go``.
    """
    catalog = load_support()
    key_to_route = catalog.key_to_route()
    if failed is not None and failed != "opencode-go":
        seen_failed = False
        for key in catalog.dsh_keys:
            if key not in keys:
                continue
            route_id = key_to_route[key]
            if not seen_failed:
                if route_id == failed:
                    seen_failed = True
                continue
            if route_id == "opencode-go":
                continue
            return route_id
        return None
    for key in catalog.dsh_keys:
        if key not in keys:
            continue
        route_id = key_to_route[key]
        if route_id == "opencode-go":
            continue
        return route_id
    return None


def is_opencode_go_headless_error(message: str) -> bool:
    low = message.lower().replace("_", "").replace("-", "")
    return (
        "missingsessionid" in low
        or "xopencodesession" in low
        or ("console go" in low and ("400" in low or "401" in low or "403" in low))
        or ("opencode" in low and "session" in low and ("required" in low or "missing" in low))
        or ("zen" in low and "session" in low)
    )

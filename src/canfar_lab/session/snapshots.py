"""Session snapshots: save a session's work to ``/arc``, resume it in the next one.

CANFAR sessions are ephemeral: ``$SCRATCH`` (code, agent chats, Chat history)
is wiped at the end, ``/arc`` (home, projects) persists. A snapshot is one
directory on ``/arc`` that holds everything needed to pick up where you left
off::

    <root>/<name>/manifest.json        what is inside (format 2; see below)
    <root>/<name>/src.tar.zst          the code folder, when it lives on $SCRATCH
    <root>/<name>/repos/<repo>.bundle  commits no remote has      } when the code
    <root>/<name>/repos/<repo>.diff    uncommitted changes         } folder is not
    <root>/<name>/repos/<repo>.untracked.tar.zst  untracked files  } tarred
    <root>/<name>/env/<project>/...    lockfiles of untarred projects
    <root>/<name>/dsh-state.tar.zst    Chat (dsh) sessions and their index
    <root>/<name>/chats/<dir>.tar.zst  Terminal agents' conversation stores
    <root>/<name>/tabs.json            open Studio tabs and files

Rebuildable environments (``.pixi``, ``.venv``, caches) are left out; their
lockfiles stay and :func:`restore` (``install_envs``) rebuilds them.

Saving is incremental: a part whose fingerprint matches this session's
previous snapshot is hard-linked from it instead of packed again, so the
shutdown save usually packs only what changed in the last minutes.

``canfar lab save`` / ``canfar lab resume`` and the Settings page both call
:func:`save` and :func:`restore`; the older lockfile-only saves
(``~/.canfar/lab/saves``) stay readable via ``canfar lab resume`` and
``canfar lab save --env-only``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from canfar_lab.errors import LabError
from canfar_lab.session import snapshot_parts as parts
from canfar_lab.utils.env import env_int

MANIFEST = "manifest.json"
SRC_ARCHIVE = "src.tar.zst"
DSH_ARCHIVE = "dsh-state.tar.zst"
FORMAT_VERSION = 2
DEFAULT_EXCLUDES = (".pixi", ".venv", "__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache")
#: Work dirs restore leaves inside the code dir, and the session's own runtime
#: and temp dirs when they sit there (no $SCRATCH): never packed.
INTERNAL_EXCLUDES = (".snapshot-restore-*", ".snapshot-replaced-*", ".runtime-*", ".tmp-*")
#: What of dsh's state root is Chat history (the rest is caches, logs, tokens).
DSH_MEMBERS = (
    "sessions",
    "sessions.sqlite",
    "sessions.sqlite-wal",
    "sessions.sqlite-shm",
    "spill",
)
AUTO_PREFIX = "auto-"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TAR_TIMEOUT_SEC = env_int("CANFAR_LAB_SNAPSHOT_TIMEOUT", 3600)
#: Room left free on the snapshot disk after a save; below it, code is not tarred.
_HEADROOM = 200 * 1024 * 1024

Log = Callable[[str], None]


def _quiet(_line: str) -> None:
    return None


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------


def snapshot_root() -> Path:
    """Where snapshots live: the one resolved snapshot folder.

    ``$CANFAR_LAB_SNAPSHOTS_DIR`` (or ``$CANFAR_LAB_SNAPSHOT_DIR``), else the
    folder chosen in Settings (e.g. on ``/arc/projects``), else
    ``snapshots_dir`` in ``config.yaml``, else ``~/.canfar/lab/snapshots``
    (:meth:`LabSettings.snapshots_dir_origin`). Every reader and writer of
    snapshots goes through here.
    """
    return snapshot_root_origin()[0]


def snapshot_root_origin() -> tuple[Path, str]:
    """:func:`snapshot_root` and what chose it (env var name, settings, config, default)."""
    from canfar_lab.config.settings import LabSettings, get_settings

    try:
        settings = get_settings()
    except LabError:
        # A malformed config.yaml must not stop saves: the env, Settings and
        # the default still apply.
        settings = LabSettings.model_construct()
    return settings.snapshots_dir_origin()


def scratch_dir() -> Path | None:
    from canfar_lab.studio_paths import _scratch_dir

    return _scratch_dir(dict(os.environ))


def _layer_state_root(home: Path) -> Path | None:
    """The state root the Studio profile layer gave dsh, if it names one.

    ``canfar lab studio --prepare`` writes ``session-persistence-jsonl.root``
    as ``<state root>/sessions``; reading it back follows what dsh was
    actually told, wherever the root was resolved.
    """
    import yaml

    from canfar_lab.studio_paths import PROFILE_PATCH_FILENAME, profile_dir

    try:
        rows = yaml.safe_load((profile_dir(home) / PROFILE_PATCH_FILENAME).read_text("utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and row.get("id") == "session-persistence-jsonl":
            root = (row.get("config") or {}).get("root")
            if isinstance(root, str) and root.strip():
                path = Path(root.strip())
                return path.parent if path.name == "sessions" else path
    return None


def dsh_state_dir(scratch: Path | None, home: Path | None = None) -> Path | None:
    """Where Chat (dsh) keeps its sessions this session.

    The Studio profile layer's root when there is one, else
    ``resolve_state_root`` (``$SCRATCH/.studio-$USER``). Not
    ``$ASTROAI_STUDIO_STATE``: the image points that at its own runtime dir
    (``.dsh-$USER``: pnpm store, logs, tokens), which holds no chats.
    """
    layer = _layer_state_root(home or Path.home())
    if layer is not None:
        return layer
    if scratch is None:
        return None
    from canfar_lab.studio_paths import resolve_state_root

    return resolve_state_root(home or Path.home(), profile="canfar", scratch=scratch).path


def _check_name(name: str) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise LabError(
            f"Invalid snapshot name {name!r}.",
            hint="Use letters, digits, '.', '_' or '-' (max 64, no leading punctuation).",
        )
    return name


def session_id() -> str:
    """This session's id (Skaha), else the pod/host name: groups automatic saves."""
    for key in ("skaha_sessionid", "SKAHA_SESSIONID", "SKAHA_SESSION_ID", "HOSTNAME"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    import socket

    return socket.gethostname() or "local"


def _sweep_staging(root: Path, max_age_sec: float | None = None) -> None:
    """Remove half-written ``.<name>.staging-*`` dirs a killed save left on /arc.

    Another session sharing *root* may still be writing its own staging dir,
    and one pack alone may take ``TAR_TIMEOUT_SEC``: only dirs well past that
    are swept.
    """
    import time

    if max_age_sec is None:
        max_age_sec = max(6 * 3600, 3 * TAR_TIMEOUT_SEC)
    now = time.time()
    for entry in root.glob(".*.staging-*"):
        try:
            if entry.is_dir() and now - entry.stat().st_mtime > max_age_sec:
                shutil.rmtree(entry, ignore_errors=True)
        except OSError:
            continue


def default_name() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------
# tar | zstd
# --------------------------------------------------------------------------


def _need_tools() -> None:
    for tool in ("tar", "zstd"):
        if shutil.which(tool) is None:
            raise LabError(f"{tool} not found — cannot pack or unpack snapshots.")


def _pack(
    source: Path,
    dest: Path,
    excludes: tuple[str, ...],
    timeout: float | None = None,
    members: tuple[str, ...] = (".",),
    *,
    optional: bool = False,
) -> None:
    """Pack *members* of *source* (default: all of it) into *dest* (tar + zstd).

    *optional*: a member that is gone by the time tar reads it is skipped
    (SQLite removes its ``-wal``/``-shm`` when the last connection closes).
    """
    cmd = ["tar", "--use-compress-program=zstd -T0 -3", "-C", str(source)]
    if optional:
        cmd.append("--ignore-failed-read")
    cmd += [f"--exclude={pattern}" for pattern in excludes]
    cmd += ["-cf", str(dest), *members]
    try:
        proc = parts.run_bounded(cmd, timeout=timeout or TAR_TIMEOUT_SEC)
    except subprocess.TimeoutExpired as exc:
        raise LabError(f"Packing {source} took longer than {exc.timeout:.0f} s; stopped.") from exc
    # GNU tar exits 1 when a file changed while it was read; the archive is still usable.
    if proc.returncode not in (0, 1):
        raise LabError(f"Packing {source} failed: {proc.stderr.strip()[:400]}")


def _unpack(archive: Path, dest: Path) -> None:
    parts.untar(archive, dest, keep_existing=False)


# --------------------------------------------------------------------------
# Git summary (for the manifest and the Settings list)
# --------------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = parts.git(repo, *args, timeout=30)
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def repo_summary(src: Path) -> list[dict[str, Any]]:
    """Git repos directly under *src* (and *src* itself): branch, HEAD, dirty files."""
    candidates = [src, *sorted(p for p in src.iterdir() if p.is_dir())] if src.is_dir() else []
    repos: list[dict[str, Any]] = []
    for path in candidates:
        if not (path / ".git").exists():
            continue
        porcelain = _git(path, "status", "--porcelain")
        ahead = _git(path, "rev-list", "--count", "@{upstream}..HEAD")
        repos.append(
            {
                "path": "." if path == src else path.name,
                "branch": _git(path, "branch", "--show-current"),
                "head": _git(path, "rev-parse", "--short", "HEAD"),
                "remote": _git(path, "remote", "get-url", "origin"),
                "dirty": len([line for line in porcelain.splitlines() if line.strip()]),
                # Commits not on the remote; None when the branch tracks nothing.
                "ahead": int(ahead) if ahead.isdigit() else None,
            }
        )
    return repos


# --------------------------------------------------------------------------
# Fingerprints (cheap change detection, and reuse of unchanged parts)
# --------------------------------------------------------------------------


def _walk(
    src: Path, excludes: tuple[str, ...], git_objects: list[Path] | None = None
) -> tuple[int, int, int, list[str]]:
    """Count, size and newest mtime under *src*, skipping *excludes* and
    ``.git/objects`` (whose dirs are appended to *git_objects* when given)."""
    import fnmatch

    count = size = newest = 0
    names: list[str] = []
    for dirpath, dirnames, filenames in os.walk(src):
        if git_objects is not None and "objects" in dirnames and dirpath.endswith(".git"):
            git_objects.append(Path(dirpath) / "objects")
        dirnames[:] = [
            d
            for d in dirnames
            if not any(fnmatch.fnmatch(d, pat) for pat in excludes)
            and not (d == "objects" and dirpath.endswith(".git"))
        ]
        for fname in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, fname))
            except OSError:
                continue
            count += 1
            size += st.st_size
            newest = max(newest, int(st.st_mtime_ns))
        if dirpath == str(src):
            names = sorted(dirnames + filenames)
    return count, size, newest, names


def fingerprint(src: Path, excludes: tuple[str, ...] = DEFAULT_EXCLUDES + INTERNAL_EXCLUDES) -> str:
    """Cheap change detector for *src*: file count, total size, newest mtime.

    Skips the excluded dirs (environments, caches) and ``.git/objects`` (git
    writes there on every fetch without changing the work). Not a content
    hash: good enough to skip an automatic snapshot when nothing moved.
    """
    count, size, newest, names = _walk(src, excludes)
    digest = hashlib.sha256("\0".join(names).encode()).hexdigest()[:12]
    return f"{count}:{size}:{newest}:{digest}"


def _members_fingerprint(root: Path, members: list[str]) -> str:
    rows = []
    for m in members:
        path = root / m
        if path.is_dir():
            files, size, newest, _ = parts.tree_stats(path)
        else:
            try:
                st = path.stat()
            except OSError:  # removed since it was listed (a SQLite -wal)
                continue
            files, size, newest = 1, st.st_size, int(st.st_mtime_ns)
        rows.append(f"{m}={files}:{size}:{newest}")
    return ";".join(rows)


def _dsh_members(state: Path | None) -> list[str]:
    if state is None or not state.is_dir():
        return []
    return [m for m in DSH_MEMBERS if (state / m).exists()]


def _chat_archive(rel: str) -> str:
    return f"{parts.CHATS_DIR}/{parts.safe_name(rel)}.tar.zst"


def state_fingerprint(
    src: Path | None = None,
    *,
    scratch: Path | None = None,
    home: Path | None = None,
) -> str:
    """One string that changes when anything a snapshot keeps changes."""
    from canfar_lab.session import workspace

    home = home or Path.home()
    scratch = scratch or scratch_dir()
    src = src or workspace.code_dir(scratch=scratch)
    bits = [fingerprint(src) if src.is_dir() else "-"]
    state = dsh_state_dir(scratch, home)
    members = _dsh_members(state)
    if state is not None and members:
        bits.append(_members_fingerprint(state, members))
    for _agent, rel, path in parts.chat_sources(home):
        files, size, newest, _ = parts.tree_stats(path)
        bits.append(f"{rel}={files}:{size}:{newest}")
    tabs = parts.read_tabs()
    if tabs:
        bits.append(str(tabs.get("updated_at")))
    return hashlib.sha256("|".join(bits).encode()).hexdigest()[:24]


# --------------------------------------------------------------------------
# Listing
# --------------------------------------------------------------------------


def _read_manifest(snap: Path) -> dict[str, Any]:
    try:
        data = json.loads((snap / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise LabError(f"Snapshot {snap.name} has no readable manifest: {exc}") from exc
    if not isinstance(data, dict):
        raise LabError(f"Snapshot {snap.name} manifest is not an object")
    return data


def is_snapshot(path: Path) -> bool:
    """A session snapshot dir (vs. an old lockfile-only save, which has no ``format``)."""
    try:
        return "format" in _read_manifest(path)
    except LabError:
        return False


def _snapshot_path(name: str, root: Path | None) -> Path:
    return (root or snapshot_root()) / _check_name(name)


def _current_user() -> str:
    """$USER, $LOGNAME, the passwd name, else the uid: never empty."""
    from canfar_lab.core.session_common import user_tag

    return user_tag()


def _owned(manifest: dict[str, Any], me: str, folder: Path) -> bool:
    """Saved by *me*? A snapshot folder on /arc/projects is shared with the
    group: a colleague's snapshots must never be resumed by default or pruned.

    A manifest without a real owner (older saves, or ``"unknown"``) belongs to
    whoever owns its folder.
    """
    owner = str(manifest.get("user") or "").strip()
    if owner and owner != "unknown":
        return owner == me
    try:
        return folder.stat().st_uid == os.getuid()
    except OSError:
        return False


def list_snapshots(root: Path | None = None, *, everyone: bool = False) -> list[dict[str, Any]]:
    """This user's snapshots under *root* (all users' with *everyone*), newest
    first. Unreadable entries are skipped.

    ``name`` is the folder's name, which is what :func:`restore` and
    :func:`delete` take (a copied or renamed snapshot keeps its old manifest).
    """
    root = root or snapshot_root()
    if not root.is_dir():
        return []
    me = "" if everyone else _current_user()
    rows: list[dict[str, Any]] = []
    for entry in root.iterdir():
        if entry.name.startswith("."):
            continue
        try:  # Python < 3.13 raises on a colleague's private (0700) folder
            if not (entry / MANIFEST).is_file():
                continue
        except OSError:
            continue
        try:
            manifest = _read_manifest(entry)
        except LabError:
            continue
        if "format" not in manifest or (me and not _owned(manifest, me, entry)):
            continue
        rows.append({**manifest, "name": entry.name, "path": str(entry)})
    rows.sort(key=lambda r: str(r.get("created_at") or ""), reverse=True)
    return rows


def get_snapshot(name: str, root: Path | None = None) -> dict[str, Any]:
    snap = _snapshot_path(name, root)
    if not (snap / MANIFEST).is_file():
        raise LabError(
            f"Snapshot {name!r} not found under {snap.parent}.", hint="canfar lab resume --list"
        )
    return {**_read_manifest(snap), "name": snap.name, "path": str(snap)}


def delete(name: str, root: Path | None = None) -> dict[str, Any]:
    snap = _snapshot_path(name, root)
    if not (snap / MANIFEST).is_file():
        raise LabError(f"Snapshot {name!r} not found under {snap.parent}.")
    shutil.rmtree(snap)
    return {"ok": True, "name": name, "deleted": str(snap)}


def summary(row: dict[str, Any]) -> dict[str, Any]:
    """Counts for one snapshot: what "Resume" brings back."""
    repos = row.get("repos") or []
    chats = row.get("chats") or []
    return {
        "repos": len(repos),
        "branches": [str(r.get("branch") or r.get("head") or "?") for r in repos],
        "projects": len(row.get("projects") or []) or len(repos),
        "envs": len(row.get("envs") or []),
        "chats": sum(int(c.get("conversations") or 0) for c in chats)
        + int((row.get("dsh") or {}).get("conversations") or 0),
        "agents": sorted({str(c.get("agent")) for c in chats}),
        "tabs": int(row.get("tabs") or 0),
        "code": row.get("code_mode") or ("tar" if row.get("src_bytes") else None),
    }


# --------------------------------------------------------------------------
# Save
# --------------------------------------------------------------------------


def _base_snapshot(root: Path, session: str) -> tuple[Path, dict[str, Any]] | None:
    """This session's newest snapshot, whose unchanged parts a new one reuses."""
    for row in list_snapshots(root):
        if str(row.get("session_id") or "") == session:
            return Path(row["path"]), row
    return None


def _fits(root: Path, raw_bytes: int) -> tuple[bool, int | None]:
    """Will a tarball of *raw_bytes* of code fit on *root*? (free bytes, or None)."""
    from canfar_lab.core.disk_usage import disk_usage

    info = disk_usage(root)
    if info is None:
        return True, None
    estimate = int(raw_bytes * 0.6)  # zstd -3 on code + .git packs; conservative
    return info.free_bytes - estimate > _HEADROOM, info.free_bytes


def _put(
    staging: Path,
    archive: str,
    key: str,
    fp: str,
    base: tuple[Path, dict[str, Any]] | None,
    pack: Callable[[Path], None],
) -> bool:
    """Write *archive* into *staging*: a hard link to the base's copy when *fp*
    matches, else freshly packed. Returns True when reused."""
    dest = staging / archive
    dest.parent.mkdir(parents=True, exist_ok=True)
    if base is not None:
        old = base[0] / archive
        if (base[1].get("fingerprints") or {}).get(key) == fp and old.is_file():
            with contextlib.suppress(OSError):
                os.link(old, dest)
                return True
    pack(dest)
    return False


def _publish_new(staging: Path, dest: Path) -> None:
    """Rename *staging* to *dest* unless a snapshot appeared there meanwhile
    (another session saving under the same name): never replace it silently."""
    try:
        staging.rename(dest)
    except OSError as exc:
        if dest.exists():
            raise LabError(
                f"Snapshot {dest.name!r} already exists.", hint="Pick another name or overwrite"
            ) from exc
        raise


def save(
    name: str | None = None,
    *,
    root: Path | None = None,
    scratch: Path | None = None,
    include_dsh: bool = True,
    include_chats: bool = True,
    include_envs: bool = False,
    excludes: tuple[str, ...] = (),
    overwrite: bool = False,
    src: Path | None = None,
    auto: bool = False,
    timeout: float | None = None,
    code: str = "auto",
    home: Path | None = None,
    log: Log = _quiet,
) -> dict[str, Any]:
    """Snapshot this session into ``<root>/<name>``.

    *code*: ``tar`` packs the code folder; ``refs`` records each repo's
    remote, branch and HEAD plus the work a re-clone would not bring back
    (bundle, diff, untracked files); ``auto`` tars code on ``$SCRATCH`` and
    uses refs for code that already lives on ``/arc``, or when the tarball
    would not fit on *root*. *src* defaults to the Settings code folder.
    *auto* marks a scheduled snapshot, which :func:`prune_auto` may later
    delete; manual ones never are. Writes into a staging dir and swaps it
    in, so a failed save never leaves a half-written snapshot under *name*.
    """
    from canfar_lab.core.project import _assert_save_space, _replace_dir
    from canfar_lab.session import workspace

    _need_tools()
    if code not in ("auto", "tar", "refs"):
        raise LabError("code must be auto, tar or refs.")
    home = home or Path.home()
    scratch = scratch or scratch_dir()
    name = _check_name(name or ((AUTO_PREFIX if auto else "") + default_name()))
    root = root or snapshot_root()
    dest = root / name
    if dest.exists() and not overwrite:
        raise LabError(f"Snapshot {name!r} already exists.", hint="Pick another name or overwrite")
    src = src or workspace.code_dir(scratch=scratch)
    state_fp = state_fingerprint(src, scratch=scratch, home=home)
    has_src = src.is_dir() and any(not p.name.startswith(".") for p in src.iterdir())
    state = dsh_state_dir(scratch, home) if include_dsh else None
    dsh_members = _dsh_members(state)
    chats = parts.chat_sources(home) if include_chats else []
    tabs = parts.read_tabs()
    if not has_src and not dsh_members and not chats and not (tabs and tabs.get("tabs")):
        raise LabError(f"Nothing to save: no projects in {src}, no chats, no tabs.")

    if not root.exists():
        root.mkdir(parents=True, exist_ok=True)
        # Snapshots hold unpushed code and chats: a new root is owner-only,
        # also when it is on a shared /arc project.
        with contextlib.suppress(OSError):
            os.chmod(root, 0o700)
    _assert_save_space(root)
    patterns = (() if include_envs else DEFAULT_EXCLUDES) + INTERNAL_EXCLUDES + tuple(excludes)
    mode = code
    if mode == "auto":
        mode = "tar" if workspace.is_ephemeral(src, scratch) else "refs"
    warnings: list[str] = []
    src_fp = None
    if has_src:
        objects: list[Path] = []
        count, size, newest, names = _walk(src, patterns, objects)
        digest = hashlib.sha256("\0".join(names).encode()).hexdigest()[:12]
        src_fp = f"{count}:{size}:{newest}:{digest}"
        if mode == "tar":
            # The fingerprint skips .git/objects; the tarball does not.
            size += sum(parts.tree_stats(o)[1] for o in objects)
            fits, free = _fits(root, size)
            if not fits:
                mode = "refs"
                warnings.append(
                    f"Code is {size >> 20} MB and {root} has {(free or 0) >> 20} MB free: "
                    "saved branches and unpushed work only, not a full copy. "
                    "Free space, or pick a snapshot folder on /arc/projects in Settings."
                )
    for w in warnings:
        log(f"Warning: {w}")

    session = session_id()
    base = _base_snapshot(root, session)
    _sweep_staging(root)
    # Unique per save: pids repeat across pods sharing /arc (and across
    # threads of one process), and a shared path lets one save wipe another's.
    staging = Path(tempfile.mkdtemp(prefix=f".{name}.staging-", dir=root))
    fps: dict[str, str] = {}
    reused: list[str] = []
    try:
        src_bytes = 0
        repos: list[dict[str, Any]] = []
        envs: list[dict[str, Any]] = []
        projects: list[str] = []
        if has_src:
            assert src_fp is not None
            if mode == "tar":
                key = "src:" + hashlib.sha256("\0".join(patterns).encode()).hexdigest()[:8]
                fps[key] = src_fp
                log("Packing code …")
                if _put(
                    staging,
                    SRC_ARCHIVE,
                    key,
                    src_fp,
                    base,
                    lambda d: _pack(src, d, patterns, timeout),
                ):
                    reused.append("code")
                src_bytes = (staging / SRC_ARCHIVE).stat().st_size
            repos = repo_summary(src)
            for rel, path in parts.project_dirs(src):
                if rel != ".":
                    projects.append(rel)
                info = parts.env_info(path)
                if info is None:
                    continue
                envs.append({"path": rel, **info})
                if mode == "refs":
                    parts.copy_env_files(
                        path, staging / parts.ENV_DIR / parts.safe_name(rel), info["files"]
                    )
            if mode == "refs":
                log("Saving branches and unpushed work …")
                for repo in repos:
                    path = src if repo["path"] == "." else src / repo["path"]
                    repo.update(parts.save_repo_work(path, repo["path"], staging / parts.REPOS_DIR))

        dsh: dict[str, Any] = {}
        if state is not None and dsh_members:
            # Packing the code can take minutes: list again, just before use.
            dsh_members = _dsh_members(state) or dsh_members
            fp = _members_fingerprint(state, dsh_members)
            fps["dsh"] = fp
            if _put(
                staging,
                DSH_ARCHIVE,
                "dsh",
                fp,
                base,
                lambda d: _pack(state, d, (), timeout, tuple(dsh_members), optional=True),
            ):
                reused.append("Chat history")
            sessions = state / "sessions"
            convs = parts.tree_stats(sessions)[3] if sessions.is_dir() else 0
            dsh = {"path": str(state), "conversations": convs}

        chat_rows: list[dict[str, Any]] = []
        budget = parts.chats_cap()
        for agent, rel, path in chats:
            files, size, newest, convs = parts.tree_stats(path)
            if size > budget:
                chat_rows.append(
                    {
                        "agent": agent,
                        "rel": rel,
                        "skipped": f"{size >> 20} MB is over the chat limit "
                        "(CANFAR_LAB_SNAPSHOT_CHATS_MB)",
                    }
                )
                continue
            budget -= size
            fp = f"{files}:{size}:{newest}"
            archive = _chat_archive(rel)
            fps[f"chat:{rel}"] = fp
            if _put(
                staging,
                archive,
                f"chat:{rel}",
                fp,
                base,
                lambda d, p=path: _pack(p, d, (), timeout),
            ):
                reused.append(rel)
            chat_rows.append(
                {
                    "agent": agent,
                    "rel": rel,
                    "archive": archive,
                    "bytes": size,
                    "conversations": convs,
                }
            )

        tab_count = 0
        if tabs and tabs.get("tabs"):
            (staging / parts.TABS_FILE).write_text(json.dumps(tabs, indent=2) + "\n", "utf-8")
            tab_count = len(tabs["tabs"])

        manifest = {
            "format": FORMAT_VERSION,
            "name": name,
            "created_at": datetime.now(UTC).isoformat(timespec="microseconds"),
            "user": _current_user(),
            "session_id": session,
            "src": str(src) if has_src else None,
            "code_mode": mode if has_src else None,
            "src_bytes": src_bytes,
            "dsh_state": dsh.get("path"),
            "dsh_bytes": (staging / DSH_ARCHIVE).stat().st_size if dsh else 0,
            "dsh": dsh,
            "excludes": list(patterns),
            "projects": projects,
            "repos": repos,
            "envs": envs,
            "chats": chat_rows,
            "tabs": tab_count,
            "auto": auto,
            "warnings": warnings,
            # Code-only fingerprint (older Settings builds compare it).
            "fingerprint": src_fp,
            "state_fingerprint": state_fp,
            "fingerprints": fps,
            "reused": reused,
        }
        (staging / MANIFEST).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if overwrite:
            _replace_dir(staging, dest)
        else:
            _publish_new(staging, dest)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"ok": True, "path": str(dest), **manifest}


# --------------------------------------------------------------------------
# Restore ("resume")
# --------------------------------------------------------------------------


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _restore_tar(
    snap: Path, target: Path, *, overwrite: bool
) -> tuple[list[str], list[str], list[str], Path | None]:
    restored: list[str] = []
    skipped: list[str] = []
    replaced: list[str] = []
    aside: Path | None = None
    # Stage inside the target so every rename stays on one filesystem.
    staging = Path(tempfile.mkdtemp(prefix=".snapshot-restore-", dir=target))
    try:
        _unpack(snap / SRC_ARCHIVE, staging / "src")
        for entry in sorted((staging / "src").iterdir()):
            dest = target / entry.name
            if dest.exists() or dest.is_symlink():
                if not overwrite:
                    skipped.append(entry.name)
                    continue
                if aside is None:  # unique even for two restores in one second
                    aside = Path(
                        tempfile.mkdtemp(prefix=f".snapshot-replaced-{_stamp()}-", dir=target)
                    )
                dest.rename(aside / entry.name)
                replaced.append(entry.name)
            entry.rename(dest)
            restored.append(entry.name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return restored, skipped, replaced, aside


def _restore_dsh(snap: Path, state: Path, *, replace: bool) -> dict[str, Any]:
    """Merge saved Chat history into *state* (never overwriting a file), or,
    with *replace*, swap the whole dir (the old one kept beside it)."""
    out: dict[str, Any] = {
        "restored": False,
        "restart_required": False,
        "note": "",
        "path": str(state),
    }
    archive = snap / DSH_ARCHIVE
    live = state.is_dir() and any(state.iterdir())
    if replace and live:
        state.parent.mkdir(parents=True, exist_ok=True)
        fresh = Path(tempfile.mkdtemp(prefix=f".{state.name}.restore-", dir=state.parent))
        try:
            _unpack(archive, fresh)
            kept = state.with_name(f"{state.name}.pre-restore-{_stamp()}-{os.getpid()}")
            state.rename(kept)
            fresh.rename(state)
            out["previous"] = str(kept)
        finally:
            shutil.rmtree(fresh, ignore_errors=True)
        out.update(restored=True, restart_required=True)
        return out
    had = set(state.iterdir()) if state.is_dir() else set()
    # The SQLite index travels whole or not at all: a saved -wal/-shm next to
    # this session's own sessions.sqlite would be replayed into it (corrupt).
    keep_db = any(p.name.startswith("sessions.sqlite") for p in had)
    excludes = ("sessions.sqlite", "sessions.sqlite-*") if keep_db else ()
    parts.untar(archive, state, keep_existing=True, excludes=excludes)
    out["restored"] = True
    # A running Chat lists sessions it already knew; new ones show after a restart.
    out["restart_required"] = any(p.name in DSH_MEMBERS for p in had)
    if out["restart_required"]:
        out["note"] = "Older chats show in Chat after its next restart."
    return out


def _restore_chats(snap: Path, rows: list[dict[str, Any]], home: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows:
        if not row.get("archive"):
            continue
        rel = row.get("rel")
        if not parts.chat_rel(rel) or row["archive"] != _chat_archive(str(rel)):
            out.append(
                {
                    "agent": row.get("agent"),
                    "rel": rel,
                    "ok": False,
                    "error": "not a known chat folder; skipped",
                }
            )
            continue
        dest = parts.chat_dest(home, str(rel))
        try:
            parts.untar(snap / row["archive"], dest, keep_existing=True)
            out.append({"agent": row["agent"], "rel": row["rel"], "ok": True})
        except (LabError, OSError) as exc:
            out.append({"agent": row["agent"], "rel": row["rel"], "ok": False, "error": str(exc)})
    return out


def restore(
    name: str,
    *,
    root: Path | None = None,
    scratch: Path | None = None,
    include_dsh: bool = True,
    include_chats: bool = True,
    include_tabs: bool = True,
    overwrite: bool = False,
    replace_dsh: bool = False,
    install_envs: bool = False,
    target: Path | None = None,
    home: Path | None = None,
    log: Log = _quiet,
) -> dict[str, Any]:
    """Resume snapshot *name* into this session.

    1. **Code** into *target* (default: the Settings code folder). From a
       tarball, each top-level entry on its own: one that exists is skipped
       unless *overwrite*, which moves the live copy to
       ``<code dir>/.snapshot-replaced-<time>/`` (never deleted). From refs,
       each repo is cloned from its remote (or the saved bundle) at the saved
       branch, then the unpushed commits, uncommitted diff and untracked
       files go back on top; a folder that exists is kept as is.
    2. **Environments**: saved lockfiles fill in what a clone lacks; with
       *install_envs*, ``pixi install`` / ``uv sync`` run for projects that
       have no environment yet, else the commands are returned.
    3. **Chats**: Chat (dsh) history and the Terminal agents' conversation
       stores are merged into this session's locations; nothing is
       overwritten (*replace_dsh* swaps dsh's dir instead).
    4. **Tabs**: become this session's ``GET /api/session/tabs``.
    """
    from canfar_lab.session import workspace

    _need_tools()
    home = home or Path.home()
    scratch = scratch or scratch_dir()
    snap = _snapshot_path(name, root)
    manifest = get_snapshot(name, root)
    target = target or workspace.code_dir(scratch=scratch)
    target.mkdir(parents=True, exist_ok=True)

    restored: list[str] = []
    skipped: list[str] = []
    replaced: list[str] = []
    aside: Path | None = None
    repos_out: list[dict[str, Any]] = []
    if (snap / SRC_ARCHIVE).is_file():
        log("Restoring code …")
        restored, skipped, replaced, aside = _restore_tar(snap, target, overwrite=overwrite)
        if replaced and aside is not None:
            log(
                f"Moved your previous {', '.join(replaced)} to {aside}. "
                "Saves leave that folder out: move anything you want to keep."
            )
    elif manifest.get("code_mode") == "refs":
        for repo in manifest.get("repos") or []:
            rel = str(repo.get("path") or ".")
            log(f"Restoring {rel} at {repo.get('branch') or repo.get('head') or 'HEAD'} …")
            row = parts.restore_repo(snap, repo, target if rel == "." else target / rel)
            repos_out.append(row)
            if row["status"] == "cloned":
                restored.append(rel)
            elif row["status"] == "kept":
                skipped.append(rel)

    envs_out: list[dict[str, Any]] = []
    for env in manifest.get("envs") or []:
        rel = str(env.get("path") or ".")
        if not parts.project_rel(rel):
            continue
        project = target if rel == "." else target / rel
        if not project.is_dir():
            continue
        filled = parts.restore_env_files(snap / parts.ENV_DIR / parts.safe_name(rel), project)
        ready = (project / ".pixi").is_dir() or (project / ".venv").is_dir()
        # Kind and command come from the restored files, never the manifest's text.
        local = parts.env_info(project) or {"kind": env.get("kind"), "command": "", "auto": False}
        row = {"path": rel, "kind": local["kind"], "command": local["command"], "ready": ready}
        if filled:
            row["filled"] = filled
        if install_envs and not ready and local.get("auto"):
            log(f"Installing the {local['kind']} environment of {rel} …")
            row["install"] = parts.install_env(project, local)
            row["ready"] = bool(row["install"].get("ok"))
        envs_out.append(row)

    dsh: dict[str, Any] = {"restored": False, "restart_required": False, "note": ""}
    if include_dsh and (snap / DSH_ARCHIVE).is_file():
        state = dsh_state_dir(scratch, home)
        if state is None:
            dsh["note"] = "No place for Chat history in this session (no $SCRATCH)."
        else:
            log("Restoring Chat history …")
            dsh = _restore_dsh(snap, state, replace=replace_dsh)

    chats: list[dict[str, Any]] = []
    if include_chats and manifest.get("chats"):
        log("Restoring agent chats …")
        chats = _restore_chats(snap, manifest["chats"], home)

    tabs = None
    if include_tabs and (snap / parts.TABS_FILE).is_file():
        try:
            saved = json.loads((snap / parts.TABS_FILE).read_text(encoding="utf-8"))
            tabs = parts.write_tabs(parts.validate_tabs(saved), source=f"snapshot:{name}")
        except (OSError, ValueError, LabError) as exc:
            log(f"Could not read the saved tabs: {exc}")

    parts.mark_resume("resumed", name)
    return {
        "ok": True,
        "name": name,
        "src": str(target),
        "restored": restored,
        "skipped": skipped,
        "replaced": replaced,
        "replaced_dir": str(aside) if replaced and aside is not None else None,
        "repos": manifest.get("repos") or [],
        "repo_results": repos_out,
        "envs": envs_out,
        "dsh": dsh,
        "chats": chats,
        "tabs": tabs,
    }


# --------------------------------------------------------------------------
# Automatic snapshots
# --------------------------------------------------------------------------


def _mine(row: dict[str, Any], session: str) -> bool:
    return bool(session) and str(row.get("session_id") or "") == session


def latest_fingerprint(root: Path | None = None, session: str | None = None) -> str | None:
    """State fingerprint of this session's newest automatic save.

    Another session sharing ``/arc`` saves different work; its snapshots must
    not make this session skip (or force) a save.
    """
    session = session_id() if session is None else session
    for row in list_snapshots(root):
        if row.get("auto") and _mine(row, session):
            value = row.get("state_fingerprint")
            return str(value) if value else None
    return None


def latest_time(root: Path | None = None, session: str | None = None) -> float:
    """When this session last saved (manual or automatic), as epoch seconds; 0 if never."""
    session = session_id() if session is None else session
    for row in list_snapshots(root):
        if _mine(row, session):
            try:
                return datetime.fromisoformat(str(row.get("created_at"))).timestamp()
            except ValueError:
                return 0.0
    return 0.0


#: Other sessions whose newest automatic save is kept (older sessions' go).
KEEP_OTHER_SESSIONS = 10


def prune_auto(keep: int, root: Path | None = None, session: str | None = None) -> list[str]:
    """Delete automatic snapshots nobody needs. Manual ones are never touched.

    * this session: all but its newest *keep*;
    * every other session (which may still be running, or has ended and left
      its final save): only its newest is kept, for the
      ``KEEP_OTHER_SESSIONS`` most recent sessions.
    """
    session = session_id() if session is None else session
    autos = [r for r in list_snapshots(root) if r.get("auto")]  # newest first
    doomed: list[str] = []
    mine = [r for r in autos if _mine(r, session)]
    doomed += [str(r["name"]) for r in mine[max(keep, 1) :]]
    seen: list[str] = []
    for row in autos:
        if _mine(row, session):
            continue
        sid = str(row.get("session_id") or row["name"])
        if sid in seen:
            doomed.append(str(row["name"]))
            continue
        seen.append(sid)
        if len(seen) > KEEP_OTHER_SESSIONS:
            doomed.append(str(row["name"]))
    # By folder, not by name: a copied folder ("auto-x copy") is listed but
    # is not a valid name, and a folder another session pruned first is
    # already gone. Neither may stop the rest (or fail the automatic save).
    base = root or snapshot_root()
    for name in doomed:
        snap = base / name
        if snap.parent != base or name in ("", ".", ".."):
            continue
        shutil.rmtree(snap, ignore_errors=True)
    return doomed

"""The pieces of a session snapshot besides the code tarball.

:mod:`canfar_lab.session.snapshots` decides what goes into a snapshot; this
module does the per-piece work:

* **git refs** — for code that is not tarred (it lives on ``/arc`` already,
  or the tarball would not fit): a ``git bundle`` of the commits no remote
  has, a binary ``git diff`` of uncommitted changes, and a tarball of
  untracked files, each bounded in size. Restore re-clones from the remote at
  the saved branch and lays the work back on top.
* **environments** — which projects use pixi / uv / conda / pip, the command
  that rebuilds each, and a copy of their lockfiles.
* **agent chats** — the conversation stores of the Terminal agents
  (:data:`canfar_lab.core.home_layout.AGENT_CHAT_DIRS`), which live on
  ``$SCRATCH`` behind symlinks in ``$HOME``.
* **tabs** — which Studio tabs and files were open, posted by the Studio
  proxy (see docs/studio.md, "Session tabs").
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import shutil
import signal
import subprocess
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from canfar_lab.errors import LabError
from canfar_lab.utils.env import env_int

REPOS_DIR = "repos"
ENV_DIR = "env"
CHATS_DIR = "chats"
TABS_FILE = "tabs.json"

#: Files that describe how to rebuild a project's environment.
ENV_FILES = (
    "pixi.toml",
    "pixi.lock",
    "pyproject.toml",
    "uv.lock",
    "environment.yml",
    "environment.yaml",
    "requirements*.txt",
    ".python-version",
)
#: One env file larger than this is not copied (a lockfile is far smaller).
ENV_FILE_CAP = 20 * 1024 * 1024
#: Seconds one environment install may take when restore runs it.
INSTALL_TIMEOUT_SEC = env_int("CANFAR_LAB_RESUME_INSTALL_TIMEOUT", 1800)
GIT_TIMEOUT_SEC = 600


def _mb_env(key: str, default: int) -> int:
    try:
        return max(0, int(os.environ.get(key, "") or default)) * 1024 * 1024
    except ValueError:
        return default * 1024 * 1024


def diff_cap() -> int:
    """Largest uncommitted diff (and untracked-file tarball input) kept per repo."""
    return _mb_env("CANFAR_LAB_SNAPSHOT_DIFF_MB", 50)


def chats_cap() -> int:
    """Total size of agent chat stores a snapshot keeps (uncompressed)."""
    return _mb_env("CANFAR_LAB_SNAPSHOT_CHATS_MB", 200)


def plain_name(value: object) -> bool:
    """One path component (no ``/``, not ``.`` or ``..``): a manifest field
    that names a file in the snapshot or a folder in the code dir.

    Manifests are data on ``/arc`` (possibly a group's shared folder), so
    restore checks every name before it joins one to a path.
    """
    return isinstance(value, str) and value not in ("", ".", "..") and "/" not in value


def project_rel(value: object) -> bool:
    """A repo or project path as :func:`repo_summary` writes it: ``.`` or one folder."""
    return value == "." or plain_name(value)


def chat_rel(value: object) -> bool:
    """One of the known agent chat stores (relative to ``$HOME``)."""
    from canfar_lab.core.home_layout import AGENT_CHAT_DIRS

    return any(value in rels for rels in AGENT_CHAT_DIRS.values())


def safe_name(rel: str) -> str:
    """A repo or chat path as one file name: ``.`` -> ``_root``, ``/`` -> ``__``."""
    return "_root" if rel in (".", "") else rel.strip("/").replace("/", "__")


# --------------------------------------------------------------------------
# git
# --------------------------------------------------------------------------


def _git_env() -> dict[str, str]:
    # Never wait on a credential prompt nobody can answer.
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "true"}


def run_bounded(
    cmd: list[str], *, timeout: float, stdout: Any = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run *cmd* in its own process group; on timeout kill the whole group.

    ``subprocess.run(capture_output=True, timeout=...)`` kills only the direct
    child, then waits forever on a pipe its own children (zstd under tar, ssh
    under git) still hold. Output goes to temporary files instead of pipes, and
    a timeout raises :class:`subprocess.TimeoutExpired` (and Ctrl-C re-raises) after
    the group is gone.
    """
    # File names in git/tar output are raw bytes: stdout keeps them
    # (surrogateescape round-trips to the same path); stderr is for people.
    with (
        tempfile.TemporaryFile("w+", errors="surrogateescape") as out,
        tempfile.TemporaryFile("w+", errors="replace") as err,
    ):
        proc = subprocess.Popen(
            cmd,
            stdout=stdout if stdout is not None else out,
            stderr=err,
            text=True,
            env=env,
            start_new_session=True,
        )
        try:
            code = proc.wait(timeout=timeout)
        except BaseException:
            # Timeout, or Ctrl-C: the group is in its own session, so the
            # terminal's SIGINT never reached it. Leave no tar/git behind.
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            raise
        out.seek(0)
        err.seek(0)
        return subprocess.CompletedProcess(cmd, code, out.read(), err.read())


def git(
    repo: Path, *args: str, timeout: float = 60, stdout: Any = None
) -> subprocess.CompletedProcess[str]:
    try:
        return run_bounded(
            ["git", "-C", str(repo), *args], timeout=timeout, stdout=stdout, env=_git_env()
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(args, 1, "", str(exc))


def _out(repo: Path, *args: str) -> str:
    proc = git(repo, *args)
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def save_repo_work(repo: Path, rel: str, dest: Path, *, cap: int | None = None) -> dict[str, Any]:
    """Write what a re-clone would not bring back into *dest* (``repos/``).

    * ``<name>.bundle`` — commits reachable from HEAD that no remote has;
    * ``<name>.diff`` — uncommitted changes to tracked files (binary-safe);
    * ``<name>.untracked.tar.zst`` — untracked, not ignored files.

    The diff and the untracked files are each skipped (and said so) above
    *cap* bytes. Returns the manifest fields for this repo.
    """
    cap = diff_cap() if cap is None else cap
    dest.mkdir(parents=True, exist_ok=True)
    name = safe_name(rel)
    out: dict[str, Any] = {"head_full": _out(repo, "rev-parse", "HEAD")}
    notes: list[str] = []
    if not out["head_full"]:
        out["note"] = "no commits yet"
        return out
    count = _out(repo, "rev-list", "--count", "HEAD", "--not", "--remotes")
    out["unpushed"] = int(count) if count.isdigit() else 0
    if out["unpushed"]:
        bundle = dest / f"{name}.bundle"
        proc = git(repo, "bundle", "create", str(bundle), "HEAD", "--not", "--remotes")
        if proc.returncode == 0 and bundle.is_file():
            out["bundle"] = bundle.name
        else:
            notes.append(f"bundle failed: {(proc.stderr or '').strip()[:200]}")
    diff = dest / f"{name}.diff"
    with diff.open("w", encoding="utf-8") as fh:
        proc = git(repo, "diff", "--binary", "HEAD", stdout=fh, timeout=GIT_TIMEOUT_SEC)
    size = diff.stat().st_size
    if proc.returncode != 0 or size == 0 or size > cap:
        diff.unlink(missing_ok=True)
        if size > cap:
            notes.append(f"uncommitted changes ({size >> 20} MB) over the {cap >> 20} MB limit")
    else:
        out["diff"] = diff.name
    listing = _out(repo, "ls-files", "--others", "--exclude-standard", "-z")
    files = [f for f in listing.split("\0") if f] if listing else []
    if files:
        total = 0
        for f in files:
            try:
                total += (repo / f).lstat().st_size
            except OSError:
                continue
        if total > cap:
            notes.append(f"untracked files ({total >> 20} MB) over the {cap >> 20} MB limit")
        else:
            out["untracked"] = _tar_files(repo, files, dest / f"{name}.untracked.tar.zst")
            out["untracked_files"] = len(files)
    if notes:
        out["note"] = "; ".join(notes)
    return out


def _tar_files(root: Path, files: list[str], archive: Path) -> str:
    with tempfile.NamedTemporaryFile(
        "w", delete=False, suffix=".lst", errors="surrogateescape"
    ) as lst:
        lst.write("\0".join(files))
    try:
        proc = subprocess.run(
            [
                "tar",
                "--use-compress-program=zstd -T0 -3",
                "-C",
                str(root),
                "--null",
                "-T",
                lst.name,
                "-cf",
                str(archive),
            ],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=GIT_TIMEOUT_SEC,
            check=False,
        )
    finally:
        os.unlink(lst.name)
    if proc.returncode not in (0, 1):
        raise LabError(f"Packing untracked files of {root.name} failed: {proc.stderr[:300]}")
    return archive.name


def untar(
    archive: Path, dest: Path, *, keep_existing: bool = True, excludes: tuple[str, ...] = ()
) -> None:
    """Unpack *archive* (tar + zstd) into *dest*; never overwrite by default."""
    dest.mkdir(parents=True, exist_ok=True)
    cmd = ["tar", "--use-compress-program=zstd -d", "-C", str(dest)]
    if keep_existing:
        cmd.append("--skip-old-files")
    cmd += [f"--exclude={pattern}" for pattern in excludes]
    cmd += ["-xf", str(archive)]
    try:
        proc = run_bounded(cmd, timeout=3600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LabError(f"Unpacking {archive.name} failed: {exc}") from exc
    if proc.returncode != 0:
        raise LabError(f"Unpacking {archive.name} failed: {proc.stderr.strip()[:400]}")


def restore_repo(snap: Path, repo: dict[str, Any], dest: Path) -> dict[str, Any]:
    """Bring one repo back: clone, check out the saved branch, re-apply the work.

    A folder that already exists is never touched (``kept``).
    """
    rel = str(repo.get("path") or ".")
    out: dict[str, Any] = {"path": rel, "branch": repo.get("branch") or None}
    bad = [k for k in ("bundle", "diff", "untracked") if repo.get(k) and not plain_name(repo[k])]
    if not project_rel(rel) or bad:
        out["status"] = "failed"
        out["error"] = "the snapshot's manifest names a path outside it; skipped"
        return out
    if dest.is_symlink() or (dest.exists() and (not dest.is_dir() or any(dest.iterdir()))):
        out["status"] = "kept"
        return out
    work = snap / REPOS_DIR
    bundle = work / repo["bundle"] if repo.get("bundle") else None
    remote = str(repo.get("remote") or "")
    dest.parent.mkdir(parents=True, exist_ok=True)
    cloned = ""
    errors: list[str] = []
    for source in (remote, str(bundle) if bundle else ""):
        if not source:
            continue
        # "--": the manifest's remote is data, never an option.
        proc = git(
            dest.parent, "clone", "--quiet", "--", source, str(dest), timeout=GIT_TIMEOUT_SEC
        )
        if proc.returncode == 0:
            cloned = source
            break
        lines = (proc.stderr or "").strip().splitlines()
        errors.append(lines[-1] if lines else f"git clone {source} failed")
        shutil.rmtree(dest, ignore_errors=True)
    if not cloned:
        out["status"] = "failed"
        out["error"] = "; ".join(errors) or "no remote and no unpushed commits saved"
        return out
    if remote and cloned != remote:
        git(dest, "remote", "set-url", "origin", remote)
    target = str(repo.get("head_full") or "")
    if bundle is not None and cloned == remote:
        if git(dest, "fetch", "--quiet", str(bundle), "HEAD").returncode == 0:
            target = "FETCH_HEAD"
        else:
            errors.append("could not read the saved commits")
    elif cloned != remote:
        target = "HEAD"
    branch = str(repo.get("branch") or "")
    if target:
        args = (
            ["checkout", "--quiet", "-B", branch, target] if branch else ["checkout", "-q", target]
        )
        proc = git(dest, *args)
        if proc.returncode != 0:
            errors.append(f"could not check out {branch or target[:12]}")
        elif branch and remote and _out(dest, "rev-parse", "--verify", f"origin/{branch}"):
            git(dest, "branch", "--quiet", f"--set-upstream-to=origin/{branch}", branch)
    if repo.get("diff"):
        diff = work / repo["diff"]
        proc = git(dest, "apply", "--binary", "--whitespace=nowarn", str(diff))
        if proc.returncode != 0:
            kept = dest / ".snapshot-uncommitted.diff"
            shutil.copy2(diff, kept)
            errors.append(f"uncommitted changes did not apply; saved as {kept.name}")
        else:
            out["diff_applied"] = True
    if repo.get("untracked"):
        try:
            untar(work / repo["untracked"], dest)
            out["untracked"] = repo.get("untracked_files")
        except LabError as exc:
            errors.append(exc.message)
    out["status"] = "cloned"
    out["from"] = "remote" if cloned == remote else "snapshot"
    if errors:
        out["note"] = "; ".join(errors)
    return out


# --------------------------------------------------------------------------
# Environments
# --------------------------------------------------------------------------


def project_dirs(src: Path) -> list[tuple[str, Path]]:
    """``(rel, path)`` for *src* itself when it is a project, then each subfolder."""
    if not src.is_dir():
        return []
    rows: list[tuple[str, Path]] = []
    if (src / ".git").exists() or env_files(src):
        rows.append((".", src))
    for p in sorted(src.iterdir()):
        if p.is_dir() and not p.name.startswith("."):
            rows.append((p.name, p))
    return rows


def env_files(project: Path) -> list[str]:
    try:
        names = sorted(p.name for p in project.iterdir() if p.is_file())
    except OSError:
        return []
    return [n for n in names if any(fnmatch.fnmatch(n, pat) for pat in ENV_FILES)]


def env_info(project: Path) -> dict[str, Any] | None:
    """How to rebuild *project*'s environment, or ``None`` when it has none."""
    files = env_files(project)
    if not files:
        return None
    pyproject = ""
    if "pyproject.toml" in files:
        try:
            pyproject = (project / "pyproject.toml").read_text(encoding="utf-8", errors="replace")
        except OSError:
            pyproject = ""
    if "pixi.toml" in files or "pixi.lock" in files or "[tool.pixi" in pyproject:
        kind, command = "pixi", "pixi install"
    elif "uv.lock" in files or "pyproject.toml" in files:
        kind, command = "uv", "uv sync"
    elif any(f.startswith("environment.") for f in files):
        name = next(f for f in files if f.startswith("environment."))
        kind, command = "conda", f"conda env update -f {name}"
    elif any(f.startswith("requirements") for f in files):
        name = "requirements.txt" if "requirements.txt" in files else files[0]
        kind, command = "pip", f"pip install -r {name}"
    else:
        return None
    return {"kind": kind, "command": command, "files": files, "auto": kind in ("pixi", "uv")}


def copy_env_files(project: Path, dest: Path, files: list[str]) -> list[str]:
    copied: list[str] = []
    for name in files:
        src = project / name
        try:
            if src.stat().st_size > ENV_FILE_CAP:
                continue
        except OSError:
            continue
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest / name)
        copied.append(name)
    return copied


def restore_env_files(saved: Path, project: Path) -> list[str]:
    """Copy saved env files into *project* where it has none of that name."""
    if not saved.is_dir() or not project.is_dir():
        return []
    put: list[str] = []
    for f in sorted(saved.iterdir()):
        if not (project / f.name).exists():
            shutil.copy2(f, project / f.name)
            put.append(f.name)
    return put


#: The only commands a restore runs, by environment kind. A manifest's own
#: ``command`` text is never executed: a snapshot may come from a shared folder.
AUTO_ENV_COMMANDS: dict[str, tuple[str, ...]] = {
    "pixi": ("pixi", "install"),
    "uv": ("uv", "sync"),
}


def install_env(project: Path, info: dict[str, Any]) -> dict[str, Any]:
    """Run the rebuild command for a pixi / uv project. Never raises."""
    argv = list(AUTO_ENV_COMMANDS.get(str(info.get("kind") or ""), ()))
    out: dict[str, Any] = {"command": " ".join(argv), "ok": False}
    if not argv:
        out["command"] = str(info.get("command") or "")
        out["error"] = "run it by hand"
        return out
    if shutil.which(argv[0]) is None:
        out["error"] = f"{argv[0]} not found"
        return out
    try:
        proc = subprocess.run(
            argv,
            cwd=project,
            capture_output=True,
            text=True,
            timeout=INSTALL_TIMEOUT_SEC,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        out["error"] = str(exc)
        return out
    out["ok"] = proc.returncode == 0
    if not out["ok"]:
        out["error"] = (proc.stderr or proc.stdout or "").strip()[-300:]
    return out


# --------------------------------------------------------------------------
# Agent chats
# --------------------------------------------------------------------------


def chat_sources(home: Path) -> list[tuple[str, str, Path]]:
    """``(agent, rel, dir)`` for each agent conversation store that has content."""
    from canfar_lab.core.home_layout import AGENT_CHAT_DIRS

    rows: list[tuple[str, str, Path]] = []
    for agent, rels in AGENT_CHAT_DIRS.items():
        for rel in rels:
            path = home / rel
            try:
                if path.is_dir() and any(path.iterdir()):
                    rows.append((agent, rel, path))
            except OSError:
                continue
    return rows


def tree_stats(path: Path) -> tuple[int, int, int, int]:
    """``(files, bytes, newest mtime ns, conversations)`` under *path*.

    A conversation is a ``*.jsonl`` transcript or a ``store.db`` (Cursor).
    """
    files = size = newest = convs = 0
    for dirpath, _dirs, names in os.walk(path):
        for fname in names:
            try:
                st = os.lstat(os.path.join(dirpath, fname))
            except OSError:
                continue
            files += 1
            size += st.st_size
            newest = max(newest, int(st.st_mtime_ns))
            if fname.endswith(".jsonl") or fname == "store.db":
                convs += 1
    return files, size, newest, convs


def chat_dest(home: Path, rel: str) -> Path:
    """Where *rel* lives this session: the scratch dir its home symlink names."""
    path = home / rel
    return path.resolve() if path.is_symlink() else path


# --------------------------------------------------------------------------
# Live session state: open tabs, and whether this session resumed
# --------------------------------------------------------------------------

TAB_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_.")
MAX_TABS = 32
MAX_FILES = 200


def session_dir() -> Path:
    """Per-session state (dies with the session): ``$SCRATCH/.canfar-lab-session-$USER``."""
    override = os.environ.get("CANFAR_LAB_SESSION_DIR", "").strip()
    if override:
        return Path(override)
    from canfar_lab.core.session_common import user_tag
    from canfar_lab.studio_paths import _scratch_dir

    root = _scratch_dir(dict(os.environ)) or Path(tempfile.gettempdir())
    return root / f".canfar-lab-session-{user_tag()}"


def _write_json(path: Path, data: dict[str, Any]) -> None:
    from canfar_lab.utils.json_utils import atomic_write_text

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(data, indent=2) + "\n")


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def validate_tabs(body: dict[str, Any]) -> dict[str, Any]:
    """Check a ``POST /api/session/tabs`` body; return the normalised record."""
    if not isinstance(body, dict):
        raise LabError("Tabs must be a JSON object with a 'tabs' list.")
    tabs = body.get("tabs")
    if not isinstance(tabs, list) or len(tabs) > MAX_TABS:
        raise LabError(f"'tabs' must be a list of at most {MAX_TABS} tabs.")
    clean: list[dict[str, Any]] = []
    for tab in tabs:
        if not isinstance(tab, dict):
            raise LabError("Each tab must be an object with an 'id'.")
        tab_id = tab.get("id")
        if (
            not isinstance(tab_id, str)
            or not 0 < len(tab_id) <= 32
            or not set(tab_id) <= TAB_ID_CHARS
        ):
            raise LabError("A tab 'id' is 1-32 of a-z, 0-9, '-', '_' or '.'.")
        files = tab.get("files") or []
        if (
            not isinstance(files, list)
            or len(files) > MAX_FILES
            or not all(isinstance(f, str) and 0 < len(f) <= 4096 for f in files)
        ):
            raise LabError(f"Tab {tab_id!r}: 'files' must be at most {MAX_FILES} paths.")
        clean.append({"id": tab_id, "files": list(files)})
    active = body.get("active")
    if active is not None and (
        not isinstance(active, str) or active not in {t["id"] for t in clean}
    ):
        raise LabError("'active' must be the id of one of the tabs.")
    workspace = body.get("jupyter_workspace")
    if workspace is not None and (not isinstance(workspace, str) or len(workspace) > 256):
        raise LabError("'jupyter_workspace' must be a short string.")
    return {"tabs": clean, "active": active, "jupyter_workspace": workspace}


def write_tabs(record: dict[str, Any], *, source: str = "live") -> dict[str, Any]:
    data = {
        "tabs": record.get("tabs") or [],
        "active": record.get("active"),
        "jupyter_workspace": record.get("jupyter_workspace"),
        "source": source,
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    _write_json(session_dir() / TABS_FILE, data)
    return data


def read_tabs() -> dict[str, Any] | None:
    return _read_json(session_dir() / TABS_FILE)


def mark_resume(choice: str, name: str | None = None) -> dict[str, Any]:
    """Remember this session's answer to "Pick up where you left off"."""
    data = {"choice": choice, "name": name, "at": datetime.now(UTC).isoformat(timespec="seconds")}
    _write_json(session_dir() / "resume.json", data)
    return data


def resume_choice() -> dict[str, Any] | None:
    return _read_json(session_dir() / "resume.json")

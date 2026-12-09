"""Where agent CLIs live: home ($HOME, /arc/home on CANFAR) or this session's scratch.

Config and keys always stay on home. Caches stay on scratch when scratch exists.
The choice is remembered under ``~/.canfar/lab/bin-root.json`` and is only
offered when a scratch disk is mounted. A laptop keeps each agent's own paths.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
from pathlib import Path

from canfar_lab.errors import LabError

ROOT_HOME = "home"
ROOT_SCRATCH = "scratch"
ROOTS = (ROOT_HOME, ROOT_SCRATCH)
ROOT_FILE = "bin-root.json"

#: Directories upstream installers and ``opencode upgrade`` write into.
#: Symlinked onto the scratch bin when the remembered root is scratch, so a
#: later self-upgrade does not drop a second copy on home.
DROP_DIR_RELS: tuple[str, ...] = (
    ".local/bin",
    ".kilo/bin",
    ".opencode/bin",
    ".hermes/bin",
    ".agy/bin",
)

#: Drop directories linked only when their parent is already there. OpenCode
#: reads ``~/.opencode`` as a config folder whenever it exists and installs its
#: plugin package into it (~22 MB of node_modules on the home disk), so the
#: Lab never creates that folder just to hold a link.
DROP_ONLY_IF_PARENT: frozenset[str] = frozenset({".opencode/bin"})

#: What OpenCode and the Lab put in ``~/.opencode`` by themselves. A folder
#: holding nothing else is removed in a scratch-root session (see above).
_OPENCODE_GENERATED: frozenset[str] = frozenset(
    {"bin", "node_modules", "package.json", "bun.lock", "bun.lockb", ".gitignore"}
)

#: Program folders agents (and their self-updaters) fill under ``$HOME``:
#: Claude's versions (~300 MB each), Cursor's versions (~540 MB each), the
#: Grok Build agent host (~700 MB), Copilot's unpacked package, Codex's
#: app-server daemon, Pi's fd/rg, Antigravity's helpers. With the scratch root
#: each is a link to a folder on ``$SCRATCH`` (contents are re-downloaded,
#: never moved over the slow home disk), so whatever writes there later lands
#: on scratch too. The value is the agent whose program it is: the link is made
#: ahead of time when the parent folder exists or that agent was installed.
PROGRAM_DIR_RELS: dict[str, str] = {
    ".local/share/claude": "claude",
    ".local/share/cursor-agent": "cursor",
    ".grok/downloads": "cursor",
    ".grok/runtime": "cursor",
    ".copilot/pkg": "copilot",
    # Codex's app-server daemon downloads its own release (~450 MB) here.
    ".codex/packages": "codex",
    ".gemini/antigravity-cli/bin": "agy",
    ".pi/agent/bin": "pi",
}

#: Self-updaters off in a session: the Lab installs the newest version on
#: $SCRATCH at every session start and on Update, and an updater would write a
#: second copy into $HOME. Names checked against each CLI (2026-12).
AGENT_SESSION_ENV: dict[str, str] = {
    "DISABLE_AUTOUPDATER": "1",  # Claude Code
    "OPENCODE_DISABLE_AUTOUPDATE": "1",
    "AGY_CLI_DISABLE_AUTO_UPDATE": "true",  # "1" is ignored
    "PI_SKIP_VERSION_CHECK": "1",
    "COPILOT_AUTO_UPDATE": "false",
    "GROK_DISABLE_AUTOUPDATER": "1",
    # Oh My Pi's first-run wizard asks for a provider even when a key is set.
    "OMP_SKIP_SETUP": "1",
}

_FAST_IO_BEGIN = "# canfar-lab: fast-io begin"
_FAST_IO_END = "# canfar-lab: fast-io end"
_BASHRC_SOURCE = (
    '[[ -f "${HOME}/.canfar/lab/agent-env.sh" ]] && source "${HOME}/.canfar/lab/agent-env.sh"'
)


def bin_root_path(home: Path) -> Path:
    return home / ".canfar" / "lab" / ROOT_FILE


def read_bin_root(home: Path) -> str | None:
    path = bin_root_path(home)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    root = data.get("root") if isinstance(data, dict) else None
    return root if root in ROOTS else None


def write_bin_root(home: Path, root: str) -> None:
    if root not in ROOTS:
        raise LabError(
            f"Unknown install root {root!r}.",
            hint="canfar lab agent install --root home|scratch",
        )
    path = bin_root_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"root": root}) + "\n", encoding="utf-8")


def effective_root(home: Path, scratch: Path | None) -> str:
    """Remembered choice, or scratch when a session disk exists.

    Without scratch the toggle is not offered. Callers leave laptop install
    paths on the existing runtime directory.
    """
    if scratch is None:
        return ROOT_HOME
    return read_bin_root(home) or ROOT_SCRATCH


def bin_dir_override(home: Path, scratch: Path | None) -> Path | None:
    """A user-chosen ``CANFAR_LAB_BIN_DIR``, or ``None``.

    The session profile and ``agent-env.sh`` export ``CANFAR_LAB_BIN_DIR`` with
    the bin dir of the remembered root. When it still names one of the two
    managed roots (``$SCRATCH/.local/bin`` or ``~/.local/bin``) it is our own
    echo, not an override; honouring it would pin the old root after
    ``agent install --root home|scratch``.
    """
    raw = os.environ.get("CANFAR_LAB_BIN_DIR", "").strip()
    if not raw:
        return None
    path = Path(raw)
    if scratch is not None:
        norm = os.path.normpath(raw)
        managed = (scratch / ".local" / "bin", home / ".local" / "bin")
        if any(norm == os.path.normpath(str(item)) for item in managed):
            return None
    return path


def session_bin_dir(home: Path, scratch: Path) -> Path:
    """Where new CLIs land in a CANFAR session (scratch mounted).

    A user ``CANFAR_LAB_BIN_DIR`` wins, else the remembered root:
    ``$SCRATCH/.local/bin`` (default) or ``~/.local/bin``. The one place this
    choice is made; ``shell.session_env.user_bin_dir`` adds the laptop
    fallbacks and creates the directory.
    """
    override = bin_dir_override(home, scratch)
    if override is not None:
        return override
    if effective_root(home, scratch) == ROOT_HOME:
        return home / ".local" / "bin"
    return scratch / ".local" / "bin"


def _same(path: Path, other: Path) -> bool:
    try:
        return path.resolve() == other.resolve()
    except OSError:
        return False


def _make_real_dir(src: Path, rel: str, *, dry_run: bool) -> list[str]:
    """Home root: drop directories stay real so upgrades write on home."""
    if src.is_symlink():
        try:
            target = src.resolve(strict=False)
        except OSError:
            target = None
        if dry_run:
            return [f"unlink:{rel}"]
        src.unlink()
        src.mkdir(parents=True, exist_ok=True)
        # ~/.local/bin is the PATH directory. Keep the binaries that the
        # scratch symlink was pointing at; other drop dirs just become real.
        copy_bins = (
            rel == ".local/bin"
            and target is not None
            and target.is_dir()
            and not _same(target, src)
        )
        if copy_bins:
            for child in target.iterdir():
                if not (child.is_file() or child.is_symlink()):
                    continue
                dest = src / child.name
                if dest.exists() or dest.is_symlink():
                    continue
                # A dangling link or unreadable file is skipped, not fatal:
                # ~/.local/bin has already been made a real folder.
                with contextlib.suppress(OSError):
                    shutil.copy2(child, dest, follow_symlinks=True)
        return [f"unlink:{rel}"]
    if src.is_dir():
        return []
    if src.exists():
        return [f"kept:{rel}"]
    if dry_run:
        return [f"mkdir:{rel}"]
    src.mkdir(parents=True, exist_ok=True)
    return [f"mkdir:{rel}"]


def _symlink_drop(src: Path, bin_dir: Path, rel: str, *, dry_run: bool) -> list[str]:
    """Point one home drop directory at the scratch bin."""
    if _same(src, bin_dir):
        return []
    if src.is_symlink():
        if _same(src, bin_dir) and bin_dir.is_dir():
            return []
        if dry_run:
            return [f"relink:{rel}"]
        src.unlink()
        bin_dir.mkdir(parents=True, exist_ok=True)
        src.parent.mkdir(parents=True, exist_ok=True)
        src.symlink_to(bin_dir, target_is_directory=True)
        return [f"relink:{rel}"]
    if src.is_dir():
        children = list(src.iterdir())
        if any(child.is_dir() and not child.is_symlink() for child in children):
            return [f"kept:{rel}"]
        if rel == ".local/bin":
            # The user's own PATH directory: anything but agent CLIs (their
            # scripts, pip entry points) would be lost with scratch at the
            # end of the session. Leave such a directory alone.
            agents = _agent_binary_names()
            if any(not child.is_symlink() and child.name not in agents for child in children):
                return [f"kept:{rel}"]
        if dry_run:
            return [f"link:{rel}"]
        bin_dir.mkdir(parents=True, exist_ok=True)
        for child in children:
            dest = bin_dir / child.name
            if dest.exists() or dest.is_symlink():
                child.unlink()
                continue
            shutil.move(str(child), str(dest))
        if any(src.iterdir()):
            return [f"kept:{rel}"]
        src.rmdir()
        src.symlink_to(bin_dir, target_is_directory=True)
        return [f"link:{rel}"]
    if src.exists():
        return [f"kept:{rel}"]
    if dry_run:
        return [f"link:{rel}"]
    bin_dir.mkdir(parents=True, exist_ok=True)
    src.parent.mkdir(parents=True, exist_ok=True)
    src.symlink_to(bin_dir, target_is_directory=True)
    return [f"link:{rel}"]


def _agent_binary_names() -> frozenset[str]:
    """Binary names of the CLIs canfar-lab installs (tools and registry agents)."""
    from canfar_lab.agent.install_bins import TOOLS, tool_binary
    from canfar_lab.agent.registry_store import list_registry_agents

    names = {tool_binary(name) for name in TOOLS}
    for agent in list_registry_agents():
        names.add(str(agent.get("binary") or agent.get("id") or ""))
    names.discard("")
    return frozenset(names)


def _program_store(scratch_bin: Path, rel: str) -> Path:
    return scratch_bin.parent / "share" / "home-programs" / rel.replace("/", "__")


def _wanted_program_link(home: Path, rel: str, agent_id: str, remembered: set[str]) -> bool:
    return (home / rel).parent.is_dir() or agent_id in remembered


def _link_program_dir(
    home: Path, rel: str, store: Path, *, wanted: bool, light: bool, dry_run: bool
) -> list[str]:
    """Point one program folder at its scratch store. Contents are dropped, not moved."""
    src = home / rel
    if src.is_symlink():
        try:
            if src.resolve(strict=True) == store.resolve(strict=True):
                return []
        except OSError:
            pass
        if dry_run:
            return [f"relink:{rel}"]
        src.unlink()
    elif src.is_dir():
        if light:
            return []  # boot: dropping hundreds of MB waits for the full layout
        if dry_run:
            return [f"clear:{rel}"]
        shutil.rmtree(src, ignore_errors=True)
        if src.exists():
            return [f"kept:{rel}"]
    elif src.exists():
        return [f"kept:{rel}"]
    elif not wanted:
        return []
    elif dry_run:
        return [f"link:{rel}"]
    store.mkdir(parents=True, exist_ok=True)
    src.parent.mkdir(parents=True, exist_ok=True)
    src.symlink_to(store, target_is_directory=True)
    return [f"link:{rel}"]


def align_program_dirs(
    home: Path,
    *,
    scratch: Path | None,
    root: str,
    light: bool = False,
    dry_run: bool = False,
) -> list[str]:
    """Keep agents' program folders (and their self-updates) on $SCRATCH.

    Scratch root: each :data:`PROGRAM_DIR_RELS` folder becomes a link into
    ``$SCRATCH/.local/share/home-programs``. A real folder already there holds
    only program versions the Lab reinstalls, so it is deleted (not moved over
    the slow home disk), unless *light* (session boot). Home root: a link left
    by the scratch root is replaced by an empty real folder.
    """
    if scratch is None:
        return []
    from canfar_lab.agent.setup_state import remembered_agents

    try:
        remembered = set(remembered_agents(home))
    except Exception:  # noqa: BLE001 — a broken state file must not stop the layout
        remembered = set()
    bin_dir = session_bin_dir(home, scratch)
    actions: list[str] = []
    for rel, agent_id in PROGRAM_DIR_RELS.items():
        src = home / rel
        if root == ROOT_HOME:
            if src.is_symlink():
                if dry_run:
                    actions.append(f"unlink:{rel}")
                    continue
                src.unlink()
                src.mkdir(parents=True, exist_ok=True)
                actions.append(f"unlink:{rel}")
            continue
        wanted = _wanted_program_link(home, rel, agent_id, remembered)
        actions.extend(
            _link_program_dir(
                home,
                rel,
                _program_store(bin_dir, rel),
                wanted=wanted,
                light=light,
                dry_run=dry_run,
            )
        )
    return actions


def align_home_bin_drops(
    home: Path,
    *,
    scratch: Path | None,
    root: str,
    dry_run: bool = False,
) -> list[str]:
    """Make upgrade drop directories follow the remembered root.

    No-op without scratch (a laptop). Scratch root symlinks the known drop
    directories onto the scratch bin. Home root leaves them as real directories.
    """
    if scratch is None:
        return []
    bin_dir = session_bin_dir(home, scratch)
    actions: list[str] = []
    if root != ROOT_HOME:
        actions.extend(_retire_generated_opencode_dir(home, bin_dir, dry_run=dry_run))
    for rel in DROP_DIR_RELS:
        src = home / rel
        if root == ROOT_HOME:
            actions.extend(_make_real_dir(src, rel, dry_run=dry_run))
        elif rel in DROP_ONLY_IF_PARENT and not src.parent.is_dir():
            continue
        else:
            actions.extend(_symlink_drop(src, bin_dir, rel, dry_run=dry_run))
    return actions


def _retire_generated_opencode_dir(home: Path, bin_dir: Path, *, dry_run: bool) -> list[str]:
    """Remove ``~/.opencode`` when it holds only generated files and the Lab's link.

    A real ``bin`` (a manual install) or any file of the user's own (agents,
    commands, plugins) keeps the folder as it is.
    """
    base = home / ".opencode"
    if base.is_symlink() or not base.is_dir():
        return []
    children = list(base.iterdir())
    if any(child.name not in _OPENCODE_GENERATED for child in children):
        return []
    link = base / "bin"
    if (link.exists() or link.is_symlink()) and not (link.is_symlink() and _same(link, bin_dir)):
        return []
    if dry_run:
        return ["retire:.opencode"]
    shutil.rmtree(base, ignore_errors=True)
    return ["retire:.opencode"] if not base.exists() else ["kept:.opencode"]


def _strip_fast_io(text: str) -> str:
    begin = text.find(_FAST_IO_BEGIN)
    end = text.find(_FAST_IO_END)
    if begin == -1 or end == -1 or end < begin:
        return text
    after = end + len(_FAST_IO_END)
    if after < len(text) and text[after] == "\n":
        after += 1
    body = (text[:begin] + text[after:]).strip()
    return (body + "\n") if body else ""


def _render_fast_io() -> str:
    from canfar_lab.shell.session_env import resolve_session_env

    env = resolve_session_env(ensure=False)
    bin_dir = str(env.canfar_lab_bin_dir)
    lines = [
        _FAST_IO_BEGIN,
        f"export CANFAR_LAB_BIN_DIR={_sh(bin_dir)}",
        f"export NPM_CONFIG_PREFIX={_sh(str(env.canfar_lab_npm_prefix))}",
        f"export XDG_CACHE_HOME={_sh(str(env.xdg_cache_home))}",
        f"export XDG_DATA_HOME={_sh(str(env.xdg_data_home))}",
        f"export XDG_STATE_HOME={_sh(str(env.xdg_state_home))}",
        f"export NPM_CONFIG_CACHE={_sh(str(env.npm_config_cache))}",
        f"export UV_CACHE_DIR={_sh(str(env.uv_cache_dir))}",
        f"export PIP_CACHE_DIR={_sh(str(env.pip_cache_dir))}",
        f"export TMPDIR={_sh(str(env.tmpdir))}",
        # $SCRATCH is empty in a new session: create TMPDIR or fall back to /tmp.
        'mkdir -p -- "${TMPDIR}" 2>/dev/null || export TMPDIR=/tmp',
        f"export PUPPETEER_CACHE_DIR={_sh(str(env.xdg_cache_home / 'puppeteer'))}",
        *(f"export {name}={_sh(value)}" for name, value in AGENT_SESSION_ENV.items()),
        'case ":${PATH}:" in',
        '  *":${CANFAR_LAB_BIN_DIR}:"*) ;;',
        '  *) export PATH="${CANFAR_LAB_BIN_DIR}:${PATH}" ;;',
        "esac",
        _FAST_IO_END,
    ]
    return "\n".join(lines) + "\n"


def _sh(value: str) -> str:
    return shlex.quote(value)


def sync_fast_io_env(home: Path) -> str | None:
    """Export the bin root and scratch caches from ``agent-env.sh``.

    Interactive shells already source that file. Without scratch the block is
    removed so a laptop shell is left on its own paths.
    """
    from canfar_lab.shell.session_env import install_scratch_dir

    hook = home / ".canfar" / "lab" / "agent-env.sh"
    current = hook.read_text(encoding="utf-8") if hook.is_file() else ""
    base = _strip_fast_io(current)
    scratch = install_scratch_dir()
    if scratch is None:
        if base == current:
            return None
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.write_text(base, encoding="utf-8")
        return "cleared"
    block = _render_fast_io()
    text = base.rstrip() + ("\n\n" if base.strip() else "") + block
    if text == current:
        return None
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text(text, encoding="utf-8")
    _ensure_bashrc_hook(home)
    return "updated"


def _ensure_bashrc_hook(home: Path) -> None:
    bashrc = home / ".bashrc"
    if not bashrc.is_file():
        return
    text = bashrc.read_text(encoding="utf-8")
    if _BASHRC_SOURCE in text:
        return
    with bashrc.open("a", encoding="utf-8") as fh:
        fh.write(f"\n# canfar lab agent setup\n{_BASHRC_SOURCE}\n")


def set_bin_root(home: Path, root: str, *, dry_run: bool = False) -> list[str]:
    """Remember home or scratch and point drop directories at that root."""
    from canfar_lab.shell.session_env import install_scratch_dir

    scratch = install_scratch_dir()
    if scratch is None:
        raise LabError(
            "Home vs scratch is a CANFAR session choice.",
            hint="On a laptop, agents install in their usual places.",
        )
    if root not in ROOTS:
        raise LabError(
            f"Unknown install root {root!r}.",
            hint="canfar lab agent install --root home|scratch",
        )
    actions = [f"root:{root}"]
    if not dry_run:
        write_bin_root(home, root)
    actions.extend(align_home_bin_drops(home, scratch=scratch, root=root, dry_run=dry_run))
    if not dry_run:
        synced = sync_fast_io_env(home)
        if synced:
            actions.append(f"env:{synced}")
    return actions


def second_home_binary_issues(home: Path, scratch: Path) -> list[str]:
    """A real file on home that also exists in the scratch bin."""
    bin_dir = scratch / ".local" / "bin"
    issues: list[str] = []
    for rel in DROP_DIR_RELS:
        src = home / rel
        if src.is_symlink() or not src.is_dir():
            continue
        try:
            children = list(src.iterdir())
        except OSError:
            continue
        for child in children:
            if not (child.is_file() or child.is_symlink()):
                continue
            if (bin_dir / child.name).exists():
                issues.append(f"second binary on home: {child} (install root is scratch)")
    return issues


def layout_report(home: Path) -> dict[str, object]:
    """Root, cache placement, and home-binary clashes. No secrets."""
    from canfar_lab.core.paths import quota_used_pct
    from canfar_lab.shell.session_env import install_scratch_dir, resolve_session_env

    scratch = install_scratch_dir()
    root = effective_root(home, scratch)
    env = resolve_session_env(ensure=False)
    issues: list[str] = []
    warnings: list[str] = []
    if scratch is not None:
        try:
            cache = env.xdg_cache_home.resolve()
            scratch_res = scratch.resolve()
            on_scratch = cache == scratch_res or scratch_res in cache.parents
        except OSError:
            on_scratch = False
        if not on_scratch:
            issues.append(f"XDG cache is not on scratch ({env.xdg_cache_home})")
        if root == ROOT_SCRATCH:
            issues.extend(second_home_binary_issues(home, scratch))
        if root == ROOT_HOME:
            quota = quota_used_pct(home)
            if quota is not None and quota >= 90:
                warnings.append(
                    f"Home quota {quota}% — binaries on home are slower and share a small disk"
                )
    return {
        "root": root,
        "choice": scratch is not None,
        # Scratch is the CANFAR default. Laptops have no home-vs-scratch choice.
        "default_root": ROOT_SCRATCH if scratch is not None else None,
        "bin_dir": str(env.canfar_lab_bin_dir),
        "warnings": warnings,
        "issues": issues,
    }


def settings_payload(home: Path) -> dict[str, object]:
    """Studio settings section: root, key names, doctor lines. Never secret values."""
    from canfar_lab.agent.keys import status

    report = layout_report(home)
    keys = [
        {
            "key": row["key"],
            "label": row.get("label") or row["key"],
            "present": bool(row["present"]),
            "sources": list(row["sources"]),
            "signup_url": row.get("signup_url") or "",
        }
        for row in status(home)
    ]
    return {**report, "keys": keys}

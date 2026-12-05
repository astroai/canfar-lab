"""Resolve AstroAI lab session environment (paths, caches, runtime dirs)."""

from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from pathlib import Path

from canfar_lab import config_dir
from canfar_lab.config.settings import get_settings
from canfar_lab.core.session_common import find_arc_project_root, scratch_cache_root, user_tag


def _path_under_roots(path: Path, *roots: Path) -> bool:
    for root in roots:
        if not root.is_dir():
            continue
        try:
            if path.is_relative_to(root):
                return True
        except OSError:
            continue
    return False


def _under_home(path: Path) -> bool:
    try:
        resolved = path.expanduser().resolve()
        home = Path.home().resolve()
        return resolved == home or resolved.is_relative_to(home)
    except (OSError, RuntimeError, ValueError):
        return False


def _custom_cache_base() -> Path | None:
    from canfar_lab.session.workspace import cache_base

    try:
        return cache_base()
    except Exception:  # noqa: BLE001 — a bad settings file must not break env export
        return None


def _session_cache_root(work: Path, scratch: Path | None) -> Path:
    """Package caches live on scratch, else work — never under $HOME."""
    root = scratch_cache_root(work, scratch)
    if not _under_home(root):
        return root
    return Path("/tmp") / f".cache-{user_tag()}"


def _env_path_or(var: str, default: Path) -> Path:
    """``$var`` when set and non-empty; ``VAR=`` is unset, not ``Path("")`` (".")."""
    raw = os.environ.get(var, "").strip()
    return Path(raw) if raw else default


def _session_cache_path(var: str, default: Path, work: Path, scratch: Path | None) -> Path:
    """Scratch-backed caches win over image build-time ENV when scratch is mounted.

    When scratch is absent, a pre-existing env value is kept only if it already
    lives under the work dir; otherwise the build-time system-prefix default
    (e.g. /usr/local/share/pixi/cache) is redirected to the session default.
    Paths under $HOME are never kept (CANFAR home quota).
    """
    raw = os.environ.get(var, "").strip()
    if raw:
        path = Path(raw)
        if not _under_home(path):
            roots: list[Path] = [work]
            if scratch is not None:
                roots.append(scratch)
            if _path_under_roots(path, *roots):
                return path
    return default


def _session_runtime_path(var: str, default: Path, scratch: Path | None) -> Path:
    """Runtime roots (uv/pixi/mamba) stay off /usr/local build-time prefixes.

    A pre-existing env value is kept only if it already lives under the runtime
    root (CANFAR_LAB_RUNTIME_ROOT) or scratch; otherwise the build-time
    system-prefix default (e.g. /usr/local/share/micromamba) is redirected to
    the session default.
    """
    raw = os.environ.get(var, "").strip()
    if raw:
        path = Path(raw)
        runtime_root = os.environ.get("CANFAR_LAB_RUNTIME_ROOT", "").strip()
        roots: list[Path] = []
        if scratch is not None:
            roots.append(scratch)
        if runtime_root:
            rp = Path(runtime_root)
            if rp not in roots:
                roots.append(rp)
        if _path_under_roots(path, *roots):
            return path
    return default


def resolve_work_dir() -> Path:
    settings = get_settings()
    return settings.resolve_work_dir()


def resolve_scratch_dir() -> Path | None:
    settings = get_settings()
    return settings.resolve_scratch_dir()


def on_canfar_session() -> bool:
    """True on a Skaha session or an image that set ``ASTROAI_SESSION_KIND=studio``.

    A laptop directory named scratch, or a copied ``SCRATCH`` variable, is not
    a session. Home vs scratch is only a choice here.
    """
    from canfar_lab.studio import detect_profile

    return detect_profile() == "canfar"


def install_scratch_dir() -> Path | None:
    """Scratch disk used for CLI installs. ``None`` on a laptop."""
    if not on_canfar_session():
        return None
    return resolve_scratch_dir()


def user_bin_dir(work: Path, scratch: Path | None) -> Path:
    """CLI install dir — prefer ``$SCRATCH/.local/bin`` on CANFAR (fast local disk).

    ``/arc/home`` (``~/.local/bin``) is NFS and too slow for agent CLI installs.
    Override with ``CANFAR_LAB_BIN_DIR``. Configs still live under ``$HOME``.
    """
    from canfar_lab.agent.bin_root import bin_dir_override, session_bin_dir

    home = Path.home()
    override = bin_dir_override(home, scratch)
    if override is not None:
        _try_mkdir(override)
        return override
    if scratch is not None:
        path = session_bin_dir(home, scratch)
        try:
            path.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            pass
    proj = find_arc_project_root()
    if proj is not None:
        path = proj / ".local" / "bin"
        try:
            path.mkdir(parents=True, exist_ok=True)
            return path
        except OSError:
            pass
    # Never install into the user home (~/.local/bin). Last resort: the
    # session runtime root — scratch-backed when scratch exists, else
    # work-dir-backed (same pattern as uv/pixi/mamba runtime dirs).
    path = runtime_root(work, scratch) / "bin"
    _try_mkdir(path)
    return path


def _try_mkdir(path: Path) -> bool:
    """Create *path*; False when the disk refuses (read-only home, full quota).

    Resolving paths must not crash ``status``, ``env export`` or the shell
    profile; the install that later writes there reports the real error.
    """
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False
    return True


def team_bin_dir() -> Path | None:
    proj = find_arc_project_root()
    if proj is None:
        return None
    path = proj / ".local" / "bin"
    try:
        path.mkdir(parents=True, exist_ok=True)
        return path
    except OSError:
        return None


def _npm_prefix(bin_dir: Path) -> Path:
    """npm global prefix — parent of the managed bin dir (scratch ``.local``)."""
    for key in ("CANFAR_LAB_NPM_PREFIX", "NPM_CONFIG_PREFIX"):
        raw = os.environ.get(key, "").strip()
        if raw:
            return Path(raw)
    return bin_dir.parent


def runtime_root(work: Path, scratch: Path | None) -> Path:
    custom = os.environ.get("CANFAR_LAB_RUNTIME_ROOT", "").strip()
    if custom:
        return Path(custom)
    user = user_tag()
    if scratch is not None:
        return scratch / f".runtime-{user}"
    return work / f".runtime-{user}"


@dataclass(frozen=True)
class SessionEnv:
    work_dir: Path
    scratch_dir: Path | None
    project_dir: Path | None
    canfar_lab_bin_dir: Path
    canfar_lab_team_bin: Path | None
    canfar_lab_npm_prefix: Path
    canfar_lab_runtime_root: Path
    canfar_lab_save_dir: Path
    canfar_lab_config_dir: Path
    uv_cache_dir: Path
    pip_cache_dir: Path
    npm_config_cache: Path
    pixi_cache_dir: Path
    rattler_cache_dir: Path
    mamba_pkgs_dirs: Path
    uv_python_install_dir: Path
    uv_tool_dir: Path
    pixi_home: Path
    mamba_root_prefix: Path
    hf_home: Path
    torch_home: Path
    tmpdir: Path
    xdg_cache_home: Path
    xdg_config_home: Path
    xdg_data_home: Path
    xdg_state_home: Path
    pythonpath_extra: str

    def exports(self) -> dict[str, str]:
        out: dict[str, str] = {
            "SRCDIR": str(self.work_dir),
            "WORK": str(self.work_dir),
            "CANFAR_LAB_BIN_DIR": str(self.canfar_lab_bin_dir),
            "CANFAR_LAB_NPM_PREFIX": str(self.canfar_lab_npm_prefix),
            "CANFAR_LAB_RUNTIME_ROOT": str(self.canfar_lab_runtime_root),
            "CANFAR_LAB_SAVE_DIR": str(self.canfar_lab_save_dir),
            "CANFAR_LAB_CONFIG_DIR": str(self.canfar_lab_config_dir),
            "NPM_CONFIG_PREFIX": str(self.canfar_lab_npm_prefix),
            "PYTHONUSERBASE": str(self.canfar_lab_npm_prefix),
            "UV_CACHE_DIR": str(self.uv_cache_dir),
            "PIP_CACHE_DIR": str(self.pip_cache_dir),
            "NPM_CONFIG_CACHE": str(self.npm_config_cache),
            "npm_config_cache": str(self.npm_config_cache),
            "PIXI_CACHE_DIR": str(self.pixi_cache_dir),
            "RATTLER_CACHE_DIR": str(self.rattler_cache_dir),
            "MAMBA_PKGS_DIRS": str(self.mamba_pkgs_dirs),
            "CONDA_PKGS_DIRS": str(self.mamba_pkgs_dirs),
            "UV_PYTHON_INSTALL_DIR": str(self.uv_python_install_dir),
            "UV_PYTHON_BIN_DIR": str(self.canfar_lab_bin_dir),
            "UV_TOOL_DIR": str(self.uv_tool_dir),
            "UV_TOOL_BIN_DIR": str(self.canfar_lab_bin_dir),
            "PIXI_HOME": str(self.pixi_home),
            "MAMBA_ROOT_PREFIX": str(self.mamba_root_prefix),
            "HF_HOME": str(self.hf_home),
            "TRANSFORMERS_CACHE": str(self.hf_home),
            "HF_DATASETS_CACHE": str(self.hf_home / "datasets"),
            "TORCH_HOME": str(self.torch_home),
            "MPLCONFIGDIR": str(self.xdg_cache_home / "matplotlib"),
            "TMPDIR": str(self.tmpdir),
            "XDG_CACHE_HOME": str(self.xdg_cache_home),
            "XDG_CONFIG_HOME": str(self.xdg_config_home),
            "XDG_DATA_HOME": str(self.xdg_data_home),
            "XDG_STATE_HOME": str(self.xdg_state_home),
            # Puppeteer (omp browser tool + stock Chrome) — never dlopen from /arc.
            "PUPPETEER_CACHE_DIR": str(self.xdg_cache_home / "puppeteer"),
            # Codex SQLite WAL off /arc (config/auth stay under ~/.codex via CODEX_HOME).
            "CODEX_SQLITE_HOME": str(self.xdg_data_home / "codex-sqlite"),
            # Hermes state.db lives under HERMES_HOME; keep it on scratch.
            "HERMES_HOME": str(self.xdg_data_home / "hermes-home"),
            "UV_LINK_MODE": os.environ.get("UV_LINK_MODE", "").strip() or "copy",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        }
        if self.scratch_dir is not None:
            out["SCRATCH"] = str(self.scratch_dir)
        if self.project_dir is not None:
            out["PROJECT"] = str(self.project_dir)
        if self.canfar_lab_team_bin is not None:
            out["CANFAR_LAB_TEAM_BIN"] = str(self.canfar_lab_team_bin)
        path_parts = []
        if self.canfar_lab_team_bin is not None:
            path_parts.append(str(self.canfar_lab_team_bin))
        path_parts.append(str(self.canfar_lab_bin_dir))
        out["CANFAR_LAB_PATH_PREFIX"] = ":".join(path_parts)
        if self.pythonpath_extra:
            out["PYTHONPATH"] = self.pythonpath_extra
        return out

    def ensure_dirs(self) -> None:
        for path in (
            self.work_dir,
            self.canfar_lab_bin_dir,
            self.uv_cache_dir,
            self.pip_cache_dir,
            self.npm_config_cache,
            self.pixi_cache_dir,
            self.rattler_cache_dir,
            self.mamba_pkgs_dirs,
            self.uv_python_install_dir,
            self.uv_tool_dir,
            self.pixi_home,
            self.mamba_root_prefix,
            self.hf_home,
            self.torch_home,
            self.tmpdir,
            self.xdg_cache_home,
            self.xdg_data_home,
            self.xdg_state_home,
            self.xdg_cache_home / "puppeteer",
            self.xdg_data_home / "codex-sqlite",
            self.xdg_data_home / "hermes-home",
            self.canfar_lab_npm_prefix,
        ):
            _try_mkdir(path)  # one unwritable cache must not drop the whole env
        if self.canfar_lab_team_bin is not None:
            _try_mkdir(self.canfar_lab_team_bin)
        # omp only honors XDG when $XDG_*/omp already exists (upstream DirResolver).
        from canfar_lab.core.home_layout import ensure_omp_xdg_roots, seed_hermes_home

        ensure_omp_xdg_roots(self.xdg_cache_home, self.xdg_data_home, self.xdg_state_home)
        seed_hermes_home(self.xdg_data_home / "hermes-home", Path.home())


def _pythonpath_extra(work: Path) -> str:
    parts: list[str] = []
    extra = os.environ.get("CANFAR_LAB_PYTHONPATH", "").strip()
    if extra:
        parts.extend(p for p in extra.split(":") if p)
    manifest = work / ".canfar-lab" / "pythonpath"
    if manifest.is_file():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                parts.append(line)
    existing = os.environ.get("PYTHONPATH", "").strip()
    if existing:
        parts.extend(p for p in existing.split(":") if p)
    # The profile re-sources this export in every nested shell; the previous
    # export is now ``existing``, so keep the first copy of each entry only.
    return ":".join(dict.fromkeys(parts))


def resolve_session_env(*, ensure: bool = True) -> SessionEnv:
    work = resolve_work_dir()
    scratch = resolve_scratch_dir()
    # Caches and runtime state: $SCRATCH unless the user picked another root
    # in the Lab Settings (never /arc/home; see session.workspace).
    cache_base = _custom_cache_base() or scratch
    cache_root = _session_cache_root(work, cache_base)
    bin_dir = user_bin_dir(work, install_scratch_dir())
    runtime = runtime_root(work, cache_base)
    home = Path.home()
    xdg_config = _env_path_or("XDG_CONFIG_HOME", home / ".config")
    # Keep XDG_DATA_HOME on $HOME for small durable agent/jupyter specs;
    # package download caches use XDG_CACHE_HOME / explicit *_CACHE_* vars.
    # When a scratch disk exists, bulk data lands there instead so agent
    # runtimes do not eat the home quota; tiny durable specs stay on /arc.
    if cache_base is not None:
        xdg_data = _session_cache_path("XDG_DATA_HOME", cache_root / "data", work, cache_base)
        xdg_state = _session_cache_path("XDG_STATE_HOME", cache_root / "state", work, cache_base)
    else:
        xdg_data = _env_path_or("XDG_DATA_HOME", home / ".local" / "share")
        xdg_state = _env_path_or("XDG_STATE_HOME", home / ".local" / "state")
    xdg_cache = _session_cache_path("XDG_CACHE_HOME", cache_root, work, cache_base)

    if cache_base is not None:
        hf_default = cache_root / "huggingface"
        torch_default = cache_root / "torch"
        tmp_default = cache_base / f".tmp-{user_tag()}"
        hf = _session_cache_path("HF_HOME", hf_default, work, cache_base)
        torch = _session_cache_path("TORCH_HOME", torch_default, work, cache_base)
        tmp = _session_cache_path("TMPDIR", tmp_default, work, cache_base)
        pixi_home = _session_runtime_path("PIXI_HOME", runtime / "pixi", cache_base)
    else:
        hf = _env_path_or("HF_HOME", xdg_cache / "huggingface")
        torch = _env_path_or("TORCH_HOME", xdg_cache / "torch")
        tmp = _env_path_or("TMPDIR", work / f".tmp-{user_tag()}")
        pixi_home = _env_path_or("PIXI_HOME", xdg_data / "pixi")

    env = SessionEnv(
        work_dir=work,
        scratch_dir=scratch,
        project_dir=find_arc_project_root(),
        canfar_lab_bin_dir=bin_dir,
        canfar_lab_team_bin=team_bin_dir(),
        canfar_lab_npm_prefix=_npm_prefix(bin_dir),
        canfar_lab_runtime_root=runtime,
        canfar_lab_save_dir=get_settings().resolve_save_dir(),
        canfar_lab_config_dir=config_dir(),
        uv_cache_dir=_session_cache_path("UV_CACHE_DIR", cache_root / "uv", work, cache_base),
        pip_cache_dir=_session_cache_path("PIP_CACHE_DIR", cache_root / "pip", work, cache_base),
        npm_config_cache=_session_cache_path(
            "NPM_CONFIG_CACHE", cache_root / "npm", work, cache_base
        ),
        pixi_cache_dir=_session_cache_path("PIXI_CACHE_DIR", cache_root / "pixi", work, cache_base),
        rattler_cache_dir=_session_cache_path(
            "RATTLER_CACHE_DIR", cache_root / "rattler", work, cache_base
        ),
        mamba_pkgs_dirs=_session_cache_path(
            "MAMBA_PKGS_DIRS", cache_root / "conda" / "pkgs", work, cache_base
        ),
        uv_python_install_dir=_session_runtime_path(
            "UV_PYTHON_INSTALL_DIR", runtime / "uv" / "python", cache_base
        ),
        uv_tool_dir=_session_runtime_path("UV_TOOL_DIR", runtime / "uv" / "tools", cache_base),
        pixi_home=pixi_home,
        mamba_root_prefix=_session_runtime_path(
            "MAMBA_ROOT_PREFIX", runtime / "micromamba", cache_base
        ),
        hf_home=hf,
        torch_home=torch,
        tmpdir=tmp,
        xdg_cache_home=xdg_cache,
        xdg_config_home=xdg_config,
        xdg_data_home=xdg_data,
        xdg_state_home=xdg_state,
        pythonpath_extra=_pythonpath_extra(work),
    )
    if ensure:
        env.ensure_dirs()
    return env


# profile.sh appends a few lines per shell to boot.log on the shared /arc home.
BOOT_LOG_MAX_BYTES = 256 * 1024


def rotate_boot_log() -> None:
    """Move boot.log to boot.log.1 once it passes BOOT_LOG_MAX_BYTES.

    Runs inside the ``env export`` that profile.sh already calls, so rotation
    costs one stat per shell and no extra process. One backup is kept.
    """
    custom = os.environ.get("CANFAR_LAB_CONFIG_DIR", "").strip()
    log = (Path(custom) if custom else config_dir()) / "boot.log"
    try:
        if log.stat().st_size > BOOT_LOG_MAX_BYTES:
            os.replace(log, log.with_name("boot.log.1"))
    except OSError:  # missing, or a race with another shell: never fail env export
        pass


def export_shell(*, ensure: bool = True) -> str:
    env = resolve_session_env(ensure=ensure)
    lines = [f"export {key}={shlex.quote(val)}" for key, val in env.exports().items()]
    return "\n".join(lines)


def export_json(*, ensure: bool = True) -> dict[str, str]:
    """Resolved session environment as a plain dict (machine-readable).

    Same values as `export_shell`, without the `export KEY=...` shell syntax.
    """
    return resolve_session_env(ensure=ensure).exports()

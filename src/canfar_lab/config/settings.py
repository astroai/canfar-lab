from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, ValidationError
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from canfar_lab import config_dir, saves_dir
from canfar_lab.core.session_common import PLATFORM_SRC, ensure_writable_dir, overlay_work_dir
from canfar_lab.errors import LabError


class LabSettings(BaseSettings):
    """Session workbench settings (Slurm-style env vars + optional config.yaml)."""

    model_config = SettingsConfigDict(
        env_prefix="CANFAR_LAB_",
        env_nested_delimiter="__",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Source directory (clones, init) and scratch disk: CANFAR_LAB_WORK_DIR /
    # CANFAR_LAB_SCRATCH_DIR or config.yaml (work_dir or srcdir, scratch_dir).
    # The generic $SRCDIR / $WORK / $SCRATCH are read in resolve_*_dir: a
    # session's $SRCDIR/$WORK beat a YAML work_dir (as in 0.10.0), while the
    # image's baked $SCRATCH loses to a YAML scratch_dir. Overlay /srcdir
    # relocates to $SCRATCH/src unless the user set something else.
    work_dir: Path | None = None
    scratch_dir: Path | None = None
    save_dir: Path | None = Field(default=None)
    # Session snapshots (`canfar lab save`, Settings): CANFAR_LAB_SNAPSHOTS_DIR
    # or config.yaml snapshots_dir; see resolve_snapshots_dir for the order.
    snapshots_dir: Path | None = None
    default_pm: Literal["pixi", "uv"] = "pixi"
    clone_from_env: str | None = None

    # --- sync + desk (docs/desk-sync.md §5.3) — flat keys in config.yaml ------
    # Shared home mailbox the desk/session watchers exchange requests through.
    # On a laptop set this to a shared path (SSHFS of arc:/home/$USER/…) or the
    # session side cannot see requests; see docs/desk-sync.md §6.4.
    sync_mailbox: Path | None = None
    sync_publish_mode: Literal["commit", "report"] = "commit"
    sync_absorb_mode: Literal["ff", "rebase"] | None = None
    sync_exclude: list[str] = Field(default_factory=list)
    # dsh spec for `canfar lab studio` on a laptop: pin|alpha|next|latest|newest|<version>.
    dsh_version: str = "newest"  # used by the `desk` alias
    desk_port: int = 5080
    apps_terminal: str = "auto"
    session_name: str = "astroai-studio"
    session_image: str = "images.canfar.net/astroai/studio:latest"
    # Floating AstroAI desk. The bar is always injectable; this flag only
    # opens it at boot. ``CANFAR_LAB_DESK=1`` (also ``true`` / ``yes``).
    desk: bool = False
    # Operator-staged local model (`canfar lab model stage --to DIR`), usually a
    # shared /arc path. ``CANFAR_LAB_MODEL_DIR``; no default.
    model_dir: Path | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # Environment first, then ~/.canfar/lab/config.yaml (docs/config.md).
        return (init_settings, env_settings, _YamlSource(settings_cls))

    def resolve_work_dir(self) -> Path:
        scratch = self.resolve_scratch_dir()
        # CANFAR_LAB_WORK_DIR wins, then an explicit $SRCDIR or $WORK (a job
        # started with it, or startup-studio from the Settings code folder),
        # then that Settings choice (persisted on /arc). The base image's ENV
        # WORK=/srcdir is a default, not a choice, so it comes after. A
        # config.yaml work_dir is last: the Settings page is the control.
        work = _env_path("WORK")
        explicit_work = work if work is not None and work != PLATFORM_SRC else None
        candidates = [
            _env_path("CANFAR_LAB_WORK_DIR"),
            _env_path("SRCDIR"),
            explicit_work,
            _saved_code_dir(scratch),
            work,
        ]
        for raw in (*candidates, self.work_dir):
            if raw is None:
                continue
            raw = raw.expanduser()
            relocated = overlay_work_dir(raw, scratch)
            if relocated is not None:
                return relocated
            if ensure_writable_dir(raw):
                return raw
        relocated = overlay_work_dir(Path("/srcdir"), scratch)
        if relocated is not None:
            return relocated
        for candidate in (Path("/srcdir"), Path.home() / "work"):
            if candidate.is_dir() and os.access(candidate, os.W_OK):
                return candidate
        return Path.cwd()

    def resolve_scratch_dir(self) -> Path | None:
        for raw in (self.scratch_dir, _env_path("SCRATCH")):
            if raw is not None and raw.is_dir() and os.access(raw, os.W_OK):
                return raw
        default = Path("/scratch")
        if default.is_dir() and os.access(default, os.W_OK):
            return default
        return None

    def resolve_snapshots_dir(self) -> Path:
        """Where session snapshots live; see :meth:`snapshots_dir_origin`."""
        return self.snapshots_dir_origin()[0]

    def snapshots_dir_origin(self) -> tuple[Path, str]:
        """The snapshot folder and what chose it.

        Mirrors the source dir: ``CANFAR_LAB_SNAPSHOTS_DIR`` (or the older
        ``CANFAR_LAB_SNAPSHOT_DIR``) wins, then the folder picked in Settings
        (``workspace.json``, the supported control), then a ``config.yaml``
        ``snapshots_dir``, then ``~/.canfar/lab/snapshots``. The second item is
        the env var name, ``settings``, ``config`` or ``default``.
        """
        for name in SNAPSHOTS_DIR_ENV:
            env = _env_path(name)
            if env is not None:
                return env.expanduser(), name
        chosen = _saved_snapshot_dir()
        if chosen is not None:
            return chosen, "settings"
        if self.snapshots_dir is not None:
            return self.snapshots_dir.expanduser(), "config"
        return config_dir() / "snapshots", "default"

    def resolve_save_dir(self) -> Path:
        if self.save_dir is not None:
            return self.save_dir
        custom = _env_path("CANFAR_LAB_SAVE_DIR")
        if custom is not None:
            return custom
        return saves_dir()


#: Variables that set the snapshot folder, first wins. The singular one is
#: what 0.10 and earlier documented; it stays an alias.
SNAPSHOTS_DIR_ENV = ("CANFAR_LAB_SNAPSHOTS_DIR", "CANFAR_LAB_SNAPSHOT_DIR")


def config_file_path() -> Path:
    return config_dir() / "config.yaml"


def _saved_snapshot_dir() -> Path | None:
    from canfar_lab.session.workspace import load

    try:
        chosen = load().snapshot_dir
    except Exception:  # noqa: BLE001 — a bad settings file must not break path resolution
        return None
    return Path(chosen) if chosen else None


def _saved_code_dir(scratch: Path | None) -> Path | None:
    from canfar_lab.session.workspace import configured_code_dir

    try:
        return configured_code_dir(scratch=scratch)
    except Exception:  # noqa: BLE001 — a bad settings file must not break path resolution
        return None


def _env_path(name: str) -> Path | None:
    val = os.environ.get(name, "").strip()
    return Path(val) if val else None


def _yaml_settings_source() -> dict:
    path = config_file_path()
    if not path.is_file():
        return {}
    import yaml

    try:
        with path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise LabError(
            f"Cannot read {path}: {exc}",
            hint="Fix or remove the file (every key is optional; see docs/config.md).",
        ) from exc
    return data if isinstance(data, dict) else {}


class _YamlSource(PydanticBaseSettingsSource):
    """``~/.canfar/lab/config.yaml``, below the environment in precedence."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        data = _yaml_settings_source()
        if "srcdir" in data:  # documented synonym of work_dir
            srcdir = data.pop("srcdir")
            data.setdefault("work_dir", srcdir)
        if "snapshot_dir" in data:  # the Settings file's spelling
            data.setdefault("snapshots_dir", data.pop("snapshot_dir"))
        return data


def _settings_error(exc: ValidationError) -> LabError:
    bits = []
    for err in exc.errors():
        name = str(err["loc"][0]) if err.get("loc") else "?"
        known = name in LabSettings.model_fields
        env = f"CANFAR_LAB_{name.upper()}" if known else name
        bits.append(f"{env} / {name}: {err['msg']}")
    return LabError(
        "Bad setting: " + "; ".join(bits),
        hint=f"Fix the environment variable, or the key in {config_file_path()}.",
    )


@lru_cache
def get_settings() -> LabSettings:
    try:
        return LabSettings()
    except ValidationError as exc:
        raise _settings_error(exc) from exc

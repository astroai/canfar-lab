"""Per-user Ray cluster configuration on ``/arc/home``.

One Ray cluster per user. Its files live in one directory::

    ~/.canfar/lab/ray/active                      name of the user's cluster
    ~/.canfar/lab/ray/clusters/<name>/cluster.json   this config (pools, manager)
    ~/.canfar/lab/ray/clusters/<name>/autoscaling.yaml  Ray autoscaler YAML
    ~/.canfar/lab/ray/clusters/<name>/autoscaler-status.json  provider status
    ~/.canfar/lab/ray/clusters/<name>/nodes/<session>.json    worker IPs
    ~/.canfar/lab/ray/clusters/<name>/head.json      head IP + ports (manager)

``cluster start`` writes ``cluster.json`` and the YAML; the manager reads them
at boot (Skaha passes no ``-e`` env to contributed sessions). Both Ray
autoscalers (v1 and v2) re-read the YAML on every update and the provider
re-reads ``cluster.json``, so pool changes on a running cluster apply without
restarting the manager. Manager settings (:meth:`ClusterConfig.shape_key`)
need a new manager.

The manager runs as a headless session by default (no interactive-session
slot); clients reach it on the head pod IP from ``head.json`` (see
:func:`canfar_workload.dashboard.read_head_record`). ``mode="contributed"``
gives it a Skaha URL and web UI instead.

This replaces the single ``~/.config/canfar/lab/ray-manager.env``; the manager
still sources that file when no cluster config exists (older CLIs).
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from canfar_workload.pools import NodePool, default_pools

logger = logging.getLogger(__name__)

# No "-": worker sessions are ray-as-<cluster>-<pool>-…, and pool names use "-",
# so a hyphenated cluster ("c1-big") would share a prefix with another ("c1").
_CLUSTER_NAME_RE = re.compile(r"^[a-z][a-z0-9]{0,19}$")
DEFAULT_CLUSTER_NAME = "default"
MANAGER_MODES = ("headless", "contributed")
_HEAD_TYPE = "ray.head.default"


def safe_cluster_name(raw: str) -> str:
    """*raw* as a valid cluster name: lowercase letters and digits, letter first.

    For names that come from elsewhere (``RAY_CLUSTER_ID`` is ``mgr-<session>``
    on a manager without a cluster config): ``mgr-u4n3gbxq`` -> ``mgru4n3gbxq``.
    """
    name = re.sub(r"[^a-z0-9]", "", raw.lower()).lstrip("0123456789")[:20]
    return name or DEFAULT_CLUSTER_NAME


def ray_home() -> Path:
    return Path(os.environ.get("HOME", str(Path.home()))) / ".canfar" / "lab" / "ray"


def cluster_dir(name: str) -> Path:
    return ray_home() / "clusters" / name


def active_pointer() -> Path:
    return ray_home() / "active"


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def expand_image(image: str) -> str:
    """A short AstroAI image name as a full reference; full references unchanged.

    ``improc`` -> ``images.canfar.net/astroai/improc:<tag>`` (the cluster's tag:
    ``RAY_IMAGE_TAG``, then ``BUILD_TAG``, then ``latest``; see
    :func:`canfar_workload.settings.ray_image`). ``improc:26.11`` keeps its
    tag; ``registry/project/name:tag`` is used as given.
    """
    image = image.strip()
    if "/" in image:
        return image
    from canfar_workload.settings import ray_image

    ref, _, digest = image.partition("@")
    name, _, tag = ref.partition(":")
    full = ray_image(name)
    if not tag and not digest:
        return full
    repo = full.rsplit(":", 1)[0]
    return repo + (f":{tag}" if tag else "") + (f"@{digest}" if digest else "")


@dataclass
class ClusterConfig:
    """Everything that defines a user's Ray cluster."""

    name: str = DEFAULT_CLUSTER_NAME
    # headless: no interactive slot, reached by pod IP; contributed: Skaha URL + UI.
    mode: str = "headless"
    manager_image: str = ""
    manager_cores: int = 2
    manager_ram_gb: int = 8
    # Flexible by default: a fixed request can stay Pending for hours on a
    # full platform; cores/ram are then only the nominal size.
    manager_flexible: bool = True
    idle_timeout_minutes: int = 5
    # 1 = Ray's v1 StandardAutoscaler (default); 2 = autoscaler v2.
    autoscaler_version: int = 1
    # Seconds a worker raylet keeps retrying a lost head before exiting (F14).
    gcs_reconnect_timeout_s: int = 60
    heartbeat_timeout_seconds: int = 120
    pools: dict[str, NodePool] = field(default_factory=default_pools)
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def validate(self) -> None:
        if not _CLUSTER_NAME_RE.match(self.name):
            raise ValueError(
                f"cluster name {self.name!r}: 1-20 lowercase letters or digits, "
                "starting with a letter"
            )
        if self.mode not in MANAGER_MODES:
            raise ValueError(f"mode must be one of {MANAGER_MODES}")
        if self.autoscaler_version not in (1, 2):
            raise ValueError("autoscaler_version must be 1 or 2")
        if self.idle_timeout_minutes < 1:
            raise ValueError("idle_timeout_minutes must be >= 1")
        if not self.pools:
            raise ValueError("a cluster needs at least one pool")
        for pool in self.pools.values():
            pool.validate()

    @property
    def dir(self) -> Path:
        return cluster_dir(self.name)

    @property
    def config_path(self) -> Path:
        return self.dir / "cluster.json"

    @property
    def yaml_path(self) -> Path:
        return self.dir / "autoscaling.yaml"

    @property
    def status_path(self) -> Path:
        return self.dir / "autoscaler-status.json"

    @property
    def nodes_dir(self) -> Path:
        return self.dir / "nodes"

    def max_workers(self) -> int:
        return sum(p.max_workers for p in self.pools.values())

    def shape_key(self) -> dict[str, Any]:
        """Fields that need a new manager when they change (pools do not)."""
        return {
            "name": self.name,
            "mode": self.mode,
            "manager_image": self.manager_image,
            "manager_cores": self.manager_cores,
            "manager_ram_gb": self.manager_ram_gb,
            "manager_flexible": self.manager_flexible,
            "autoscaler_version": self.autoscaler_version,
            "gcs_reconnect_timeout_s": self.gcs_reconnect_timeout_s,
        }

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["pools"] = {name: pool.to_dict() for name, pool in self.pools.items()}
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, strict: bool = True) -> ClusterConfig:
        """A config from a mapping. Unknown keys raise unless ``strict=False``.

        ``strict=False`` is for ``cluster.json`` and the autoscaler YAML, which
        a newer canfar-lab may have written (a manager image is often older
        than the CLI): unknown keys are dropped with a logged warning. What
        users write (pools files, ``--pool``) stays strict.
        """
        data = dict(data)
        pools_raw = data.pop("pools", None) or {}
        known = set(cls.__dataclass_fields__)
        unknown = sorted(set(data) - known)
        if unknown and strict:
            raise ValueError(f"cluster config: unknown keys {unknown}")
        dropped: list[str] | None = None if strict else list(unknown)
        data = {k: v for k, v in data.items() if k in known}
        pools = {
            name: NodePool.from_dict(name, spec, unknown_keys=dropped)
            for name, spec in pools_raw.items()
        }
        if dropped:
            _warn_unknown_keys(str(data.get("name") or "default"), dropped)
        config = cls(**data, pools=pools or default_pools())
        config.validate()
        return config


_warned_unknown: set[tuple[str, tuple[str, ...]]] = set()


def _warn_unknown_keys(name: str, keys: list[str]) -> None:
    """Once per process and key set: status polls load the config often."""
    key = (name, tuple(keys))
    if key in _warned_unknown:
        return
    _warned_unknown.add(key)
    logger.warning(
        "cluster %s: ignoring settings this canfar-lab does not know (%s); "
        "a newer version wrote them",
        name,
        ", ".join(keys),
    )


def load_cluster_config(name: str | None = None) -> ClusterConfig | None:
    """The named cluster's config, or the active one. ``None`` when absent."""
    name = name or active_cluster_name()
    if not name:
        return None
    path = cluster_dir(name) / "cluster.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return ClusterConfig.from_dict(data, strict=False)


def active_cluster_name() -> str | None:
    try:
        name = active_pointer().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return name if _CLUSTER_NAME_RE.match(name or "") else None


def save_cluster_config(config: ClusterConfig, *, ray_version: str | None = None) -> Path:
    """Validate, then write ``cluster.json``, the autoscaler YAML and the pointer.

    The pointer makes this the user's one cluster.
    """
    from canfar_lab.utils.json_utils import atomic_write_text

    config.validate()
    config.updated_at = _now()
    config.dir.mkdir(parents=True, exist_ok=True)
    config.nodes_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(config.config_path, json.dumps(config.to_dict(), indent=2, sort_keys=True))
    write_autoscaling_yaml(config, ray_version=ray_version)
    atomic_write_text(active_pointer(), config.name + "\n")
    return config.config_path


def load_pools_file(path: str | Path) -> dict[str, NodePool]:
    """Pools from a YAML or JSON file: ``{pools: {name: {cores: 4, ...}}}``.

    A pool entry may name a built-in with ``from: cpu-io`` and override fields.
    """
    import yaml

    from canfar_workload.pools import BUILTIN_POOLS

    text = Path(path).read_text(encoding="utf-8")
    data = yaml.safe_load(text) or {}
    raw = data.get("pools", data) if isinstance(data, dict) else None
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{path}: expected a mapping of pools")
    pools: dict[str, NodePool] = {}
    for name, spec in raw.items():
        spec = dict(spec or {})
        template = spec.pop("from", name if name in BUILTIN_POOLS else None)
        base: dict[str, Any] = {}
        if template:
            if template not in BUILTIN_POOLS:
                raise ValueError(f"{path}: pool {name}: unknown built-in {template!r}")
            base = BUILTIN_POOLS[template].to_dict()
            base.pop("name")
        base.update(spec)
        pools[str(name)] = NodePool.from_dict(str(name), base)
    return pools


def autoscaling_yaml_text(config: ClusterConfig, *, ray_version: str | None = None) -> str:
    """Ray autoscaler YAML for *config*: one node type per pool."""
    provider_config: dict[str, Any] = {
        "cluster_config_path": str(config.config_path),
        "autoscaler_version": config.autoscaler_version,
    }
    if ray_version:
        provider_config["ray_version"] = ray_version
    node_types: dict[str, Any] = {
        _HEAD_TYPE: {"resources": {"CPU": 0}, "node_config": {}, "max_workers": 0},
    }
    for pool in config.pools.values():
        node_types[pool.name] = {
            "min_workers": pool.min_workers,
            "max_workers": pool.max_workers,
            "resources": pool.ray_resources(),
            "labels": pool.ray_labels(),
            "node_config": {},
        }
    doc = {
        "cluster_name": config.name,
        "max_workers": config.max_workers(),
        "idle_timeout_minutes": config.idle_timeout_minutes,
        "upscaling_speed": 1.0,
        "head_node_type": _HEAD_TYPE,
        "auth": {},
        # Workers start Ray themselves (start-worker.sh): no SSH, no updaters.
        "provider": {
            "type": "external",
            "module": "canfar_workload.autoscaler.CanfarNodeProvider",
            "disable_node_updaters": True,
            "disable_launch_config_check": True,
            "foreground_node_launch": True,
            "config": provider_config,
        },
        "available_node_types": node_types,
        "file_mounts": {},
        "cluster_synced_files": [],
        "file_mounts_sync_continuously": False,
        "head_setup_commands": [],
        "head_start_ray_commands": [],
        "worker_setup_commands": [],
        "worker_start_ray_commands": [],
        "initialization_commands": [],
        "setup_commands": [],
    }
    header = "# Generated by canfar lab (canfar_workload.cluster_config); do not edit.\n"
    return header + json.dumps(doc, indent=2, sort_keys=True) + "\n"


def write_autoscaling_yaml(
    config: ClusterConfig, *, path: Path | None = None, ray_version: str | None = None
) -> Path:
    from canfar_lab.utils.json_utils import atomic_write_text

    target = path or config.yaml_path
    target.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(target, autoscaling_yaml_text(config, ray_version=ray_version))
    return target


def manager_env_lines(config: ClusterConfig) -> list[str]:
    """``KEY=VALUE`` lines the manager startup exports (shell-safe values)."""
    lines = [
        f"RAY_CLUSTER_ID={config.name}",
        "RAY_AUTOSCALING_ENABLED=1",
        f"RAY_AUTOSCALING_CONFIG={config.yaml_path}",
        f"RAY_AUTOSCALING_MAX_WORKERS={config.max_workers()}",
        f"RAY_AUTOSCALING_IDLE_TIMEOUT_MINUTES={config.idle_timeout_minutes}",
        f"RAY_AUTOSCALER_VERSION={config.autoscaler_version}",
        f"RAY_GCS_RECONNECT_TIMEOUT_S={config.gcs_reconnect_timeout_s}",
        f"RAY_MANAGER_HEARTBEAT_TIMEOUT_SECONDS={config.heartbeat_timeout_seconds}",
        f"RAY_MANAGER_MODE={config.mode}",
    ]
    if config.autoscaler_version == 2:
        lines.append("RAY_enable_autoscaler_v2=1")
    else:
        lines.append("RAY_enable_autoscaler_v2=0")
    return lines


def legacy_env_config(path: Path) -> ClusterConfig | None:
    """Build a one-pool config from an old ``ray-manager.env``, if readable."""
    from canfar_workload.autoscaler import read_manager_autoscaling_env

    old = read_manager_autoscaling_env(path)
    if old is None:
        return None
    pool = NodePool(
        name="cpu",
        flexible=False,
        cores=max(1, old["cores"]),
        ram_gb=max(1, old["ram_gb"]),
        gpus=old["gpus"],
        min_workers=old["min_workers"],
        max_workers=max(old["min_workers"], old["max_workers"]),
    )
    return ClusterConfig(
        idle_timeout_minutes=max(1, old["idle_timeout_minutes"]), pools={"cpu": pool}
    )

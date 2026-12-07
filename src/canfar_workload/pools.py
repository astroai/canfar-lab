"""Typed node pools for a per-user Ray cluster on CANFAR.

A pool is one Ray node type: which image the workers run, whether Skaha gives
them fixed or flexible resources, what they advertise to Ray, and how many may
exist. Workloads that share a user's cluster are kept apart by pools, not by
separate clusters: cfhtcast on ``cpu-io`` (the ``improc`` image), pensus on
``mem-xl``, and each pool's ``max_workers`` acts as its quota.

Scaling without a ceiling
-------------------------
``max=auto`` (the default for the CPU pools ``cpu`` and ``cpu-io``, and for
new pools) sets no ceiling of the pool's own: workers are added while Ray has
queued work, at most ``max_pending`` of them waiting to start at once, and
CANFAR is the limit. A launch it refuses, or one left Pending past
``pending_minutes``, backs the pool off. Users say what one task needs, not
how many machines. ``auto`` is stored as :data:`AUTO_MAX_WORKERS`. The scarce
pools (``mem-xl``, ``gpu``) keep a ceiling.

Worker images
-------------
Any Ray-ready image can run a pool: ``ray-worker`` (the default, Ray only),
the science images ``improc`` and ``specproc`` (their venv carries the
cluster's exact Ray pin), or a full reference to your own image. Short names
resolve to ``images.canfar.net/astroai/<name>:<cluster tag>``
(:func:`canfar_workload.cluster_config.expand_image`). Workers are launched
with :data:`WORKER_ENTRYPOINT` as their command, so the image's own
ENTRYPOINT/CMD (a session startup script, a shell) does not matter; the
image needs that script and ``ASTROAI_RAY_VENV`` pointing at its Ray venv.
``ray-worker-improc`` is retired: it is read as ``improc``.

Each pool advertises a custom resource ``pool_<name>`` (dashes become
underscores) with ``POOL_RESOURCE_UNITS`` units, so a task pins itself to a
pool with ``@ray.remote(resources={"pool_cpu_io": 1})``. Ray autoscaler v1
plans on resources, so this works with either autoscaler; the
``astroai.pool`` node label is there for v2 label selectors.

Launch shapes and fallback
--------------------------
CANFAR RAM is close to fully allocated: a fixed request can stay Pending for
hours while a flexible pod starts in under a minute. A pool therefore has an
ordered list of launch *shapes*: the primary shape, then fallbacks. When a
session of shape *k* stays Pending past that shape's ``pending_minutes`` the
provider deletes it and the next launch uses shape *k+1*. A fixed pool falls
back to a flexible pod of the same nominal size by default.

Memory
------
Workers advertise ``memory`` and ``object_store_memory`` from the pool's RAM
(:func:`ray_memory_split`), capped at run time by the pod's cgroup limit, so a
flexible pod does not claim the node's whole RAM (review item F7).
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Iterator
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

GiB = 1024**3
POOL_RESOURCE_UNITS = 1000
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
# Fractions of a worker's RAM given to Ray task heap and the object store; the
# rest is left for the raylet, agents and the OS.
HEAP_FRACTION = 0.65
OBJECT_STORE_FRACTION = 0.20

# What every worker session runs (Skaha ``cmd`` = the container's command,
# which replaces the image ENTRYPOINT and drops its CMD). Ray-ready images ship
# it: ray-worker, improc and specproc (canfar-containers ray/worker).
WORKER_ENTRYPOINT = "/opt/astroai/bin/start-ray-worker.sh"
DEFAULT_WORKER_IMAGE = "ray-worker"
# Short names the Settings page offers, in order, with what they hold.
WORKER_IMAGES: dict[str, str] = {
    "ray-worker": "Ray worker (Ray only)",
    "improc": "improc (image processing)",
    "specproc": "specproc (spectroscopy)",
}
# Retired short names and what they now mean.
RETIRED_IMAGES: dict[str, str] = {"ray-worker-improc": "improc"}

# Docker reference grammar (distribution/reference), without the 255-char
# name limit's subtleties: [host[:port]/]path[/path...][:tag][@digest].
_LABEL = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?"
# A first component is a registry host only with a "." or a port, or as
# localhost (as Docker and canfar_ops.registry_host read it).
_DOMAIN = rf"(?:{_LABEL}(?:\.{_LABEL})+(?::[0-9]+)?|{_LABEL}:[0-9]+|localhost)"
_PATH = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_TAG = r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}"
_DIGEST = r"[A-Za-z][A-Za-z0-9]*(?:[-_+.][A-Za-z][A-Za-z0-9]*)*:[0-9a-fA-F]{32,}"
_IMAGE_RE = re.compile(rf"^(?:{_DOMAIN}/)?{_PATH}(?:/{_PATH})*(?::{_TAG})?(?:@{_DIGEST})?$")
# Notes for whoever is applying pools (retired image names): see image_notes().
_NOTES: ContextVar[list[str] | None] = ContextVar("canfar_pool_notes", default=None)


@contextlib.contextmanager
def image_notes() -> Iterator[list[str]]:
    """Collect messages about retired image names read inside this block."""
    notes: list[str] = []
    token = _NOTES.set(notes)
    try:
        yield notes
    finally:
        _NOTES.reset(token)


_warned_retired: set[tuple[str, str]] = set()


def normalize_worker_image(image: str, *, pool: str = "") -> str:
    """*image* with a retired short name replaced (``ray-worker-improc`` -> ``improc``).

    A tag is kept (``ray-worker-improc:26.12`` -> ``improc:26.12``). The
    message goes to an active :func:`image_notes` block and, once per process,
    to the log.
    """
    image = str(image).strip()
    name, sep, tag = image.partition(":")
    new = RETIRED_IMAGES.get(name) if "/" not in image else None
    if new is None:
        return image
    replaced = new + sep + tag
    where = f"pool {pool}: " if pool else ""
    message = (
        f"{where}worker image {image!r} is retired; using {replaced!r} (the {new} "
        f"science image now carries Ray). Write image={replaced} to silence this."
    )
    notes = _NOTES.get()
    if notes is not None and message not in notes:
        notes.append(message)
    if (pool, image) not in _warned_retired:
        _warned_retired.add((pool, image))
        logger.warning("%s", message)
    return replaced


def check_worker_image(image: str) -> str | None:
    """Why *image* cannot name a worker image, or ``None`` when it can.

    A short AstroAI name (``ray-worker``, ``improc``, ``specproc``, optionally
    ``:tag``) or a full reference (``registry/project/name:tag``).
    """
    if not image:
        return "the worker image is empty"
    if len(image) > 255:
        return "the worker image reference is longer than 255 characters"
    if not _IMAGE_RE.match(image):
        return (
            f"{image!r} is not an image reference: use ray-worker, improc, specproc, "
            "or a full reference such as images.canfar.net/PROJECT/NAME:TAG"
        )
    return None


def pool_resource_name(pool: str) -> str:
    """Custom Ray resource every worker of *pool* advertises."""
    return "pool_" + pool.replace("-", "_")


def ray_memory_split(ram_gb: float) -> tuple[int, int]:
    """``(memory_bytes, object_store_bytes)`` a worker with *ram_gb* advertises."""
    total = max(0.5, float(ram_gb)) * GiB
    return int(total * HEAP_FRACTION), int(total * OBJECT_STORE_FRACTION)


@dataclass(frozen=True)
class LaunchShape:
    """One way to ask Skaha for a worker of a pool."""

    flexible: bool
    cores: int
    ram_gb: int
    pending_minutes: int = 10

    def describe(self) -> str:
        kind = "flexible" if self.flexible else "fixed"
        return f"{kind} {self.cores}c/{self.ram_gb}G"


# ``max=auto``: no ceiling of the pool's own (see "Scaling without a ceiling").
AUTO_MAX_WORKERS = 1000


def max_label(value: Any) -> str:
    """``auto`` for :data:`AUTO_MAX_WORKERS`, else the number as given."""
    try:
        return "auto" if int(value) >= AUTO_MAX_WORKERS else str(value)
    except (TypeError, ValueError):
        return str(value)


def _max_workers(value: Any) -> int:
    if isinstance(value, str) and value.strip().lower() in {"auto", "none", "unlimited"}:
        return AUTO_MAX_WORKERS
    return min(int(value), AUTO_MAX_WORKERS)


@dataclass
class NodePool:
    """A Ray worker node type backed by CANFAR headless sessions."""

    name: str
    image: str = DEFAULT_WORKER_IMAGE
    flexible: bool = True
    cores: int = 2
    ram_gb: int = 8
    gpus: int = 0
    min_workers: int = 0
    max_workers: int = AUTO_MAX_WORKERS
    # At most this many sessions of the pool may be Pending at once.
    max_pending: int = 2
    pending_minutes: int = 10
    resources: dict[str, float] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    # Fallback shapes after the primary one; None means the default
    # (a fixed pool falls back to flexible with the same nominal size).
    fallback: list[dict[str, Any]] | None = None

    def validate(self) -> None:
        if not _NAME_RE.match(self.name):
            raise ValueError(
                f"pool name {self.name!r}: use 1-16 lowercase letters, digits or '-', "
                "starting with a letter"
            )
        if self.cores < 1 or self.ram_gb < 1:
            raise ValueError(f"pool {self.name}: cores and ram must be >= 1")
        if self.gpus < 0 or self.min_workers < 0 or self.max_workers < 0:
            raise ValueError(f"pool {self.name}: gpus/min/max must be >= 0")
        if self.min_workers > self.max_workers:
            raise ValueError(f"pool {self.name}: min_workers > max_workers")
        if self.max_pending < 1 or self.pending_minutes < 1:
            raise ValueError(f"pool {self.name}: max_pending and pending_minutes must be >= 1")
        for key in self.resources:
            if key in {"CPU", "GPU", "memory", "object_store_memory"}:
                raise ValueError(f"pool {self.name}: {key} is set by cores/gpus/ram")
        problem = check_worker_image(self.image)
        if problem:
            raise ValueError(f"pool {self.name}: {problem}")

    def shapes(self) -> list[LaunchShape]:
        primary = LaunchShape(self.flexible, self.cores, self.ram_gb, self.pending_minutes)
        out = [primary]
        extra = self.fallback
        if extra is None:
            extra = [] if self.flexible or self.gpus else [{"flexible": True}]
        for item in extra:
            out.append(
                LaunchShape(
                    flexible=bool(item.get("flexible", self.flexible)),
                    cores=int(item.get("cores", self.cores)),
                    ram_gb=int(item.get("ram_gb", item.get("ram", self.ram_gb))),
                    pending_minutes=int(item.get("pending_minutes", self.pending_minutes)),
                )
            )
        return out

    def ray_resources(self) -> dict[str, float]:
        """Resources this node type advertises (autoscaler planning + worker)."""
        heap, _store = ray_memory_split(self.ram_gb)
        res: dict[str, float] = {"CPU": self.cores, "memory": heap}
        if self.gpus:
            res["GPU"] = self.gpus
        res[pool_resource_name(self.name)] = POOL_RESOURCE_UNITS
        res.update({k: float(v) for k, v in self.resources.items()})
        return res

    def ray_labels(self) -> dict[str, str]:
        return {"astroai.pool": self.name, **self.labels}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(
        cls, name: str, data: dict[str, Any], *, unknown_keys: list[str] | None = None
    ) -> NodePool:
        """A pool from a mapping; unknown keys raise.

        With ``unknown_keys`` (a list to fill), unknown keys are dropped and
        named there instead: for ``cluster.json`` written by a newer version.
        """
        known = set(cls.__dataclass_fields__)
        data = dict(data)
        data.pop("name", None)
        aliases = {"ram": "ram_gb", "max": "max_workers", "min": "min_workers", "gpu": "gpus"}
        for alias, real in aliases.items():
            if alias in data:
                data.setdefault(real, data.pop(alias))
        unknown = set(data) - known
        if unknown and unknown_keys is None:
            raise ValueError(f"pool {name}: unknown keys {sorted(unknown)}")
        if unknown and unknown_keys is not None:
            unknown_keys.extend(f"pools.{name}.{key}" for key in sorted(unknown))
            data = {k: v for k, v in data.items() if k in known}
        if isinstance(data.get("image"), str):
            data["image"] = normalize_worker_image(data["image"], pool=name)
        if "max_workers" in data:
            data["max_workers"] = _max_workers(data["max_workers"])
        pool = cls(name=name, **data)
        pool.validate()
        return pool


def _builtin(name: str, **kw: Any) -> NodePool:
    return NodePool(name=name, **kw)


# Starting points for `--pool <name>`. Flexible pools start in under a minute on
# a full platform; fixed ones get what they ask for but may wait hours.
BUILTIN_POOLS: dict[str, NodePool] = {
    # General CPU work.
    "cpu": _builtin("cpu", cores=2, ram_gb=8),
    # Download-heavy fan-out (cfhtcast archive pulls): many small flexible pods
    # running the improc science image (Ray in its venv).
    "cpu-io": _builtin("cpu-io", image="improc", cores=4, ram_gb=16, max_pending=4),
    # Big-memory reduce steps (pensus assemble): fixed first, flexible fallback.
    "mem-xl": _builtin(
        "mem-xl",
        flexible=False,
        cores=8,
        ram_gb=64,
        max_workers=2,
        max_pending=1,
        pending_minutes=15,
    ),
    # One GPU worker; GPUs need fixed resources, so no flexible fallback.
    "gpu": _builtin(
        "gpu",
        flexible=False,
        cores=4,
        ram_gb=16,
        gpus=1,
        max_workers=1,
        max_pending=1,
        pending_minutes=30,
    ),
}
DEFAULT_POOL = "cpu"


def builtin_pool(name: str) -> NodePool:
    try:
        template = BUILTIN_POOLS[name]
    except KeyError as exc:
        raise ValueError(
            f"unknown pool {name!r}; built-in pools: {', '.join(sorted(BUILTIN_POOLS))} "
            "(or give its shape: NAME:cores=4,ram=16,max=8)"
        ) from exc
    return NodePool.from_dict(name, template.to_dict())


_INT_KEYS = {
    "cores": "cores",
    "ram": "ram_gb",
    "ram_gb": "ram_gb",
    "gpus": "gpus",
    "gpu": "gpus",
    "max": "max_workers",
    "max_workers": "max_workers",
    "min": "min_workers",
    "min_workers": "min_workers",
    "max_pending": "max_pending",
}
_BOOL = {"1": True, "true": True, "yes": True, "0": False, "false": False, "no": False}


def parse_pool_spec(spec: str) -> NodePool:
    """Parse ``--pool`` values.

    ``cpu-io`` (a built-in), ``cpu-io:max=16,image=specproc``
    (a built-in with overrides), or ``mypool:cores=4,ram=16,flexible`` (``max``
    defaults to ``auto``; give ``max=8`` for a ceiling)
    (a new pool starting from the ``cpu`` defaults). Extra keys:
    ``fixed``/``flexible``, ``res.<name>=<n>`` (custom resource),
    ``label.<k>=<v>``, ``pending=<minutes>``, ``image=<name or reference>``
    (``ray-worker``, ``improc``, ``specproc`` or ``registry/project/name:tag``).
    """
    spec = spec.strip()
    name, _, rest = spec.partition(":")
    name = name.strip()
    base = BUILTIN_POOLS.get(name) or BUILTIN_POOLS[DEFAULT_POOL]
    data = base.to_dict()
    data.pop("name")
    if name not in BUILTIN_POOLS and not rest:
        raise ValueError(
            f"unknown pool {name!r}; built-in pools: {', '.join(sorted(BUILTIN_POOLS))} "
            "(or give its shape: NAME:cores=4,ram=16,max=8)"
        )
    data["resources"] = dict(data["resources"])
    data["labels"] = dict(data["labels"])
    for item in filter(None, (part.strip() for part in rest.split(","))):
        key, eq, value = item.partition("=")
        key = key.strip()
        value = value.strip()
        if not eq:
            if key in {"fixed", "flexible"}:
                data["flexible"] = key == "flexible"
                continue
            raise ValueError(f"pool {name}: expected key=value, got {item!r}")
        if key.startswith("res."):
            data["resources"][key[4:]] = float(value)
        elif key.startswith("label."):
            data["labels"][key[6:]] = value
        elif key in {"flexible", "fixed"}:
            flag = _BOOL.get(value.lower())
            if flag is None:
                raise ValueError(f"pool {name}: {key} must be true or false")
            data["flexible"] = flag if key == "flexible" else not flag
        elif key == "image":
            data["image"] = value
        elif key in {"pending", "pending_minutes"}:
            data["pending_minutes"] = int(value)
        elif key in {"max", "max_workers"}:
            data["max_workers"] = _max_workers(value)
        elif key in _INT_KEYS:
            data[_INT_KEYS[key]] = int(value)
        else:
            raise ValueError(f"pool {name}: unknown key {key!r}")
    return NodePool.from_dict(name, data)


def default_pools() -> dict[str, NodePool]:
    return {DEFAULT_POOL: builtin_pool(DEFAULT_POOL)}

"""Typed node pools for a per-user Ray cluster on CANFAR.

A pool is one Ray node type: which image the workers run, whether Skaha gives
them fixed or flexible resources, what they advertise to Ray, and how many may
exist. Workloads that share a user's cluster are kept apart by pools, not by
separate clusters: cfhtcast on ``cpu-io`` (the ``ray-worker-improc`` image),
pensus on ``mem-xl``, and each pool's ``max_workers`` acts as its quota.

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

import re
from dataclasses import asdict, dataclass, field
from typing import Any

GiB = 1024**3
POOL_RESOURCE_UNITS = 1000
_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,15}$")
# Fractions of a worker's RAM given to Ray task heap and the object store; the
# rest is left for the raylet, agents and the OS.
HEAP_FRACTION = 0.65
OBJECT_STORE_FRACTION = 0.20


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


@dataclass
class NodePool:
    """A Ray worker node type backed by CANFAR headless sessions."""

    name: str
    image: str = "ray-worker"
    flexible: bool = True
    cores: int = 2
    ram_gb: int = 8
    gpus: int = 0
    min_workers: int = 0
    max_workers: int = 4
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
        pool = cls(name=name, **data)
        pool.validate()
        return pool


def _builtin(name: str, **kw: Any) -> NodePool:
    return NodePool(name=name, **kw)


# Starting points for `--pool <name>`. Flexible pools start in under a minute on
# a full platform; fixed ones get what they ask for but may wait hours.
BUILTIN_POOLS: dict[str, NodePool] = {
    # General CPU work.
    "cpu": _builtin("cpu", cores=2, ram_gb=8, max_workers=8),
    # Download-heavy fan-out (cfhtcast archive pulls): many small flexible pods.
    "cpu-io": _builtin("cpu-io", cores=4, ram_gb=16, max_workers=8, max_pending=4),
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

    ``cpu-io`` (a built-in), ``cpu-io:max=16,image=ray-worker-improc``
    (a built-in with overrides), or ``mypool:cores=4,ram=16,max=8,flexible``
    (a new pool starting from the ``cpu`` defaults). Extra keys:
    ``fixed``/``flexible``, ``res.<name>=<n>`` (custom resource),
    ``label.<k>=<v>``, ``pending=<minutes>``.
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
        elif key in _INT_KEYS:
            data[_INT_KEYS[key]] = int(value)
        else:
            raise ValueError(f"pool {name}: unknown key {key!r}")
    return NodePool.from_dict(name, data)


def default_pools() -> dict[str, NodePool]:
    return {DEFAULT_POOL: builtin_pool(DEFAULT_POOL)}

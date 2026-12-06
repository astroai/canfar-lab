"""Shared bits of the Ray demo: sizes, output folders, Ray connection, timing samples.

Every demo script runs small on a local Ray by default and full size on a
CANFAR Ray cluster with ``--canfar``. Outputs go under ``--root`` (default
``./runs``; on CANFAR use a folder under /arc, since the head and the
workers must see it).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import threading
import time
from pathlib import Path
from typing import Any


def parser(description: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=description)
    p.add_argument(
        "--canfar",
        action="store_true",
        help="full size, on the CANFAR Ray cluster this runs on (canfar lab run ...)",
    )
    p.add_argument("--root", type=Path, default=None, help="output folder (default ./runs)")
    p.add_argument("--n", type=int, default=None, help="override the number of units")
    p.add_argument("--tag", default="", help="suffix for this run's folder names")
    return p


def root_dir(args: argparse.Namespace) -> Path:
    root = args.root or Path("runs")
    if args.canfar and not str(root.resolve()).startswith("/arc/"):
        print(f"warning: {root} is not under /arc; workers may not see it")
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def connect(args: argparse.Namespace, **local: Any) -> Any:
    """``ray.init`` for this run: the cluster with --canfar, else a local Ray."""
    import ray

    if ray.is_initialized():
        return ray
    if args.canfar:
        # Inside `canfar lab run` (a Ray job) this joins the cluster.
        ray.init(address=os.environ.get("RAY_ADDRESS", "auto"), log_to_driver=False)
    else:
        os.environ.pop("RAY_ADDRESS", None)
        ray.init(address="local", include_dashboard=False, log_to_driver=False, **local)
    return ray


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, default=str))
    tmp.replace(path)


class NodeSampler:
    """Samples live nodes, worker CPUs and a caller's counters every few seconds."""

    def __init__(self, path: Path, every_s: float = 5.0, extra: Any = None) -> None:
        self.path, self.every_s, self.extra = path, every_s, extra
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def sample(self) -> dict[str, Any]:
        import ray

        nodes = [n for n in ray.nodes() if n.get("Alive")]
        cpus = sum(float((n.get("Resources") or {}).get("CPU", 0)) for n in nodes)
        row = {
            "t": round(time.time(), 3),
            "nodes": len(nodes),
            "workers": sum(1 for n in nodes if (n.get("Resources") or {}).get("CPU", 0)),
            "cpus": cpus,
        }
        if self.extra is not None:
            row.update(self.extra())
        with self.path.open("a") as fh:
            fh.write(json.dumps(row) + "\n")
        return row

    def _run(self) -> None:
        while not self._stop.is_set():
            with contextlib.suppress(Exception):  # a missed sample is fine
                self.sample()
            self._stop.wait(self.every_s)

    def __enter__(self) -> NodeSampler:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=10)
        with contextlib.suppress(Exception):
            self.sample()

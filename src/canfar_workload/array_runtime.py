"""Client side of ``canfar lab array --on ray|batch``: stage a run in its ledger dir.

The Ray driver and the batch replicas do not import the manifest loader or
anything else from canfar-lab: the client writes what they need next to the
ledger, so the cluster's heads, workers and batch images may carry another
canfar-lab version, or none.

- ``spec.json``: the manifest normalised to JSON (units, cmd, args, env,
  done_marker, retries, ``ray:`` and ``batch:`` blocks);
- ``_runtime/canfar_workload/``: copies of :mod:`array_ledger`,
  :mod:`array_ray` and :mod:`array_worker` (standard library only, plus Ray
  for the driver). A Ray job ships it as its working_dir; batch replicas run
  ``python3 -m canfar_workload.array_worker`` with ``PYTHONPATH`` on it.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import asdict
from pathlib import Path
from typing import Any

from canfar_workload.array_ledger import atomic_write_text
from canfar_workload.fanout import Manifest

RUNTIME_DIR = "_runtime"
_RUNTIME_MODULES = ("array_ledger.py", "array_ray.py", "array_worker.py")


def manifest_spec(manifest: Manifest) -> dict[str, Any]:
    """The manifest as the plain JSON the driver and the replicas read."""
    units: list[Any] = []
    for unit in manifest.units:
        if unit.args is None and not unit.env:
            units.append(unit.id)
        else:
            units.append({k: v for k, v in asdict(unit).items() if v not in (None, {})})
    return {
        "name": manifest.name,
        "image": manifest.image,
        "cmd": manifest.cmd,
        "args": manifest.args,
        "env": dict(manifest.env),
        "done_marker": manifest.done_marker,
        "retries": manifest.retries,
        "ray": dict(manifest.ray),
        "batch": dict(manifest.batch),
        "units": units,
    }


def stage(root: Path, manifest: Manifest) -> Path:
    """Write ``spec.json`` and the runtime copy under *root*; return the runtime dir."""
    root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(root / "spec.json", json.dumps(manifest_spec(manifest)))
    runtime = root / RUNTIME_DIR
    pkg = runtime / "canfar_workload"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        '"""canfar lab array runtime (copied by the client; standard library only)."""\n',
        encoding="utf-8",
    )
    here = Path(__file__).resolve().parent
    for name in _RUNTIME_MODULES:
        shutil.copyfile(here / name, pkg / name)
    return runtime


def write_plan(root: Path, run_id: str, units: list[str]) -> Path:
    """Freeze the units a batch will run, in order, so replicas agree on stripes."""
    path = root / f"plan-{run_id}.json"
    atomic_write_text(path, json.dumps({"run": run_id, "units": units}))
    return path

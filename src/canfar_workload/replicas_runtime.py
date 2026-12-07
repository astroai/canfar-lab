"""Client side of ``canfar lab run -n``: stage a run in its ledger dir.

The Ray driver does not import the manifest loader or anything else from
canfar-lab: the client writes what it needs next to the ledger, so the
cluster's head and workers may carry another canfar-lab version, or none.

- ``spec.json``: the run as JSON: ``replicas`` and a command
  (:func:`replicas_spec`), or a manifest's units, cmd, args, env,
  done_marker, retries and ``ray:`` block (:func:`manifest_spec`);
- ``_runtime/canfar_workload/``: copies of :mod:`replicas_ledger` and
  :mod:`replicas_ray` (standard library only, plus Ray). The Ray job ships it
  as its working_dir.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
from dataclasses import asdict
from pathlib import Path
from typing import Any

from canfar_workload.fanout import Manifest
from canfar_workload.replicas_ledger import atomic_write_text

RUNTIME_DIR = "_runtime"
_RUNTIME_MODULES = ("replicas_ledger.py", "replicas_ray.py")


def manifest_spec(manifest: Manifest) -> dict[str, Any]:
    """The manifest as the plain JSON the driver reads."""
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
        "units": units,
    }


# Programs that run the script named next: the run is named after the script.
_RUNNERS = {"python", "python3", "bash", "sh", "zsh", "pixi", "run", "uv", "env", "-m", "-u"}


def run_name(command: list[str], replicas: int, cwd: str | None) -> str:
    """A name for a ``--replicas`` run: the script's name and a short hash.

    The same command, replica count and folder give the same name, so running
    it again resumes; another command gets a run of its own.
    """
    base = "run"
    for word in command:
        prog = Path(word).name  # /usr/bin/python3.13 is a runner too
        if word == "-c":  # inline code (sh -c, python -c): name it after the runner
            break
        if prog in _RUNNERS or re.fullmatch(r"python[0-9.]*", prog):
            base = re.sub(r"[0-9.]+$", "", prog) if prog not in {"run", "-m", "-u"} else base
            continue
        if word.startswith("-") or "=" in word:
            continue
        base = Path(word).stem or base
        break
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", base).strip("-")[:32] or "run"
    key = json.dumps([command, int(replicas), cwd or ""])
    return f"{base}-{hashlib.sha1(key.encode()).hexdigest()[:6]}"  # noqa: S324 — a name


def replicas_spec(
    command: list[str],
    replicas: int,
    *,
    name: str,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    retries: int = 0,
    ray: dict[str, Any] | None = None,
    logs: bool = True,
) -> dict[str, Any]:
    """A run of *command* *replicas* times, like ``canfar create batch --replicas``.

    Each replica gets ``CANFAR_REPLICA_INDEX`` and ``CANFAR_REPLICA_COUNT``
    (see :func:`canfar_workload.replicas_ledger.unit_env`). *retries* is 0 as
    for a batch replica; tasks lost with a worker still run again.
    """
    if replicas < 1:
        raise ValueError("--replicas must be at least 1")
    if not command:
        raise ValueError("give the command to run, after the options")
    return {
        "name": name,
        "cmd": shlex.join(command),
        "args": None,
        "env": dict(env or {}),
        "cwd": cwd,
        "logs": logs,
        "retries": retries,
        "ray": {"retries": retries, **(ray or {})},
        "replicas": int(replicas),
    }


def stage(root: Path, run: Manifest | dict[str, Any]) -> Path:
    """Write ``spec.json`` and the runtime copy under *root*; return the runtime dir."""
    spec = run if isinstance(run, dict) else manifest_spec(run)
    root.mkdir(parents=True, exist_ok=True)
    atomic_write_text(root / "spec.json", json.dumps(spec))
    runtime = root / RUNTIME_DIR
    pkg = runtime / "canfar_workload"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text(
        '"""canfar lab run -n runtime (copied by the client; standard library only)."""\n',
        encoding="utf-8",
    )
    here = Path(__file__).resolve().parent
    for name in _RUNTIME_MODULES:
        shutil.copyfile(here / name, pkg / name)
    return runtime

"""``canfar lab array run --on batch``: one CANFAR batch session runs the units.

A batch is one session with 1 to 256 replicas (an Indexed Job). Each replica
gets ``CANFAR_REPLICA_INDEX`` and ``CANFAR_REPLICA_COUNT`` and runs
:mod:`canfar_workload.array_worker` on its stripe of the units that were not
done at launch. Replicas append to their own events files in the ledger on
/arc; this module only launches, watches and cancels the batch.

What batch does not do, and this follows from it:

- no per-replica retry: a replica runs once (``maxfail`` stops the whole batch
  when that fraction of replicas has failed). A failed *command* is retried
  inside the replica, up to the manifest's ``retries``;
- replicas are preemptible (batch runs at low priority): a preempted
  replica's running units are recorded ``lost``, and Kubernetes starts the
  index again when Kueue re-admits the batch;
- units left over after the batch ends (a failed or preempted replica) stay
  queued; ``array run --on batch`` again launches a new batch over them.

Needs a CANFAR client with batch sessions (opencadc/canfar#376) and a Skaha
that runs them (opencadc/science-platform#1261). :func:`batch_support` checks
both before anything is launched.
"""

from __future__ import annotations

import inspect
import json
import time
import typing
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from canfar_workload.array_ledger import EventLedger, atomic_write_text
from canfar_workload.array_runtime import RUNTIME_DIR, stage, write_plan
from canfar_workload.fanout import Manifest

SESSION_PREFIX = "ar-"
BATCH_FILE = "batch.json"
CLIENT_PR = "opencadc/canfar#376"
SERVER_PR = "opencadc/science-platform#1261"
CLIENT_INSTALL = "pip install 'canfar @ git+https://github.com/opencadc/canfar@feat/canfar-batch'"
TERMINAL = {"Completed", "Succeeded", "Failed", "Error"}


class BatchUnsupported(RuntimeError):
    """This client or this CANFAR cannot run batch sessions."""


def client_batch_support() -> str | None:
    """None when the installed ``canfar`` client can create batch sessions; else why not."""
    try:
        from canfar.models.types import Kind
        from canfar.sessions import Session
    except ImportError as exc:
        return f"the canfar client is not importable ({exc})"
    from importlib.metadata import PackageNotFoundError, version

    try:
        have = version("canfar")
    except PackageNotFoundError:
        have = "?"
    kinds = set(typing.get_args(Kind))
    if "batch" not in kinds or "maxfail" not in inspect.signature(Session.create).parameters:
        return (
            f"canfar {have} has no batch sessions; they come with {CLIENT_PR}. "
            f"Until it is released: {CLIENT_INSTALL}"
        )
    return None


def server_batch_support(session: Any, image: str) -> str | None:
    """None when Skaha takes ``type=batch``; else why not. Creates nothing.

    Sends a batch create with ``replicas=0``, which every Skaha refuses: one
    that runs batches answers with its JSON ``Status`` error about replicas,
    an older one with plain text about the session type. A server that
    unexpectedly accepts it gets the session deleted again.
    """
    import logging

    params = {"name": "ar-probe", "image": image, "type": "batch", "replicas": "0", "cmd": "true"}
    quiet = logging.getLogger("canfar")
    level = quiet.level
    quiet.setLevel(logging.CRITICAL)  # the expected 400 is not an error to show
    try:
        response = session.client.post(url="session", params=params)
    except Exception as exc:  # noqa: BLE001 — httpx raises on 4xx through the hook
        response = getattr(exc, "response", None)
        if response is None:
            return f"could not reach Skaha to check batch support: {exc}"
    finally:
        quiet.setLevel(level)
    status = int(getattr(response, "status_code", 0))
    if 200 <= status < 300:
        sid = response.text.strip()
        if sid:
            session.destroy(ids=sid, errors="ignore")
        return None
    ctype = str(response.headers.get("content-type", ""))
    text = (response.text or "").strip()
    if "json" in ctype or "replicas" in text.lower():
        return None
    first = text.splitlines()[0][:200] if text else f"HTTP {status}"
    return (
        f"this CANFAR does not run batch sessions yet (Skaha said: {first}). "
        f"Server support is {SERVER_PR}; until it is deployed use --on ray or --on sessions."
    )


def batch_support(session: Any | None = None, image: str | None = None) -> None:
    """Raise :class:`BatchUnsupported` with a clear message unless both sides support batch."""
    why = client_batch_support()
    if why:
        raise BatchUnsupported(why)
    if session is not None and image:
        why = server_batch_support(session, image)
        if why:
            raise BatchUnsupported(why)


@dataclass
class BatchRun:
    """A launched batch: what ``batch.json`` in the ledger records."""

    session_id: str
    name: str
    run: str
    replicas: int
    units: int
    launched_at: float

    def save(self, root: Path) -> None:
        atomic_write_text(root / BATCH_FILE, json.dumps(self.__dict__))

    @classmethod
    def load(cls, root: Path) -> BatchRun | None:
        try:
            return cls(**json.loads((root / BATCH_FILE).read_text(encoding="utf-8")))
        except (FileNotFoundError, ValueError, TypeError):
            return None


def replica_command(root: Path, plan: Path) -> tuple[str, str, dict[str, str]]:
    """``cmd``, ``args`` and ``env`` that make a replica run its stripe."""
    for part in (str(root), plan.name):
        if " " in part or "$" in part:
            raise ValueError(f"{part!r}: Skaha splits args on spaces and rejects '$'")
    args = f"-m canfar_workload.array_worker --ledger {root} --plan {plan.name}"
    env = {"PYTHONPATH": str(root / RUNTIME_DIR), "PYTHONNOUSERSITE": "1"}
    return "python3", args, env


def launch(
    manifest: Manifest,
    root: Path,
    *,
    session: Any,
    image: str,
    replicas: int | None = None,
) -> BatchRun:
    """Stage the run and create one batch session over the units not done yet."""
    stage(root, manifest)
    led = EventLedger(root).load([u.id for u in manifest.units])
    todo = led.pending([u.id for u in manifest.units])
    if not todo:
        raise ValueError("every unit is done or failed; nothing to launch (--retry-failed?)")
    want = int(replicas or manifest.batch.get("replicas") or 1)
    want = max(1, min(want, 256, len(todo)))
    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    plan = write_plan(root, run_id, todo)
    cmd, args, env = replica_command(root, plan)
    shape = manifest.shapes()[0]
    led.meta.update({"backend": "batch", "name": manifest.name, "total": len(manifest.units)})
    led.snapshot()
    name = f"{SESSION_PREFIX}{manifest.name}"
    maxfail = manifest.batch.get("maxfail")
    ids = session.create(
        name=name,
        image=image,
        cores=None if shape.flexible else shape.cores,
        ram=None if shape.flexible else shape.ram_gb,
        gpu=manifest.pool().gpus or None,
        kind="batch",
        cmd=cmd,
        args=args,
        env=env,  # the manifest's env is applied per unit by the replica
        replicas=want,
        maxfail=float(maxfail) if maxfail is not None else None,
    )
    if not ids:
        raise RuntimeError("Skaha returned no session id for the batch")
    run = BatchRun(
        session_id=str(ids[0]),
        name=name,
        run=run_id,
        replicas=want,
        units=len(todo),
        launched_at=time.time(),
    )
    run.save(root)
    return run


def batch_status(session: Any, run: BatchRun) -> dict[str, Any]:
    """Skaha's view of the batch: ``status`` and the ``replicas`` counters."""
    try:
        info = session.info(ids=run.session_id)
    except Exception as exc:  # noqa: BLE001
        return {"status": "Unknown", "error": str(exc)[:200]}
    row = info[0] if isinstance(info, list) and info else info
    if hasattr(row, "model_dump"):
        row = row.model_dump()
    if not isinstance(row, dict):
        return {"status": "Unknown"}
    phase = (row.get("status") or {}).get("phase") if isinstance(row.get("status"), dict) else None
    return {"status": phase or row.get("status") or "Unknown", "replicas": row.get("replicas")}


def cancel(session: Any, root: Path) -> str | None:
    """Flag the ledger cancelled and delete the batch session; return its id."""
    led = EventLedger(root)
    led.request_cancel()
    run = BatchRun.load(root)
    if run is None:
        return None
    session.destroy(ids=run.session_id, errors="ignore")
    return run.session_id

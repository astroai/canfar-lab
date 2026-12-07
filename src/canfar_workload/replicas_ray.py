"""Run a command's replicas, or a manifest's units, as Ray tasks.

A bounded window of tasks in flight, and a resumable ledger.

Two ways in:

- ``canfar lab run -n N CMD...`` (or ``--manifest FILE``):
  the client writes the run as ``<ledger>/spec.json`` and submits this
  module as a Ray job (``python -m canfar_workload.replicas_ray --ledger DIR``).
  The driver runs on the cluster's head, so it keeps going after your
  session closes; each replica (or manifest unit) runs as one Ray task, with
  the ``CANFAR_REPLICA_INDEX`` / ``CANFAR_REPLICA_COUNT`` a CANFAR batch
  replica gets.
- :func:`ray_map` from Python: any function over any list of unit ids,
  with the same ledger, retries and window::

      from canfar_workload.replicas_ray import ray_map

      def measure(unit: str) -> dict:
          ...
          return {"fwhm": 0.71}            # small JSON: kept in the ledger

      ray_map(measure, [f"ccd{i:02d}" for i in range(36)],
                ledger="/arc/projects/me/runs/seeing", num_cpus=1)

Semantics (both ways):

- At most ``max_in_flight`` tasks are submitted at once; the rest wait in
  the driver. Ray's autoscaler sees the submitted tasks' demand and adds
  workers up to the cluster's limit.
- A task whose command exits non-zero (or whose function raises) is a failed
  attempt: it runs again until ``retries`` is used up, then the unit is
  ``failed``.
- A task lost with its worker (node died, worker crashed, out of memory) is
  not the command's fault: it runs again from the ``lost_retries`` budget,
  counted apart from ``retries``. Ray's own ``max_retries`` is 0 so every
  loss is seen, logged and counted here.
- ``done_marker``: a unit whose marker exists is skipped (``skip`` event).
  A command that exits 0 without writing it is a failed attempt.
- ``max_fail`` (``--maxfail``), a fraction from 0 to 1 as for a CANFAR
  batch: the run stops once that share of its units has failed (0: the
  first failure; unset or 1: every unit runs).
- Re-running with the same ledger resumes: done units are skipped, units
  that were in flight when a driver died run again.

This module and :mod:`canfar_workload.replicas_ledger` use only the standard
library and Ray, so they run on workers and heads that do not have this
canfar-lab version installed (the client ships them; see
:mod:`canfar_workload.replicas_runtime`).
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import os
import socket
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # the shipped runtime copy is imported as canfar_workload.* too
    from canfar_workload.replicas_ledger import (
        EventLedger,
        load_spec,
        run_command,
        spec_units,
        unit_argv,
        unit_env,
        unit_log,
        unit_marker,
    )
except ImportError:  # pragma: no cover - flat copy
    from replicas_ledger import (  # type: ignore[no-redef]
        EventLedger,
        load_spec,
        run_command,
        spec_units,
        unit_argv,
        unit_env,
        unit_log,
        unit_marker,
    )

DRIVER_FILE = "driver.json"
# A driver heartbeat older than this is a dead driver.
DRIVER_STALE_S = 180.0
# Results larger than this (as JSON) are not stored in the ledger.
MAX_RESULT_BYTES = 4096

# Exceptions that mean "the worker went away", not "the code failed".
# Not RaySystemError: a worker that cannot import the function (a module only
# the driver has) raises it, and running it again would fail the same way.
_LOST_NAMES = {
    "WorkerCrashedError",
    "NodeDiedError",
    "LocalRayletDiedError",
    "ObjectLostError",
    "ObjectFetchTimedOutError",
    "OwnerDiedError",
    "ObjectReconstructionFailedError",
    "ObjectReconstructionFailedMaxAttemptsExceededError",
    "ObjectReconstructionFailedLineageEvictedError",
    "ReferenceCountingAssertionError",
    "OutOfMemoryError",
    "TaskUnschedulableError",
    "ActorDiedError",
}


@dataclass
class RayMapOptions:
    """Knobs for :func:`ray_map`; a manifest's ``ray:`` block sets the same names."""

    max_in_flight: int = 1000
    num_cpus: float = 1.0
    memory_gb: float | None = None
    num_gpus: float = 0.0
    resources: dict[str, float] = field(default_factory=dict)
    retries: int = 1
    lost_retries: int = 3
    max_fail: float | None = None
    timeout_s: float | None = None
    snapshot_every_s: float = 30.0
    metrics_every_s: float = 5.0
    # How many finished tasks to collect per ray.wait before writing events.
    batch: int = 256

    @classmethod
    def from_spec(cls, spec: dict[str, Any]) -> RayMapOptions:
        ray_block = dict(spec.get("ray") or {})
        known = set(cls.__dataclass_fields__)
        unknown = set(ray_block) - known
        if unknown:
            raise ValueError(f"unknown keys in ray: {sorted(unknown)}")
        ray_block.setdefault("retries", int(spec.get("retries", 1)))
        return cls(**ray_block)


def is_lost(exc: BaseException) -> bool:
    """True for errors that come from a dead worker or node, not from the task."""
    return any(klass.__name__ in _LOST_NAMES for klass in type(exc).__mro__)


def _node() -> str:
    try:
        import ray

        return str(ray.get_runtime_context().get_node_id())[:12]
    except Exception:  # noqa: BLE001
        return socket.gethostname()


def _command_task(
    argv: list[str],
    env: dict[str, str],
    timeout: float | None,
    cwd: str | None = None,
    log: str | None = None,
) -> dict[str, Any]:
    out = run_command(argv, env, timeout, cwd=cwd, log=log)
    out["n"] = _node()
    return out


def _function_task(fn: Callable[[Any], Any], payload: Any) -> dict[str, Any]:
    t0 = time.time()
    value = fn(payload)
    return {"rc": 0, "t0": t0, "t1": time.time(), "n": _node(), "value": value}


def _small(value: Any) -> Any:
    if value is None:
        return None
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        return None
    return json.loads(text) if len(text) <= MAX_RESULT_BYTES else None


class DriverBusy(RuntimeError):
    """Another live driver is writing this ledger."""


def _claim_driver(ledger: EventLedger, job_id: str | None) -> dict[str, Any]:
    """Refuse when another driver's heartbeat is fresh; then write ours."""
    path = ledger.root / DRIVER_FILE
    with contextlib.suppress(FileNotFoundError, ValueError):
        other = json.loads(path.read_text(encoding="utf-8"))
        mine = (other.get("host"), other.get("pid")) == (socket.gethostname(), os.getpid())
        fresh = time.time() - float(other.get("ts") or 0) < DRIVER_STALE_S
        if fresh and not mine and not other.get("ended"):
            raise DriverBusy(
                f"another driver is running this ledger ({other.get('host')} pid "
                f"{other.get('pid')}, job {other.get('job') or '-'}); "
                f"cancel it or wait {int(DRIVER_STALE_S)}s after it stopped"
            )
    me = {"host": socket.gethostname(), "pid": os.getpid(), "job": job_id, "ts": time.time()}
    _write_driver(ledger, me)
    return me


def _write_driver(ledger: EventLedger, me: dict[str, Any]) -> None:
    try:
        from canfar_workload.replicas_ledger import atomic_write_text
    except ImportError:  # pragma: no cover
        from replicas_ledger import atomic_write_text  # type: ignore[no-redef]
    me["ts"] = time.time()
    atomic_write_text(ledger.root / DRIVER_FILE, json.dumps(me))


@dataclass
class _Flight:
    uid: str
    attempt: int
    lost: int
    submitted: float


def ray_map(
    fn: Callable[[Any], Any] | None,
    units: Iterable[Any],
    *,
    ledger: str | Path,
    options: RayMapOptions | None = None,
    payload: Callable[[str], Any] | None = None,
    done: Callable[[str], bool] | None = None,
    on_progress: Callable[[dict[str, int]], None] | None = None,
    spec: dict[str, Any] | None = None,
    job_id: str | None = None,
    **opts: Any,
) -> dict[str, int]:
    """Run ``fn(payload(unit))`` for every unit as a Ray task; return state counts.

    *units* are unit ids (strings, unique) in the order to run them. *fn*
    gets ``payload(unit)`` (the unit id when *payload* is None) and may
    return a small JSON-able value, stored in the ledger
    (:func:`results`). *done(unit)* True skips a unit. Keyword *opts* set
    :class:`RayMapOptions` fields (``max_in_flight=200, num_cpus=2``...).

    Connects with ``ray.init()`` when Ray is not initialised yet (inside a
    Ray job that is the cluster; elsewhere ``RAY_ADDRESS`` or a local Ray).
    Raises :class:`DriverBusy` if another driver is using the ledger.
    """
    import ray

    options = options or RayMapOptions()
    for key, value in opts.items():
        if key not in RayMapOptions.__dataclass_fields__:
            raise TypeError(f"ray_map() got an unexpected option {key!r}")
        setattr(options, key, value)
    if not ray.is_initialized():
        ray.init(log_to_driver=False)
    # Ship this module by value: workers need not have canfar-lab installed.
    with contextlib.suppress(Exception):
        ray.cloudpickle.register_pickle_by_value(sys.modules[__name__])

    order = [str(u) for u in units]
    if len(set(order)) != len(order):
        raise ValueError("unit ids must be unique")
    led = EventLedger(Path(ledger)).load(order, only=True)
    by_id = {u["id"]: u for u in spec_units(spec)} if spec else {}
    led.meta.update(
        {
            "backend": "ray",
            "name": (spec or {}).get("name") or led.meta.get("name") or Path(ledger).name,
            "total": len(order),
            "started_at": led.meta.get("started_at") or round(time.time(), 3),
            "max_in_flight": options.max_in_flight,
        }
    )
    for key in ("finished_at", "stopped", "cancelled"):  # the last driver's ending
        led.meta.pop(key, None)
    me = _claim_driver(led, job_id)
    led.open_writer("driver")
    led.write("", "run", job=job_id)  # an unparsed marker of each driver start
    # A cancel sent after this run was submitted (while its job waited) stands.
    led.clear_cancel(before=_submitted_at(led.root, job_id))
    for uid in order:
        rec = led.units[uid]
        if rec.status == "running":  # in flight when the last driver died
            led.write(uid, "cancel", a=max(rec.attempts - 1, 0), flush=False)
    led.flush()
    led.snapshot()

    if fn is None:
        if spec is None:
            raise ValueError("ray_map needs fn, or spec for command units")
        remote = ray.remote(_command_task)
    else:
        remote = ray.remote(_function_task)
        fn_ref = ray.put(fn)
    task_opts: dict[str, Any] = {
        "num_cpus": options.num_cpus,
        "max_retries": 0,
        "retry_exceptions": False,
    }
    if options.memory_gb:
        task_opts["memory"] = int(options.memory_gb * 1024**3)
    if options.num_gpus:
        task_opts["num_gpus"] = options.num_gpus
    if options.resources:
        task_opts["resources"] = dict(options.resources)
    remote = remote.options(**task_opts)

    queue: collections.deque[str] = collections.deque(led.pending(order))
    flights: dict[Any, _Flight] = {}
    last_snap = last_metric = last_beat = time.time()

    def marker_done(uid: str) -> bool:
        if done is not None and done(uid):
            return True
        if spec is not None:
            marker = unit_marker(spec, by_id.get(uid, {"id": uid}))
            return marker is not None and marker.exists()
        return False

    def submit(uid: str) -> None:
        rec = led.units[uid]
        attempt = rec.attempts + 1
        if fn is None:
            unit = by_id.get(uid, {"id": uid})
            log = str(unit_log(led.root, uid)) if spec.get("logs", True) else None
            ref = remote.remote(
                unit_argv(spec, unit), unit_env(spec, unit), options.timeout_s, spec.get("cwd"), log
            )
        else:
            ref = remote.remote(fn_ref, payload(uid) if payload else uid)
        flights[ref] = _Flight(uid, attempt, rec.lost, time.time())
        led.write(uid, "start", a=attempt, flush=False)

    def settle(ref: Any) -> None:
        fl = flights.pop(ref)
        now = time.time()
        try:
            out = ray.get(ref)
        except Exception as exc:  # noqa: BLE001 — classified below
            if type(exc).__name__ == "TaskCancelledError":
                return
            text = f"{type(exc).__name__}: {_short_error(exc)}"
            if is_lost(exc):
                lost = fl.lost + 1
                if lost > options.lost_retries:
                    led.write(fl.uid, "failed", l=lost, x=f"lost {lost}x: {text}", flush=False)
                else:
                    # A lost attempt does not use up the command's retries.
                    led.write(fl.uid, "lost", a=fl.attempt - 1, l=lost, x=text, n=None, flush=False)
                    queue.appendleft(fl.uid)
                return
            out = {"rc": 1, "tail": _short_error(exc), "t0": now, "t1": now}
        timing = {
            "d": round(float(out.get("t1", now)) - float(out.get("t0", now)), 3),
            "q": round(now - fl.submitted, 3),
            "w": round(float(out.get("t0", now)) - fl.submitted, 3),
            "n": out.get("n"),
        }
        rc = int(out.get("rc") or 0)
        if rc == 0 and spec is not None:
            marker = unit_marker(spec, by_id.get(fl.uid, {"id": fl.uid}))
            if marker is not None and not marker.exists():
                rc, out["tail"] = 2, f"exited 0 but wrote no done marker {marker}"
        if rc == 0:
            led.write(fl.uid, "done", r=_small(out.get("value")), flush=False, **timing)
        elif fl.attempt > options.retries:
            led.write(fl.uid, "failed", x=f"rc {rc}: {out.get('tail')}", flush=False, **timing)
        else:
            led.write(fl.uid, "fail", x=f"rc {rc}: {out.get('tail')}", flush=False, **timing)
            queue.append(fl.uid)

    def too_many_failed() -> bool:
        if options.max_fail is None or options.max_fail >= 1:
            return False
        failed = led.counts().get("failed", 0)
        return failed > 0 and failed >= options.max_fail * len(order)

    cancelled = False
    stopped: str | None = None
    try:
        while queue or flights:
            if not stopped and too_many_failed():
                failed = led.counts().get("failed", 0)
                stopped = f"maxfail {options.max_fail:g}: {failed} of {len(order)} failed"
            if led.cancel_requested() or stopped:
                cancelled = not stopped
                for ref, fl in list(flights.items()):
                    with contextlib.suppress(Exception):
                        ray.cancel(ref, force=True)
                    led.write(fl.uid, "cancel", a=fl.attempt - 1, flush=False)
                flights.clear()
                break
            while queue and len(flights) < options.max_in_flight:
                uid = queue.popleft()
                if led.units[uid].status in {"done", "failed"}:
                    continue
                if marker_done(uid):
                    led.write(uid, "skip", flush=False)
                    continue
                submit(uid)
            if flights:
                refs = list(flights)
                ready, _ = ray.wait(refs, num_returns=1, timeout=1.0, fetch_local=False)
                if ready:
                    more, _ = ray.wait(refs, num_returns=min(len(refs), options.batch), timeout=0)
                    for ref in set(ready) | set(more):
                        settle(ref)
            led.flush()
            now = time.time()
            if now - last_metric >= options.metrics_every_s:
                last_metric = now
                _sample(led, ray, len(flights), len(queue))
                if on_progress:
                    on_progress(led.counts())
            if now - last_beat >= 30:
                last_beat = now
                _write_driver(led, me)
            if now - last_snap >= options.snapshot_every_s:
                last_snap = now
                led.snapshot()
    finally:
        led.flush()
        _sample(led, ray, len(flights), len(queue))
        led.meta["finished_at"] = None if (queue or flights) else round(time.time(), 3)
        led.meta["cancelled"] = cancelled
        led.meta["stopped"] = stopped
        led.snapshot()
        led.close()
        me["ended"] = time.time()
        _write_driver(led, me)
    counts = led.counts()
    if on_progress:
        on_progress(counts)
    return counts


def _submitted_at(root: Path, job_id: str | None) -> float:
    """When the CLI submitted *job_id* (``ray-job.json``); else now."""
    try:
        info = json.loads((root / "ray-job.json").read_text(encoding="utf-8"))
        if job_id and info.get("job") == job_id:
            return float(info["t"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return time.time()


def _short_error(exc: BaseException) -> str:
    lines = [ln.strip() for ln in str(exc).strip().splitlines() if ln.strip()]
    return (lines[-1] if lines else type(exc).__name__)[-500:]


def _sample(led: EventLedger, ray: Any, in_flight: int, queued: int) -> None:
    try:
        nodes = [n for n in ray.nodes() if n.get("Alive")]
        cpus = sum(float((n.get("Resources") or {}).get("CPU", 0)) for n in nodes)
    except Exception:  # noqa: BLE001
        nodes, cpus = [], 0.0
    counts = led.counts()
    led.metric(
        nodes=len(nodes),
        workers=sum(1 for n in nodes if float((n.get("Resources") or {}).get("CPU", 0)) > 0),
        cpus=cpus,
        in_flight=in_flight,
        queued=queued,
        done=counts.get("done", 0),
        failed=counts.get("failed", 0),
    )


def results(ledger: str | Path) -> dict[str, Any]:
    """Each done unit's stored result (what the function returned), by unit id."""
    led = EventLedger(Path(ledger)).load()
    return {uid: rec.result for uid, rec in led.units.items() if rec.status == "done"}


def run_spec(ledger: str | Path, *, job_id: str | None = None) -> dict[str, int]:
    """Run the command units of ``<ledger>/spec.json`` (the Ray job's entry point)."""
    root = Path(ledger)
    spec = load_spec(root)
    options = RayMapOptions.from_spec(spec)
    units = [u["id"] for u in spec_units(spec)]
    return ray_map(None, units, ledger=root, options=options, spec=spec, job_id=job_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="canfar lab run -n: the Ray driver")
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--job-id", default=None, help="this driver's Ray job submission id")
    ns = parser.parse_args(argv)
    job_id = ns.job_id or os.environ.get("RAY_JOB_SUBMISSION_ID")

    def progress(counts: dict[str, int]) -> None:
        print(time.strftime("%H:%M:%S"), json.dumps(counts, sort_keys=True), flush=True)

    try:
        root = Path(ns.ledger)
        spec = load_spec(root)
        options = RayMapOptions.from_spec(spec)
        units = [u["id"] for u in spec_units(spec)]
        counts = ray_map(
            None,
            units,
            ledger=root,
            options=options,
            spec=spec,
            job_id=job_id,
            on_progress=progress,
        )
    except DriverBusy as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 3
    led = EventLedger(Path(ns.ledger)).load()
    if led.meta.get("cancelled"):
        print("cancelled; run again to resume", file=sys.stderr)
        return 1
    if led.meta.get("stopped"):
        print(f"stopped: {led.meta['stopped']}", file=sys.stderr)
        return 1
    if counts.get("failed"):
        print(f"{counts['failed']} unit(s) failed", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""``canfar lab array``: one manifest of independent units, three backends.

``--on sessions`` (default) is one headless session per unit
(:mod:`canfar_workload.fanout`); ``--on ray`` is one Ray task per unit on your
cluster (:mod:`canfar_workload.array_ray`); ``--on batch`` is one CANFAR batch
session whose replicas share the units (:mod:`canfar_workload.array_batch`).
``canfar lab fanout`` is the old name of ``array --on sessions``: a hidden
alias for one release.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Annotated, Any

import typer


def _cli() -> Any:
    """canfar_workload.cli, imported at call time (it mounts this module's apps)."""
    from . import cli

    return cli


array_app = typer.Typer(
    name="array",
    help=(
        "Run a manifest of independent units: --on sessions (one headless "
        "session each), --on ray (Ray tasks on your cluster) or --on batch "
        "(one CANFAR batch session). Resumable ledger on /arc."
    ),
    no_args_is_help=True,
    add_completion=False,
)
fanout_app = typer.Typer(
    name="fanout",
    help="Old name of `canfar lab array` (--on sessions). Removed in the next release.",
    no_args_is_help=True,
    add_completion=False,
)

FANOUT_NOTICE = (
    "note: `canfar lab fanout` is now `canfar lab array` (--on sessions is the "
    "default); `fanout` will be removed in the next release."
)


@fanout_app.callback()
def _fanout_notice() -> None:
    print(FANOUT_NOTICE, file=sys.stderr)


OnOpt = Annotated[
    str,
    typer.Option(
        "--on",
        help="sessions (one headless session per unit), ray (Ray tasks) or batch.",
    ),
]
LedgerOpt = Annotated[
    Path | None,
    typer.Option(
        "--ledger",
        help="Ledger dir (default ~/.canfar/lab/array/<name>, <name>-ray, <name>-batch).",
    ),
]


def _fail(msg: str, code: int = 2) -> typer.Exit:
    print(f"Error: {msg}", file=sys.stderr)
    return typer.Exit(code)


def _load(manifest_path: Path, on: str) -> Any:
    from .fanout import BACKENDS, load_manifest

    if on not in BACKENDS:
        raise _fail(f"--on {on}: choose one of {', '.join(BACKENDS)}")
    try:
        return load_manifest(manifest_path, on)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _fail(str(exc)) from exc


def _root(manifest: Any, ledger: Path | None, on: str) -> Path:
    from .fanout import default_ledger_dir

    return (ledger or default_ledger_dir(manifest.name, on)).expanduser().resolve()


def _guess_on(manifest_path: Path, ledger: Path | None, on: str | None) -> str:
    """The backend of an existing run: --on, the ledger's own record, or the one that exists."""
    if on:
        return on
    if ledger is not None:
        return _ledger_backend(ledger) or "sessions"
    from .fanout import default_ledger_dir

    name = _manifest_name(manifest_path)
    found = [
        b for b in ("sessions", "ray", "batch") if _ledger_backend(default_ledger_dir(name, b))
    ]
    if len(found) > 1:
        raise _fail(f"runs of {name} exist for {', '.join(found)}: pass --on")
    return found[0] if found else "sessions"


def _ledger_backend(root: Path) -> str | None:
    """Which backend wrote the ledger at *root*; None when there is none."""
    if (root / "ledger.json").exists():
        return "sessions"
    try:
        meta = json.loads((root / "snapshot.json").read_text(encoding="utf-8"))["meta"]
        if meta.get("backend"):
            return str(meta["backend"])
    except (OSError, ValueError, KeyError):
        pass
    if (root / "batch.json").exists() or any(root.glob("events-r*.jsonl")):
        return "batch"
    if (root / "spec.json").exists() or (root / "events-driver.jsonl").exists():
        return "ray"
    return None


def _manifest_name(path: Path) -> str:
    import yaml

    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, ValueError) as exc:
        raise _fail(f"{path}: {exc}") from exc
    return str((data.get("name") if isinstance(data, dict) else None) or path.stem.lower())


def _resolve(
    manifest_path: Path | None, ledger: Path | None, on: str | None
) -> tuple[Any, Path, str]:
    """(manifest or None, ledger root, backend) for status and cancel."""
    if manifest_path is None:
        if ledger is None:
            raise _fail("give the manifest, or --ledger DIR")
        root = ledger.expanduser().resolve()
        found = on or _ledger_backend(root)
        if found is None:
            raise _fail(f"{root}: no array ledger there")
        if found == "sessions":
            raise _fail("a sessions ledger needs its manifest too")
        return None, root, found
    on = _guess_on(manifest_path, ledger, on)
    manifest = _load(manifest_path, on)
    return manifest, _root(manifest, ledger, on), on


def _line(counts: dict[str, int], total: int, extra: str = "") -> str:
    order = ("done", "running", "queued", "failed")
    parts = [f"{k} {counts.get(k, 0)}" for k in order]
    return f"{time.strftime('%H:%M:%S')}  " + "  ".join(parts) + f"  of {total}{extra}"


# -- run ------------------------------------------------------------------------------


@array_app.command("run")
def array_cmd_run(
    ctx: typer.Context,
    manifest_path: Annotated[Path, typer.Argument(help="Manifest YAML/JSON (units, cmd, args).")],
    on: OnOpt = "sessions",
    ledger: LedgerOpt = None,
    max_active: Annotated[
        int | None,
        typer.Option("--max-active", min=1, help="sessions: units at once (manifest max_active)."),
    ] = None,
    max_in_flight: Annotated[
        int | None,
        typer.Option("--max-in-flight", min=1, help="ray: tasks submitted at once."),
    ] = None,
    replicas: Annotated[
        int | None,
        typer.Option(
            "--replicas", min=1, max=256, help="batch: replicas (manifest batch.replicas)."
        ),
    ] = None,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Run failed units again (fresh retries).")
    ] = False,
    local: Annotated[
        bool,
        typer.Option("--local", help="ray: run the driver here (ray.init()), not as a Ray job."),
    ] = False,
    detach: Annotated[
        bool, typer.Option("--detach", help="ray/batch: launch, print how to follow, exit.")
    ] = False,
    address: Annotated[
        str | None, typer.Option("--address", help="ray: Jobs/Dashboard URL (default: discover).")
    ] = None,
    once: Annotated[
        bool, typer.Option("--once", help="sessions: one supervisor step, then exit.")
    ] = False,
    poll: Annotated[float | None, typer.Option("--poll", help="Seconds between updates.")] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print what would run; launch nothing.")
    ] = False,
) -> None:
    """Run every unit of the manifest and follow it until all are done or failed.

    Safe to stop and run again with the same ledger: done units are skipped.
    --on ray submits the driver as a Ray job, so it keeps running after this
    command (or your session) exits; Ctrl-C only stops following it.
    """
    manifest = _load(manifest_path, on)
    root = _root(manifest, ledger, on)
    if max_active:
        manifest.max_active = max_active
    if max_in_flight:
        manifest.ray["max_in_flight"] = max_in_flight
    if replicas:
        manifest.batch["replicas"] = replicas
    if dry_run or _cli()._root_opts(ctx).dry_run:
        _print_plan(manifest, root, on)
        return
    if on == "sessions":
        _run_sessions(manifest, root, once=once, poll=poll or 30.0, retry_failed=retry_failed)
    elif on == "ray":
        _run_ray(
            manifest,
            root,
            local=local,
            detach=detach,
            address=address,
            poll=poll or 10.0,
            retry_failed=retry_failed,
        )
    else:
        _run_batch(manifest, root, detach=detach, poll=poll or 30.0, retry_failed=retry_failed)


def _print_plan(manifest: Any, root: Path, on: str) -> None:
    from .array_ledger import EventLedger, unit_argv
    from .array_runtime import manifest_spec
    from .fanout import Ledger, session_name

    ids = [u.id for u in manifest.units]
    if on == "sessions":
        led = Ledger(root).load()
        shape = manifest.shapes()[0].describe()
        for unit in manifest.units:
            st = led.units.get(unit.id)
            if st and st.status == "done":
                continue
            print(
                f"{session_name(manifest.name, unit.id, 1)}  {shape}  "
                f"{manifest.cmd or ''} {manifest.unit_args(unit) or ''}".rstrip()
            )
        return
    todo = EventLedger(root).load(ids).pending(ids)
    spec = manifest_spec(manifest)
    units = {u.id: u for u in manifest.units}
    print(f"array {manifest.name} --on {on}: {len(todo)} of {len(ids)} units to run, ledger {root}")
    for uid in todo[:20]:
        unit = units[uid]
        raw = {"id": uid, "args": unit.args, "env": unit.env}
        print(f"  {uid}: {' '.join(unit_argv(spec, raw))}")
    if len(todo) > 20:
        print(f"  ... {len(todo) - 20} more")


def _run_sessions(
    manifest: Any, root: Path, *, once: bool, poll: float, retry_failed: bool
) -> None:
    from .fanout import FanoutBusy, Ledger, SupervisorLease

    lease = SupervisorLease(root, stale_after_s=max(300.0, 5 * poll))
    try:
        lease.acquire()
        led = Ledger(root).load()
        if retry_failed:
            n = 0
            for st in led.units.values():
                if st.status == "failed":
                    st.status, st.attempts, st.refused, st.last_error = "queued", 0, 0, None
                    n += 1
            if n:
                led.save()
                print(f"requeued {n} failed unit(s)")
        _cli()._fanout_supervise(manifest, led, lease, once=once, poll=poll)
    except FanoutBusy as exc:
        raise _fail(str(exc), 1) from exc
    finally:
        lease.release()


def _driver_alive(root: Path) -> dict[str, Any] | None:
    from .array_ray import DRIVER_FILE, DRIVER_STALE_S

    try:
        info = json.loads((root / DRIVER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if info.get("ended") or time.time() - float(info.get("ts") or 0) > DRIVER_STALE_S:
        return None
    return info


def _requeue(root: Path, ids: list[str]) -> None:
    from .array_ledger import EventLedger

    n = EventLedger(root).load(ids).requeue_failed()
    if n:
        print(f"requeued {n} failed unit(s)")


def _run_ray(
    manifest: Any,
    root: Path,
    *,
    local: bool,
    detach: bool,
    address: str | None,
    poll: float,
    retry_failed: bool,
) -> None:
    from .array_ray import DriverBusy
    from .array_runtime import RUNTIME_DIR, stage

    ids = [u.id for u in manifest.units]
    busy = _driver_alive(root)
    if busy:
        raise _fail(
            f"a driver is already running this ledger (job {busy.get('job') or '-'} on "
            f"{busy.get('host')}); follow it with `canfar lab array status`, or cancel it",
            1,
        )
    stage(root, manifest)
    if retry_failed:
        _requeue(root, ids)
    total = len(ids)
    if local:
        from .array_ledger import load_spec
        from .array_ray import RayArrayOptions, ray_array

        spec = load_spec(root)
        print(f"array {manifest.name} --on ray (local driver): {total} units, ledger {root}")
        try:
            counts = ray_array(
                None,
                ids,
                ledger=root,
                options=RayArrayOptions.from_spec(spec),
                spec=spec,
                on_progress=lambda c: print(_line(c, total), flush=True),
            )
        except DriverBusy as exc:
            raise _fail(str(exc), 1) from exc
        _finish(counts, root)
        return
    if not str(root).startswith("/arc/"):
        print(
            f"warning: ledger {root} is not under /arc; the driver runs on the cluster's "
            "head and must see the same path (pass --ledger /arc/...).",
            file=sys.stderr,
        )
    from .executor import RayExecutor

    try:
        ex = RayExecutor(address=address)
    except Exception as exc:  # noqa: BLE001 — actionable message from the executor
        raise _fail(str(exc), 1) from exc
    job_id = f"array-{manifest.name}-{time.strftime('%Y%m%d-%H%M%S')}"
    ex.submit_raw(
        entrypoint=f"python -m canfar_workload.array_ray --ledger {root} --job-id {job_id}",
        submission_id=job_id,
        runtime_env={
            "working_dir": str(root / RUNTIME_DIR),
            "env_vars": {"PYTHONNOUSERSITE": "1"},
        },
        entrypoint_num_cpus=0,
        metadata={"canfar_array": manifest.name, "ledger": str(root)},
    )
    (root / "ray-job.json").write_text(json.dumps({"job": job_id, "t": time.time()}))
    print(f"array {manifest.name} --on ray: {total} units, Ray job {job_id}, ledger {root}")
    if detach:
        print(f"follow: canfar lab array status MANIFEST --on ray --ledger {root} --watch")
        return
    _follow_ray(ex, job_id, root, ids, poll)


def _follow_ray(ex: Any, job_id: str, root: Path, ids: list[str], poll: float) -> None:
    from .array_ledger import EventLedger

    led = EventLedger(root).load(ids)
    total = len(ids)
    try:
        while True:
            status = ex.status(job_id)
            led.refresh()
            print(_line(led.counts(), total, f"  (job {status.value})"), flush=True)
            if status.terminal:
                break
            time.sleep(poll)
    except KeyboardInterrupt:
        print(
            f"\nstopped following; the driver keeps running (Ray job {job_id}). "
            "`canfar lab array status` to look, `canfar lab array cancel` to stop.",
            file=sys.stderr,
        )
        return
    led = EventLedger(root).load(ids)
    if status.value != "succeeded" and not led.meta.get("finished_at"):
        tail = "\n".join(ex.logs(job_id).strip().splitlines()[-15:])
        print(f"Ray job {job_id} ended {status.value}:\n{tail}", file=sys.stderr)
    _finish(led.counts(), root)


def _finish(counts: dict[str, int], root: Path) -> None:
    if counts.get("failed"):
        print(
            f"{counts['failed']} unit(s) failed; `canfar lab array status` lists them, "
            "--retry-failed runs them again",
            file=sys.stderr,
        )
        raise typer.Exit(1)
    if counts.get("queued") or counts.get("running"):
        print("stopped before every unit ran; run again to resume", file=sys.stderr)
        raise typer.Exit(1)


def _run_batch(manifest: Any, root: Path, *, detach: bool, poll: float, retry_failed: bool) -> None:
    from . import array_batch
    from .canfar_ops import CanfarOps
    from .cluster_config import expand_image

    image = expand_image(manifest.image)
    ops = CanfarOps()
    session = ops._fresh_session()
    try:
        array_batch.batch_support(session, image)
    except array_batch.BatchUnsupported as exc:
        raise _fail(str(exc), 1) from exc
    previous = array_batch.BatchRun.load(root)
    if previous is not None:
        state = array_batch.batch_status(session, previous)
        if state["status"] not in array_batch.TERMINAL | {"Unknown"}:
            raise _fail(
                f"batch {previous.session_id} of this ledger is still {state['status']}; "
                "follow it with `canfar lab array status --on batch` or cancel it",
                1,
            )
    ids = [u.id for u in manifest.units]
    if retry_failed:
        _requeue(root, ids)
    from .array_ledger import EventLedger

    EventLedger(root).clear_cancel()
    try:
        run = array_batch.launch(manifest, root, session=session, image=image)
    except ValueError as exc:
        raise _fail(str(exc), 1) from exc
    print(
        f"array {manifest.name} --on batch: {run.units} units on {run.replicas} replica(s), "
        f"session {run.session_id}, image {image}, ledger {root}"
    )
    if detach:
        return
    _follow_batch(session, run, root, ids, poll)


def _follow_batch(session: Any, run: Any, root: Path, ids: list[str], poll: float) -> None:
    from . import array_batch
    from .array_ledger import EventLedger

    led = EventLedger(root).load(ids)
    try:
        while True:
            state = array_batch.batch_status(session, run)
            led.refresh()
            reps = state.get("replicas") or {}
            extra = f"  (batch {state['status']}"
            if reps:
                extra += f", replicas active {reps.get('active', 0)} ok {reps.get('succeeded', 0)}"
                extra += f" failed {reps.get('failed', 0)}"
            print(_line(led.counts(), len(ids), extra + ")"), flush=True)
            if state["status"] in array_batch.TERMINAL:
                break
            time.sleep(poll)
    except KeyboardInterrupt:
        print("\nstopped following; the batch keeps running.", file=sys.stderr)
        return
    led = EventLedger(root).load(ids)
    led.snapshot()
    _finish(led.counts(), root)


# -- status / cancel / worker ---------------------------------------------------------


@array_app.command("status")
def array_cmd_status(
    ctx: typer.Context,
    manifest_path: Annotated[
        Path | None,
        typer.Argument(help="The manifest the run used (or give --ledger alone)."),
    ] = None,
    on: Annotated[
        str | None, typer.Option("--on", help="Which run (default: the one that exists).")
    ] = None,
    ledger: LedgerOpt = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    watch: Annotated[
        bool, typer.Option("--watch", help="ray/batch: print a line every --poll s.")
    ] = False,
    poll: Annotated[float, typer.Option("--poll")] = 10.0,
) -> None:
    """Counts per state, and the failed units with their last error.

    With --ledger alone (no manifest) it reads any ray or batch ledger,
    including one written by the Python API (ray_array).
    """
    manifest, root, on = _resolve(manifest_path, ledger, on)
    as_json = as_json or _cli()._root_opts(ctx).json
    if on == "sessions":
        from .fanout import Ledger

        led = Ledger(root).load()
        if as_json:
            from dataclasses import asdict

            _cli()._print_json(
                {
                    "on": on,
                    "meta": led.meta,
                    "counts": led.counts(),
                    "units": {k: asdict(v) for k, v in led.units.items()},
                }
            )
            return
        print(_cli()._fanout_line(led.counts(), len(manifest.units)))
        for uid, st in sorted(led.units.items()):
            if st.status == "failed" or (st.last_error and st.status != "done"):
                print(f"  {uid:<24} {st.status:<8} attempts {st.attempts}  {st.last_error or ''}")
        return
    from .array_ledger import EventLedger

    ids = [u.id for u in manifest.units] if manifest else []
    led = EventLedger(root).load(ids)
    ids = ids or list(led.units)
    failed = {u: r for u, r in led.units.items() if r.status == "failed"}
    if as_json:
        _cli()._print_json(
            {
                "on": on,
                "ledger": str(root),
                "meta": led.meta,
                "counts": led.counts(),
                "driver": _driver_alive(root),
                "failed": {
                    u: {"attempts": r.attempts, "lost": r.lost, "error": r.error}
                    for u, r in failed.items()
                },
            }
        )
        return
    while True:
        print(_line(led.counts(), len(ids)), flush=True)
        if not watch or not (led.counts().get("queued") or led.counts().get("running")):
            break
        time.sleep(poll)
        led.refresh()
    driver = _driver_alive(root) if on == "ray" else None
    if driver:
        print(f"  driver: Ray job {driver.get('job') or '-'} on {driver.get('host')}")
    elif on == "ray" and led.counts().get("running"):
        print(
            "  no driver is running: `running` units were in flight when it stopped; "
            "`array run` runs them again"
        )
    for uid, rec in list(sorted(failed.items()))[:50]:
        print(f"  {uid:<24} failed   attempts {rec.attempts} lost {rec.lost}  {rec.error or ''}")
    if len(failed) > 50:
        print(f"  ... {len(failed) - 50} more failed (--json lists all)")


@array_app.command("cancel")
def array_cmd_cancel(
    ctx: typer.Context,
    manifest_path: Annotated[
        Path | None,
        typer.Argument(help="The manifest the run used (or give --ledger alone)."),
    ] = None,
    on: Annotated[
        str | None, typer.Option("--on", help="Which run (default: the one that exists).")
    ] = None,
    ledger: LedgerOpt = None,
    address: Annotated[str | None, typer.Option("--address", help="ray: Jobs URL.")] = None,
) -> None:
    """Stop the run. Units go back to queued; `array run` resumes them.

    sessions: delete its live sessions. ray: stop the driver, which cancels its
    tasks. batch: delete the batch session.
    """
    manifest, root, on = _resolve(manifest_path, ledger, on)
    if _cli()._root_opts(ctx).dry_run:
        _cli()._dry_run(f"cancel array --on {on} (ledger {root})", False)
    if on == "sessions":
        if manifest is None:
            raise _fail("--on sessions: give the manifest (cancel deletes its sessions by name)")
        from .canfar_ops import CanfarOps
        from .fanout import Fanout, Ledger

        deleted = Fanout(manifest, Ledger(root).load(), CanfarOps()).cancel()
        print(f"deleted {len(deleted)} session(s)")
        return
    from .array_ledger import EventLedger

    EventLedger(root).request_cancel()
    if on == "batch":
        from . import array_batch
        from .canfar_ops import CanfarOps

        sid = array_batch.cancel(CanfarOps()._fresh_session(), root)
        print(f"deleted batch {sid}" if sid else "no batch recorded in this ledger")
        return
    # ray: the driver sees CANCEL within a second, cancels its tasks and exits.
    for _ in range(30):
        if _driver_alive(root) is None:
            print("driver stopped; units in flight went back to the queue")
            return
        time.sleep(1)
    driver = _driver_alive(root) or {}
    job = driver.get("job")
    if job:
        from .executor import RayExecutor

        RayExecutor(address=address).cancel(job)
        print(f"driver did not stop within 30 s; stopped Ray job {job}")
    else:
        print("cancel requested; the driver will stop at its next step", file=sys.stderr)


@array_app.command("worker", hidden=True)
def array_cmd_worker(
    ledger: Annotated[Path, typer.Option("--ledger", help="The run's ledger dir.")],
    plan: Annotated[str, typer.Option("--plan", help="plan-<run>.json in the ledger.")],
    index: Annotated[int | None, typer.Option("--index")] = None,
    count: Annotated[int | None, typer.Option("--count")] = None,
    parallel: Annotated[int | None, typer.Option("--parallel")] = None,
) -> None:
    """One batch replica: run this replica's stripe (CANFAR_REPLICA_INDEX/COUNT)."""
    from .array_worker import main

    argv = ["--ledger", str(ledger), "--plan", plan]
    for flag, value in (("--index", index), ("--count", count), ("--parallel", parallel)):
        if value is not None:
            argv += [flag, str(value)]
    raise typer.Exit(main(argv))


# `canfar lab fanout ...`: the same commands, sessions by default, with a notice.
fanout_app.command("run")(array_cmd_run)
fanout_app.command("status")(array_cmd_status)
fanout_app.command("cancel")(array_cmd_cancel)

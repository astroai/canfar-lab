"""``canfar lab array``: run a manifest of independent units as Ray tasks.

One Ray task per unit on your cluster (:mod:`canfar_workload.array_ray`):
the driver is submitted as a Ray job, so it keeps going when your session
closes, and the ledger on /arc makes every run resumable. The manifest is
the same one ``canfar lab fanout`` runs as one headless session per unit.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Annotated, Any

import typer


def _cli() -> Any:
    """canfar_workload.cli, imported at call time (it mounts this module's app)."""
    from . import cli

    return cli


array_app = typer.Typer(
    name="array",
    help=(
        "Run a manifest of independent units as Ray tasks on your cluster: "
        "bounded window, retries, resumable ledger on /arc."
    ),
    no_args_is_help=True,
    add_completion=False,
)

LedgerOpt = Annotated[
    Path | None,
    typer.Option("--ledger", help="Ledger dir (default ~/.canfar/lab/array/<name>)."),
]
ManifestArg = Annotated[
    Path | None,
    typer.Argument(help="The manifest the run used (or give --ledger alone)."),
]


def _fail(msg: str, code: int = 2) -> typer.Exit:
    print(f"Error: {msg}", file=sys.stderr)
    return typer.Exit(code)


def _load(manifest_path: Path) -> Any:
    from .fanout import load_manifest

    try:
        return load_manifest(manifest_path, ray=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _fail(str(exc)) from exc


def _root(manifest: Any, ledger: Path | None) -> Path:
    from .fanout import default_array_dir

    return (ledger or default_array_dir(manifest.name)).expanduser().resolve()


def _resolve(manifest_path: Path | None, ledger: Path | None) -> tuple[Any, Path]:
    """(manifest or None, ledger root) for status and cancel."""
    if manifest_path is not None:
        manifest = _load(manifest_path)
        return manifest, _root(manifest, ledger)
    if ledger is None:
        raise _fail("give the manifest, or --ledger DIR")
    root = ledger.expanduser().resolve()
    if not ((root / "snapshot.json").exists() or any(root.glob("events-*.jsonl"))):
        raise _fail(f"{root}: no array ledger there")
    return None, root


def _line(counts: dict[str, int], total: int, extra: str = "") -> str:
    order = ("done", "running", "queued", "failed")
    parts = [f"{k} {counts.get(k, 0)}" for k in order]
    return f"{time.strftime('%H:%M:%S')}  " + "  ".join(parts) + f"  of {total}{extra}"


@array_app.command("run")
def array_cmd_run(
    ctx: typer.Context,
    manifest_path: Annotated[Path, typer.Argument(help="Manifest YAML/JSON (units, cmd, args).")],
    ledger: LedgerOpt = None,
    max_in_flight: Annotated[
        int | None,
        typer.Option("--max-in-flight", min=1, help="Tasks submitted at once (ray.max_in_flight)."),
    ] = None,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Run failed units again (fresh retries).")
    ] = False,
    local: Annotated[
        bool,
        typer.Option("--local", help="Run the driver here (ray.init()), not as a Ray job."),
    ] = False,
    detach: Annotated[
        bool, typer.Option("--detach", help="Submit, print how to follow, exit.")
    ] = False,
    address: Annotated[
        str | None, typer.Option("--address", help="Ray Jobs/Dashboard URL (default: discover).")
    ] = None,
    poll: Annotated[float, typer.Option("--poll", help="Seconds between updates.")] = 10.0,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print what would run; submit nothing.")
    ] = False,
) -> None:
    """Run every unit of the manifest and follow it until all are done or failed.

    The driver is a Ray job on the cluster's head, so it keeps running after
    this command (or your session) exits; Ctrl-C only stops following it.
    Safe to run again with the same ledger: done units are skipped.
    """
    manifest = _load(manifest_path)
    root = _root(manifest, ledger)
    if max_in_flight:
        manifest.ray["max_in_flight"] = max_in_flight
    if dry_run or _cli()._root_opts(ctx).dry_run:
        _print_plan(manifest, root)
        return
    _run(
        manifest,
        root,
        local=local,
        detach=detach,
        address=address,
        poll=poll,
        retry_failed=retry_failed,
    )


def _print_plan(manifest: Any, root: Path) -> None:
    from .array_ledger import EventLedger, unit_argv
    from .array_runtime import manifest_spec

    ids = [u.id for u in manifest.units]
    todo = EventLedger(root).load(ids).pending(ids)
    spec = manifest_spec(manifest)
    units = {u.id: u for u in manifest.units}
    print(f"array {manifest.name}: {len(todo)} of {len(ids)} units to run, ledger {root}")
    for uid in todo[:20]:
        unit = units[uid]
        raw = {"id": uid, "args": unit.args, "env": unit.env}
        print(f"  {uid}: {' '.join(unit_argv(spec, raw))}")
    if len(todo) > 20:
        print(f"  ... {len(todo) - 20} more")


def _driver_alive(root: Path) -> dict[str, Any] | None:
    from .array_ray import DRIVER_FILE, DRIVER_STALE_S

    try:
        info = json.loads((root / DRIVER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if info.get("ended") or time.time() - float(info.get("ts") or 0) > DRIVER_STALE_S:
        return None
    return info


def _run(
    manifest: Any,
    root: Path,
    *,
    local: bool,
    detach: bool,
    address: str | None,
    poll: float,
    retry_failed: bool,
) -> None:
    from .array_ledger import EventLedger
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
        n = EventLedger(root).load(ids).requeue_failed()
        if n:
            print(f"requeued {n} failed unit(s)")
    total = len(ids)
    if local:
        from .array_ledger import load_spec
        from .array_ray import RayArrayOptions, ray_array

        spec = load_spec(root)
        print(f"array {manifest.name} (local driver): {total} units, ledger {root}")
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
        _finish(counts)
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
    print(f"array {manifest.name}: {total} units, Ray job {job_id}, ledger {root}")
    if detach:
        print(f"follow: canfar lab array status --ledger {root} --watch")
        return
    _follow(ex, job_id, root, ids, poll)


def _follow(ex: Any, job_id: str, root: Path, ids: list[str], poll: float) -> None:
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
    _finish(led.counts())


def _finish(counts: dict[str, int]) -> None:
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


@array_app.command("status")
def array_cmd_status(
    ctx: typer.Context,
    manifest_path: ManifestArg = None,
    ledger: LedgerOpt = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    watch: Annotated[bool, typer.Option("--watch", help="Print a line every --poll s.")] = False,
    poll: Annotated[float, typer.Option("--poll")] = 10.0,
) -> None:
    """Counts per state, and the failed units with their last error.

    With --ledger alone (no manifest) it reads any array ledger, including
    one written by the Python API (ray_array).
    """
    from .array_ledger import EventLedger

    manifest, root = _resolve(manifest_path, ledger)
    as_json = as_json or _cli()._root_opts(ctx).json
    ids = [u.id for u in manifest.units] if manifest else []
    led = EventLedger(root).load(ids)
    ids = ids or list(led.units)
    failed = {u: r for u, r in led.units.items() if r.status == "failed"}
    if as_json:
        _cli()._print_json(
            {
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
    driver = _driver_alive(root)
    if driver:
        print(f"  driver: Ray job {driver.get('job') or '-'} on {driver.get('host')}")
    elif led.counts().get("running"):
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
    manifest_path: ManifestArg = None,
    ledger: LedgerOpt = None,
    address: Annotated[str | None, typer.Option("--address", help="Ray Jobs URL.")] = None,
) -> None:
    """Stop the run: the driver cancels its tasks. Units go back to queued; `array run` resumes."""
    from .array_ledger import EventLedger

    _, root = _resolve(manifest_path, ledger)
    if _cli()._root_opts(ctx).dry_run:
        _cli()._dry_run(f"cancel array (ledger {root})", False)
    EventLedger(root).request_cancel()
    # The driver sees CANCEL within a second, cancels its tasks and exits.
    for _ in range(30):
        if _driver_alive(root) is None:
            print("driver stopped; units in flight went back to the queue")
            return
        time.sleep(1)
    job = (_driver_alive(root) or {}).get("job")
    if job:
        from .executor import RayExecutor

        RayExecutor(address=address).cancel(job)
        print(f"driver did not stop within 30 s; stopped Ray job {job}")
    else:
        print("cancel requested; the driver will stop at its next step", file=sys.stderr)

"""``canfar lab array``: run a command many times as Ray tasks, like a CANFAR batch.

    canfar lab array run --replicas 1000 python fit.py

runs ``python fit.py`` 1000 times on your Ray cluster, each with
``CANFAR_REPLICA_INDEX`` (0..999) and ``CANFAR_REPLICA_COUNT`` set, as a
``canfar create batch --replicas 1000`` replica would be; the same script
runs on either. The cluster is started if you have none, and it adds and
removes workers by itself. The driver is a Ray job, so the run keeps going
when your session closes, and its ledger (``~/.canfar/lab/array/<name>``)
makes it resumable: run the same command again and only what is left runs.

``--manifest FILE`` runs a list of units instead (the file
``canfar lab fanout`` runs as one headless session per unit).
"""

from __future__ import annotations

import json
import os
import shlex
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
        "Run a command many times as Ray tasks on your cluster, like "
        "`canfar create batch --replicas N`: started for you, grows and shrinks "
        "with the work, resumable."
    ),
    no_args_is_help=True,
    add_completion=False,
)

LedgerOpt = Annotated[
    Path | None,
    typer.Option("--ledger", help="The run's folder (default ~/.canfar/lab/array/<name>)."),
]
RunArg = Annotated[
    str | None,
    typer.Argument(help="Run name (as `run` printed it) or manifest file; default: the latest."),
]

# Folders that do not ship with a command run from outside /arc.
_EXCLUDES = [".git", ".pixi", ".venv", "venv", "node_modules", "__pycache__", "*.pyc"]
# Largest folder shipped to workers (Ray refuses much more).
_MAX_SHIP_BYTES = 200 * 1024**2


def _fail(msg: str, code: int = 2) -> typer.Exit:
    print(f"Error: {msg}", file=sys.stderr)
    return typer.Exit(code)


def _say(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {msg}", flush=True)


def _runs_dir() -> Path:
    from .fanout import default_array_dir

    return default_array_dir("x").parent


def _is_run(root: Path) -> bool:
    # spec.json: staged, its Ray job maybe not started yet.
    return any((root / f).exists() for f in ("snapshot.json", "spec.json")) or any(
        root.glob("events-*.jsonl")
    )


def _all_runs() -> list[Path]:
    """Run folders under ~/.canfar/lab/array, the latest first."""
    base = _runs_dir()
    runs = [p for p in base.iterdir() if p.is_dir() and _is_run(p)] if base.is_dir() else []

    def touched(p: Path) -> float:
        return max((f.stat().st_mtime for f in p.glob("*.json*")), default=0.0)

    return sorted(runs, key=touched, reverse=True)


def _find(run: str | None, ledger: Path | None) -> tuple[Any, Path]:
    """(manifest or None, run folder) for status, logs and cancel."""
    if ledger is not None:
        root = ledger.expanduser().resolve()
    elif run and Path(run).is_file():
        from .fanout import default_array_dir

        manifest = _load(Path(run))
        return manifest, default_array_dir(manifest.name).resolve()
    elif run:
        root = (_runs_dir() / run).resolve()
    else:
        runs = _all_runs()
        if not runs:
            raise _fail("no runs yet: start one with `canfar lab array run`")
        root = runs[0]
    if not _is_run(root):
        raise _fail(f"no run at {root}")
    return None, root


def _ids(root: Path, manifest: Any = None) -> list[str]:
    """The unit ids of the run at *root*: its manifest's, or its spec.json's."""
    if manifest is not None:
        return [u.id for u in manifest.units]
    from .array_ledger import load_spec, spec_units

    try:
        return [u["id"] for u in spec_units(load_spec(root))]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _load(manifest_path: Path) -> Any:
    from .fanout import load_manifest

    try:
        return load_manifest(manifest_path, ray=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise _fail(str(exc)) from exc


def _line(counts: dict[str, int], total: int, extra: str = "") -> str:
    order = ("done", "running", "queued", "failed")
    parts = [f"{k} {counts.get(k, 0)}" for k in order]
    return f"{time.strftime('%H:%M:%S')}  " + "  ".join(parts) + f"  of {total}{extra}"


def _parse_env(pairs: list[str] | None) -> dict[str, str]:
    env: dict[str, str] = {}
    for pair in pairs or []:
        key, sep, value = pair.partition("=")
        if not sep or not key:
            raise _fail(f"--env wants KEY=VALUE, got {pair!r}")
        env[key] = value
    return env


@array_app.command(
    "run",
    context_settings={"allow_interspersed_args": False, "ignore_unknown_options": True},
)
def array_cmd_run(
    ctx: typer.Context,
    command: Annotated[
        list[str] | None,
        typer.Argument(help="The command each replica runs (put it last, or after --)."),
    ] = None,
    replicas: Annotated[
        int | None,
        typer.Option("--replicas", "-n", min=1, help="How many times to run the command."),
    ] = None,
    maxfail: Annotated[
        float | None,
        typer.Option(
            "--maxfail",
            min=0.0,
            max=1.0,
            help="Stop once this share of replicas has failed (0: at the first; default: never).",
        ),
    ] = None,
    cpu: Annotated[float | None, typer.Option("--cpu", help="CPUs per replica (1).")] = None,
    memory: Annotated[
        float | None,
        typer.Option("--memory", help="RAM per replica, GiB (default: no reservation)."),
    ] = None,
    env: Annotated[
        list[str] | None, typer.Option("--env", help="KEY=VALUE for every replica (repeat).")
    ] = None,
    retries: Annotated[
        int | None,
        typer.Option(
            "--retries",
            min=0,
            help="Run a replica that exits non-zero again, up to this many times. "
            "Replicas lost with a worker always run again. (0)",
        ),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", help="Name the run (default: the script's name and a hash)."),
    ] = None,
    manifest_path: Annotated[
        Path | None,
        typer.Option("--manifest", "-f", help="Run a manifest's units instead of --replicas."),
    ] = None,
    ledger: LedgerOpt = None,
    max_in_flight: Annotated[
        int | None,
        typer.Option("--max-in-flight", min=1, help="Replicas handed to Ray at once (1000)."),
    ] = None,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="Run failed replicas again.")
    ] = False,
    no_logs: Annotated[
        bool, typer.Option("--no-logs", help="Keep only the last lines of each replica's output.")
    ] = False,
    local: Annotated[
        bool,
        typer.Option("--local", help="Run here on a local Ray instead of your cluster."),
    ] = False,
    detach: Annotated[
        bool, typer.Option("--detach", help="Submit, print how to follow, exit.")
    ] = False,
    address: Annotated[
        str | None, typer.Option("--address", help="Ray Jobs URL (default: your cluster).")
    ] = None,
    poll: Annotated[float, typer.Option("--poll", help="Seconds between updates.")] = 10.0,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print what would run; submit nothing.")
    ] = False,
) -> None:
    """Run COMMAND --replicas times as Ray tasks, and follow it to the end.

    Each replica gets CANFAR_REPLICA_INDEX (0..N-1) and CANFAR_REPLICA_COUNT,
    as in `canfar create batch`, and runs in the folder you are in (from
    outside /arc the folder is copied to the workers). Starts your cluster
    if none is running. Ctrl-C stops following, not the run. Run the same
    command again to resume it.

    Examples:
      canfar lab array run -n 1000 python fit.py
      canfar lab array run -n 500 --maxfail 0.1 --cpu 2 --memory 8 -- ./reduce.sh --deep
      canfar lab array run -f units.yaml
    """
    if manifest_path is not None:
        if command or replicas:
            raise _fail("give --manifest, or --replicas and a command, not both")
        manifest = _load(manifest_path)
        # The run flags override the manifest's own settings.
        for key, value in (
            ("max_in_flight", max_in_flight),
            ("max_fail", maxfail),
            ("num_cpus", cpu),
            ("memory_gb", memory),
        ):
            if value is not None:
                manifest.ray[key] = value
        manifest.env.update(_parse_env(env))
        if retries is not None:
            manifest.retries = retries
        from .array_runtime import manifest_spec
        from .fanout import default_array_dir

        spec = manifest_spec(manifest)
        spec["name"] = name or manifest.name
        spec["cwd"] = str(Path.cwd())  # relative paths in cmd/args, as with -n
        spec["logs"] = not no_logs
        root = (ledger or default_array_dir(spec["name"])).expanduser().resolve()
    else:
        if not command:
            raise _fail("give the command to run, e.g. `canfar lab array run -n 100 python fit.py`")
        from .array_runtime import replicas_spec, run_name
        from .fanout import default_array_dir

        cwd = str(Path.cwd())
        n = replicas or 1
        run = name or (ledger.name if ledger else None) or run_name(command, n, cwd)
        ray_opts: dict[str, Any] = {"num_cpus": cpu or 1.0}
        if memory:
            ray_opts["memory_gb"] = memory
        if maxfail is not None:
            ray_opts["max_fail"] = maxfail
        if max_in_flight:
            ray_opts["max_in_flight"] = max_in_flight
        try:
            spec = replicas_spec(
                command,
                n,
                name=run,
                cwd=cwd,
                env=_parse_env(env),
                retries=retries or 0,
                ray=ray_opts,
                logs=not no_logs,
            )
        except ValueError as exc:
            raise _fail(str(exc)) from exc
        root = (ledger or default_array_dir(run)).expanduser().resolve()
    if dry_run or _cli()._root_opts(ctx).dry_run:
        _print_plan(spec, root, retry_failed=retry_failed)
        return
    _run(
        spec,
        root,
        local=local,
        detach=detach,
        address=address,
        poll=poll,
        retry_failed=retry_failed,
    )


def _print_plan(spec: dict[str, Any], root: Path, *, retry_failed: bool = False) -> None:
    from .array_ledger import EventLedger, spec_units, unit_argv, unit_env

    units = spec_units(spec)
    ids = [u["id"] for u in units]
    led = EventLedger(root).load(ids, only=True)
    todo = set(led.pending(ids))
    if retry_failed:
        todo |= {u for u in ids if led.units[u].status == "failed"}
    print(f"array {spec['name']}: {len(todo)} of {len(ids)} to run, in {root}")
    if spec.get("cwd"):
        print(f"  folder: {spec['cwd']}")
    shown = [u for u in units if u["id"] in todo][:5]
    for unit in shown:
        extra = {k: v for k, v in unit_env(spec, unit).items() if k.startswith("CANFAR_REPLICA")}
        tag = " ".join(f"{k}={v}" for k, v in extra.items())
        print(f"  {unit['id']}: {' '.join(unit_argv(spec, unit))}  {tag}".rstrip())
    if len(todo) > len(shown):
        print(f"  ... {len(todo) - len(shown)} more")


def _driver_alive(root: Path) -> dict[str, Any] | None:
    from .array_ray import DRIVER_FILE, DRIVER_STALE_S

    try:
        info = json.loads((root / DRIVER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if info.get("ended") or time.time() - float(info.get("ts") or 0) > DRIVER_STALE_S:
        return None
    return info


def _not_started(root: Path) -> bool:
    """True when the run's last submitted job has no driver yet (still pending)."""
    from .array_ray import DRIVER_FILE

    try:
        job = json.loads((root / "ray-job.json").read_text(encoding="utf-8")).get("job")
    except (OSError, ValueError, AttributeError):
        return False
    try:
        driver = json.loads((root / DRIVER_FILE).read_text(encoding="utf-8")).get("job")
    except (OSError, ValueError, AttributeError):
        driver = None
    return bool(job) and driver != job and _driver_alive(root) is None


def _on_arc(path: str | Path) -> bool:
    return str(Path(path).resolve()).startswith("/arc/")


def _folder_bytes(folder: Path, limit: int) -> int:
    total = 0
    skip = {e for e in _EXCLUDES if "*" not in e}
    for dirpath, dirnames, filenames in os.walk(folder):
        dirnames[:] = [d for d in dirnames if d not in skip]
        for f in filenames:
            try:
                total += (Path(dirpath) / f).stat().st_size
            except OSError:
                continue
            if total > limit:
                return total
    return total


def _executor(address: str | None) -> Any:
    """Your cluster's Ray Jobs client; starts the cluster when you have none."""
    from .dashboard import resolve_dashboard_url
    from .executor import RayExecutor

    if address is None and not resolve_dashboard_url(None):
        _say("no Ray cluster running: starting yours (canfar lab cluster start)")
        try:
            result = _cli().cluster_start_payload(progress=lambda line: _say(f"  {line}"))
        except Exception as exc:  # noqa: BLE001 — say why, then how to run without one
            raise _fail(
                f"could not start a cluster: {exc}\n"
                "  On CANFAR, try `canfar lab cluster start`; elsewhere, add --local.",
                1,
            ) from exc
        address = str(result["jobs_address"])
        _say(f"cluster up: {address}")
    try:
        return RayExecutor(address=address)
    except Exception as exc:  # noqa: BLE001 — actionable message from the executor
        raise _fail(str(exc), 1) from exc


def _run(
    spec: dict[str, Any],
    root: Path,
    *,
    local: bool,
    detach: bool,
    address: str | None,
    poll: float,
    retry_failed: bool,
) -> None:
    from .array_ledger import EventLedger, spec_units
    from .array_ray import DriverBusy
    from .array_runtime import RUNTIME_DIR, stage

    ids = [u["id"] for u in spec_units(spec)]
    name = spec["name"]
    busy = _driver_alive(root)
    if busy:
        raise _fail(
            f"run {name} is already going (Ray job {busy.get('job') or '-'}); "
            f"`canfar lab array status {name}` to follow it, `cancel` to stop it",
            1,
        )
    ship = spec.get("cwd") if spec.get("cwd") and not _on_arc(spec["cwd"]) else None
    if ship and not local:
        # Workers run in the shipped copy; a folder of that name on a worker
        # (its own /scratch or /tmp) is another folder.
        spec = {**spec, "cwd": None}
    runtime = stage(root, spec)
    if retry_failed:
        n = EventLedger(root).load(ids, only=True).requeue_failed()
        if n:
            print(f"requeued {n} failed replica(s)")
    total = len(ids)
    if local:
        from .array_ray import RayArrayOptions, ray_array

        print(f"array {name} (here, local Ray): {total} to run, in {root}")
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
        _finish(counts, EventLedger(root).load().meta, name)
        return
    if not _on_arc(root):
        print(
            f"warning: the run's folder {root} is not under /arc; your cluster's head "
            "must see it (pass --ledger /arc/...)",
            file=sys.stderr,
        )
    runtime_env: dict[str, Any] = {"env_vars": {"PYTHONNOUSERSITE": "1"}}
    cwd = ship
    if cwd:
        size = _folder_bytes(Path(cwd), _MAX_SHIP_BYTES)
        if size > _MAX_SHIP_BYTES:
            raise _fail(
                f"{cwd} is not on /arc, and at over {_MAX_SHIP_BYTES >> 20} MB it is too "
                "big to copy to the workers: run from a folder under /arc",
            )
        print(
            f"note: {cwd} is not on /arc, so it is copied to the workers; "
            "write results to /arc, not next to the script",
            file=sys.stderr,
        )
        runtime_env.update(
            working_dir=cwd,
            excludes=list(_EXCLUDES),
            py_modules=[str(runtime / "canfar_workload")],
        )
    else:
        runtime_env["working_dir"] = str(root / RUNTIME_DIR)
    ex = _executor(address)
    job_id = f"array-{name}-{time.strftime('%Y%m%d-%H%M%S')}"
    # Written first: the driver keeps a cancel sent after this time.
    (root / "ray-job.json").write_text(json.dumps({"job": job_id, "t": time.time()}))
    ex.submit_raw(
        entrypoint=(
            f"python -m canfar_workload.array_ray --ledger {shlex.quote(str(root))} "
            f"--job-id {shlex.quote(job_id)}"
        ),
        submission_id=job_id,
        runtime_env=runtime_env,
        entrypoint_num_cpus=0,
        metadata={"canfar_array": name, "ledger": str(root)},
    )
    print(f"array {name}: {total} to run, Ray job {job_id}")
    print(f"  follow: canfar lab array status {name} --watch   logs: canfar lab array logs {name}")
    if detach:
        return
    _follow(ex, job_id, root, ids, poll, name)


def _follow(ex: Any, job_id: str, root: Path, ids: list[str], poll: float, name: str) -> None:
    from .array_ledger import EventLedger

    led = EventLedger(root).load(ids, only=True)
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
            f"\nstopped following; the run goes on. `canfar lab array status {name}` "
            f"to look, `canfar lab array cancel {name}` to stop it.",
            file=sys.stderr,
        )
        return
    led = EventLedger(root).load(ids, only=True)
    if (
        status.value != "succeeded"
        and not led.meta.get("finished_at")
        and not led.meta.get("stopped")
    ):
        tail = "\n".join(ex.logs(job_id).strip().splitlines()[-15:])
        print(f"Ray job {job_id} ended {status.value}:\n{tail}", file=sys.stderr)
    _finish(led.counts(), led.meta, name)


def _finish(counts: dict[str, int], meta: dict[str, Any], name: str) -> None:
    if meta.get("stopped"):
        print(f"stopped: {meta['stopped']}", file=sys.stderr)
    if counts.get("failed"):
        print(
            f"{counts['failed']} replica(s) failed: `canfar lab array status {name}` lists them, "
            f"`canfar lab array logs {name} --replica N` shows one, --retry-failed reruns them",
            file=sys.stderr,
        )
        raise typer.Exit(1)
    if counts.get("queued") or counts.get("running"):
        print(
            "stopped before every replica ran; run the same command again to resume",
            file=sys.stderr,
        )
        raise typer.Exit(1)
    started, ended = meta.get("started_at"), meta.get("finished_at")
    took = f" in {ended - started:.0f} s" if started and ended else ""
    print(f"all {counts.get('done', 0)} done{took}")


def _list_runs() -> None:
    from .array_ledger import EventLedger

    runs = _all_runs()
    if not runs:
        print("no runs yet: start one with `canfar lab array run -n N COMMAND`")
        return
    for root in runs[:20]:
        ids = _ids(root)
        led = EventLedger(root).load(ids, only=bool(ids))
        state = (
            "going"
            if _driver_alive(root)
            else ("done" if led.meta.get("finished_at") else "stopped")
        )
        total = int(led.meta.get("total") or len(led.units))
        print(f"{root.name:<32} {state:<8} " + _line(led.counts(), total).split("  ", 1)[1])
    if len(runs) > 20:
        print(f"... {len(runs) - 20} older runs in {_runs_dir()}")


@array_app.command("status")
def array_cmd_status(
    ctx: typer.Context,
    run: Annotated[
        str | None,
        typer.Argument(help="Run name or manifest file; without it, lists your runs."),
    ] = None,
    ledger: LedgerOpt = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
    watch: Annotated[bool, typer.Option("--watch", help="Print a line every --poll s.")] = False,
    poll: Annotated[float, typer.Option("--poll")] = 10.0,
) -> None:
    """How far a run is, and its failed replicas with their last error.

    Without a run, lists your runs (the latest first). With --ledger it reads
    any run folder, including one written by the Python API (ray_array).
    """
    from .array_ledger import EventLedger

    as_json = as_json or _cli()._root_opts(ctx).json
    if run is None and ledger is None and not as_json and not watch:
        _list_runs()
        return
    manifest, root = _find(run, ledger)
    ids = _ids(root, manifest)
    led = EventLedger(root).load(ids, only=bool(ids))
    failed = {u: r for u, r in led.units.items() if r.status == "failed"}
    total = int(led.meta.get("total") or len(led.units))
    if as_json:
        _cli()._print_json(
            {
                "run": root.name,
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
    print(f"run {root.name}  ({root})")
    while True:
        print(_line(led.counts(), total), flush=True)
        if not watch or not _driver_alive(root):
            break
        time.sleep(poll)
        led.refresh()
    driver = _driver_alive(root)
    if driver:
        print(f"  going: Ray job {driver.get('job') or '-'}")
    elif led.meta.get("stopped"):
        print(f"  stopped: {led.meta['stopped']}")
    elif led.counts().get("running") or led.counts().get("queued"):
        print("  not running now: run the same command again to finish it")
    for uid, rec in list(sorted(failed.items(), key=lambda kv: _num(kv[0])))[:50]:
        print(f"  {uid:<12} failed  attempts {rec.attempts} lost {rec.lost}  {rec.error or ''}")
    if len(failed) > 50:
        print(f"  ... {len(failed) - 50} more failed (--json lists all)")


def _num(uid: str) -> tuple[int, str]:
    return (int(uid), "") if uid.isdigit() else (sys.maxsize, uid)


@array_app.command("logs")
def array_cmd_logs(
    run: RunArg = None,
    replica: Annotated[
        str | None,
        typer.Option(
            "--replica", "-r", help="Replica index (or unit id); default: the first failed."
        ),
    ] = None,
    ledger: LedgerOpt = None,
) -> None:
    """One replica's output, like `canfar logs SESSION --replica N`."""
    from .array_ledger import EventLedger, unit_log

    _, root = _find(run, ledger)
    led = EventLedger(root).load()
    if replica is None:
        failed = sorted((u for u, r in led.units.items() if r.status == "failed"), key=_num)
        if not failed:
            raise _fail(f"no failed replica in {root.name}: give --replica N")
        replica = failed[0]
        print(f"replica {replica} (the first failed)", file=sys.stderr)
    path = unit_log(root, replica)
    if path.exists():
        sys.stdout.write(path.read_text(encoding="utf-8", errors="replace"))
        return
    rec = led.units.get(replica)
    if rec is None:
        raise _fail(f"{root.name} has no replica {replica}")
    if rec.error:
        print(f"(no log kept; last lines) {rec.error}")
    else:
        print(f"replica {replica}: {rec.status}, no output kept")


@array_app.command("cancel")
def array_cmd_cancel(
    ctx: typer.Context,
    run: RunArg = None,
    ledger: LedgerOpt = None,
    address: Annotated[str | None, typer.Option("--address", help="Ray Jobs URL.")] = None,
) -> None:
    """Stop a run. Replicas not finished go back to waiting; `run` again resumes it."""
    from .array_ledger import EventLedger

    _, root = _find(run, ledger)
    if _cli()._root_opts(ctx).dry_run:
        _cli()._dry_run(f"cancel array run {root.name}", False)
    EventLedger(root).request_cancel()
    if _not_started(root):
        print(
            f"stopping {root.name}: its Ray job has not started yet, and stops as soon as it does"
        )
        return
    # The driver sees CANCEL within a second, cancels its tasks and exits.
    for _ in range(30):
        if _driver_alive(root) is None:
            print(f"stopped {root.name}; replicas in flight went back to waiting")
            return
        time.sleep(1)
    job = (_driver_alive(root) or {}).get("job")
    if job:
        from .executor import RayExecutor

        RayExecutor(address=address).cancel(job)
        print(f"the driver did not stop within 30 s; stopped Ray job {job}")
    else:
        print("cancel requested; the driver stops at its next step", file=sys.stderr)

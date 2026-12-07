"""Run programs on a CANFAR Ray cluster, and start or tear down that cluster."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Any, NamedTuple, NoReturn

import typer

from .executor import RayExecutor, run_script
from .models import DataProductRef, ResourceRequest, RunSpec, RunStatus, parse_memory

_MAIN_HELP = """
Run a program on an autoscaling Ray cluster on CANFAR.

  canfar lab cluster start          # autoscaling head; Ray adds workers on demand
  canfar lab run train.py           # driver on the head; tasks add workers
  canfar lab jobs submit --cmd 'python -m mosaic.stack' --wait
  canfar lab cluster status
  canfar lab cluster stop           # tear down workers + manager
"""

app = typer.Typer(
    name="canfar-workload",
    help=_MAIN_HELP.strip(),
    no_args_is_help=True,
    add_completion=False,
)

cluster_app = typer.Typer(
    name="cluster",
    help=(
        "Start or stop an autoscaling Ray cluster. Ray adds worker sessions "
        "when a job needs CPUs and idles them out later. "
        "`status` shows whether it is up."
    ),
    no_args_is_help=True,
    add_completion=False,
)
dashboard_app = typer.Typer(
    name="dashboard",
    help="Ray Dashboard URL (jobs, nodes, logs). No subcommand prints the URL.",
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)
autoscaler_app = typer.Typer(
    name="autoscaler",
    help=(
        "Write YAML so the Ray head starts and stops CANFAR workers on demand. "
        "Manager-image internals; most people should `cluster start` instead."
    ),
    no_args_is_help=True,
    add_completion=False,
)
mcp_app = typer.Typer(
    name="mcp",
    help=(
        "Stdio tools for agents: cluster start/status/pools/stop, dashboard URL, "
        "job run/submit/list/status/logs/wait/cancel and astronomy data."
    ),
    no_args_is_help=True,
    add_completion=False,
)
fanout_app = typer.Typer(
    name="fanout",
    help=(
        "Run a manifest of independent units as headless sessions (no Ray): "
        "at most N at once, retries, flexible first, resumable ledger on /arc."
    ),
    no_args_is_help=True,
    add_completion=False,
)
cluster_app.add_typer(dashboard_app)
app.add_typer(cluster_app)
app.add_typer(fanout_app)
app.add_typer(autoscaler_app, hidden=True)
app.add_typer(mcp_app, hidden=True)


def _print_json(payload: Any) -> None:
    from canfar_lab.ui import mark_json_emitted

    print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    mark_json_emitted()


_CLUSTER_LOCK_TIMEOUT = int(os.environ.get("CANFAR_LAB_CLUSTER_LOCK_TIMEOUT", "120"))


@contextmanager
def _cluster_control_lock() -> Iterator[None]:
    """Serialize cluster start/stop across sessions sharing /arc/home.

    Two sessions starting or one starting while the other stops would race on
    ``cluster.json`` and the manager session itself. flock is unreliable on
    NFS, so this is an O_EXCL lock file with staleness recovery. A lock that
    is still busy after the timeout is a :class:`RuntimeError` naming the file.
    """
    from canfar_lab.core.pathlock import path_lock
    from canfar_lab.errors import LabError

    from .cluster_config import ray_home

    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(
                path_lock(
                    ray_home() / "control.lock",
                    timeout=_CLUSTER_LOCK_TIMEOUT,
                    busy_hint="Another cluster start/stop is in progress",
                )
            )
        except LabError as exc:
            # A RuntimeError like every other start/stop failure (CLI, MCP, Studio).
            raise RuntimeError(str(exc)) from exc
        yield


def _manager_base_url(address: str | None) -> str:
    """Derive the manager base URL (connect URL) from the Jobs address.

    Inside the manager pod the Jobs address is ``http://127.0.0.1:8265`` and the
    manager UI is ``http://127.0.0.1:5000``. From another session it is the
    public connect URL with ``/dashboard`` stripped off (Jobs lives under the
    dashboard proxy).
    """
    resolved = (address or "").strip().rstrip("/")
    if not resolved:
        from .dashboard import resolve_dashboard_url

        resolved = resolve_dashboard_url() or ""
        if not resolved:
            from .manager_client import NoManagerError

            raise NoManagerError(
                "No running Ray cluster found (a manager that is still starting has no "
                "address yet). Start one with `canfar lab cluster start`, or pass --address."
            )
    if resolved.endswith("/dashboard"):
        return resolved[: -len("/dashboard")]
    if resolved.startswith("http://") and resolved.rsplit(":", 1)[-1] == "8265":
        # In the manager pod (127.0.0.1) or a headless manager (pod IP).
        return resolved.rsplit(":", 1)[0] + ":5000"
    return resolved


def _manager_client(address: str | None) -> Any:
    from .manager_client import ManagerClient

    return ManagerClient(_manager_base_url(address))


def _cluster_payload_from(address: str | None) -> dict[str, Any]:
    base = _manager_base_url(address)
    payload = _manager_client(base).status()
    payload.setdefault("manager_url", base)
    payload.setdefault("dashboard_url", _jobs_url_from_base(base))
    return payload


def _parse_env(items: list[str] | None) -> dict[str, str]:
    env_map: dict[str, str] = {}
    for item in items or ():
        if "=" not in item:
            raise ValueError(f"expected KEY=VALUE, got {item!r}")
        key, value = item.split("=", 1)
        env_map[key] = value
    return env_map


def _uri_refs(uris: list[str] | None) -> tuple[DataProductRef, ...]:
    return tuple(DataProductRef(uri) for uri in uris or ())


def _resources(cpus: float, gpus: float, memory: str | None) -> ResourceRequest:
    if memory is not None:
        return ResourceRequest(cpus=cpus, gpus=gpus, memory=memory)
    return ResourceRequest(cpus=cpus, gpus=gpus)


def job_run_payload(
    script: str,
    *,
    address: str | None = None,
    cpus: float = 0.0,
    memory: str | None = None,
    gpus: float = 0.0,
    args: list[str] | None = None,
    env: list[str] | None = None,
    timeout: float | None = None,
    working_directory: str | None = None,
    run_id: str | None = None,
    inputs: list[str] | None = None,
    outputs: list[str] | None = None,
    progress: Any = None,
) -> dict[str, Any]:
    """Run a Python script on the cluster and wait. Shared by CLI and MCP."""
    rid = run_id or f"run-{uuid.uuid4().hex[:8]}"
    status, logs = run_script(
        script,
        address=address,
        cpus=cpus,
        memory=memory,
        gpus=gpus,
        args=args,
        env=_parse_env(env) or None,
        timeout=timeout,
        working_directory=working_directory,
        run_id=rid,
        inputs=inputs,
        expected_outputs=outputs,
        progress=progress,
    )
    return {"run_id": rid, "status": status.value, "logs": logs}


def job_submit_payload(
    command: tuple[str, ...],
    *,
    address: str | None = None,
    cpus: float = 0.0,
    memory: str | None = None,
    gpus: float = 0.0,
    env: list[str] | None = None,
    timeout: float | None = None,
    working_directory: str | None = None,
    run_id: str | None = None,
    inputs: list[str] | None = None,
    outputs: list[str] | None = None,
    wait: bool = False,
) -> dict[str, Any]:
    """Submit a command to the cluster. Shared by CLI and MCP."""
    rid = run_id or f"run-{uuid.uuid4().hex[:8]}"
    spec = RunSpec(
        run_id=rid,
        command=command,
        resources=_resources(cpus, gpus, memory),
        environment=_parse_env(env),
        working_directory=working_directory,
        inputs=_uri_refs(inputs),
        expected_outputs=_uri_refs(outputs),
    )
    ex = RayExecutor(address=address)
    if wait:
        status, logs = ex.submit_and_wait(spec, timeout=timeout)
        return {"run_id": rid, "status": status.value, "logs": logs}
    return {"run_id": ex.submit(spec)}


def job_status_payload(run_id: str, address: str | None = None) -> dict[str, Any]:
    status = RayExecutor(address=address).status(run_id)
    return {"run_id": run_id, "status": status.value}


def job_logs_payload(run_id: str, address: str | None = None) -> dict[str, Any]:
    return {"run_id": run_id, "logs": RayExecutor(address=address).logs(run_id)}


def job_wait_payload(
    run_id: str,
    *,
    address: str | None = None,
    timeout: float | None = None,
    poll_interval: float = 2.0,
) -> dict[str, Any]:
    status, logs = RayExecutor(address=address).wait(
        run_id, poll_interval=poll_interval, timeout=timeout
    )
    return {"run_id": run_id, "status": status.value, "logs": logs}


def job_cancel_payload(run_id: str, address: str | None = None) -> dict[str, Any]:
    RayExecutor(address=address).cancel(run_id)
    return {"run_id": run_id, "cancel": "requested"}


def job_list_payload(address: str | None = None) -> dict[str, Any]:
    return {"jobs": RayExecutor(address=address).list_jobs()}


class _RootOpts(NamedTuple):
    json: bool
    yes: bool
    dry_run: bool


def _root_opts(ctx: typer.Context | None) -> _RootOpts:
    """The root ``canfar lab --json/--yes/--dry-run`` flags (Click passes ctx.obj down)."""
    obj = ctx.obj if ctx is not None else None
    return _RootOpts(
        bool(getattr(obj, "json", False)),
        bool(getattr(obj, "yes", False)),
        bool(getattr(obj, "dry_run", False)),
    )


def _dry_run(action: str, as_json: bool) -> NoReturn:
    if as_json:
        _print_json({"dry_run": True, "action": action})
    else:
        print(f"dry-run: would {action}")
    raise typer.Exit(0)


def _note_unfinished(result: dict[str, Any]) -> None:
    """After a ``--timeout``: the wait ended, the job did not."""
    status = RunStatus(result.get("status") or RunStatus.UNKNOWN.value)
    if not status.terminal:
        rid = result.get("run_id")
        print(
            f"stopped waiting (--timeout); {rid} keeps running. "
            f"`canfar lab jobs wait {rid}` waits again, `canfar lab jobs stop {rid}` stops it.",
            file=sys.stderr,
        )


def _cli_fail(exc: BaseException) -> NoReturn:
    from canfar_lab import ui

    print(str(exc), file=sys.stderr)
    ui.note_error(str(exc))
    raise typer.Exit(1)


# =====================================================================
# Jobs commands (cluster must already be up)
# =====================================================================


# `canfar lab run` options a script would not take: one written after the
# script is an old-style call (`run train.py --cpus 2`), refused with the fix.
_RUN_OPTIONS = {
    "--cpus", "--cpu", "--memory", "-m", "--gpus", "--env", "--name", "--run-id",
    "--address", "--timeout", "--cwd", "--input", "--output", "--json", "--replicas",
    "--maxfail", "--retries", "--detach", "--local", "--ledger",
}  # fmt: skip
_RUN_CONTEXT = {"allow_interspersed_args": False, "ignore_unknown_options": True}


def _memory_text(value: str | None) -> str | None:
    """``8`` -> ``8GiB``; ``8GiB``, ``512MiB`` stay."""
    if value is None:
        return None
    value = value.strip()
    try:
        float(value)
    except ValueError:
        return value
    return f"{value}GiB"


def _script_args(script: str, args: list[str]) -> list[str]:
    """The script's own arguments: refuse run options after it; drop a first ``--``."""
    head = args[: args.index("--")] if "--" in args else args
    for arg in head:
        opt = arg.split("=", 1)[0]
        if opt in _RUN_OPTIONS:
            raise typer.BadParameter(
                f"{opt} comes after {script}, so it would go to the script. Put "
                f"`canfar lab run` options first: canfar lab run {opt} ... {script}. "
                f"If {script} takes {opt} itself, put its arguments after --.",
                param_hint=opt,
            )
    if "--" in args:
        i = args.index("--")
        return args[:i] + args[i + 1 :]
    return list(args)


@app.command("run", context_settings=_RUN_CONTEXT)
def cmd_run(
    ctx: typer.Context,
    command: Annotated[
        list[str] | None,
        typer.Argument(
            help="A Python script and its arguments; with -n, the command each replica "
            "runs. Options for `canfar lab run` go before it."
        ),
    ] = None,
    replicas: Annotated[
        int | None,
        typer.Option(
            "--replicas",
            "-n",
            min=1,
            help="Run the command N times as Ray tasks, like `canfar create batch "
            "--replicas N`. Each gets CANFAR_REPLICA_INDEX and CANFAR_REPLICA_COUNT.",
        ),
    ] = None,
    manifest_path: Annotated[
        Path | None,
        typer.Option("--manifest", "-f", help="Run a manifest's units as replicas."),
    ] = None,
    cpus: Annotated[
        float | None,
        typer.Option(
            "--cpus",
            "--cpu",
            help="CPUs for each replica (1); without -n, for the script "
            "(0: it runs on the head, leaving every worker CPU for its tasks).",
        ),
    ] = None,
    memory: Annotated[
        str | None,
        typer.Option(
            "--memory",
            "-m",
            help="RAM for each replica, or for the script: 8 (GiB) or 8GiB. "
            "Omit unless that RAM is free.",
        ),
    ] = None,
    gpus: Annotated[
        float | None, typer.Option("--gpus", help="GPUs for each replica, or for the script.")
    ] = None,
    env: Annotated[
        list[str] | None, typer.Option("--env", help="Environment KEY=VALUE (repeat).")
    ] = None,
    name: Annotated[
        str | None,
        typer.Option(
            "--name",
            "--run-id",
            help="Name the run (default: with -n, the script's name and a hash; else random).",
        ),
    ] = None,
    maxfail: Annotated[
        float | None,
        typer.Option(
            "--maxfail",
            min=0.0,
            max=1.0,
            help="With -n: stop once this share of replicas has failed (0: at the first).",
        ),
    ] = None,
    retries: Annotated[
        int | None,
        typer.Option(
            "--retries",
            min=0,
            help="With -n: run a replica that exits non-zero again, up to this many times "
            "(0). Replicas lost with a worker always run again.",
        ),
    ] = None,
    timeout: Annotated[
        float | None,
        typer.Option(
            "--timeout",
            help="Seconds: how long each replica may run; without -n, how long to wait.",
        ),
    ] = None,
    working_directory: Annotated[
        Path | None,
        typer.Option("--cwd", help="Without -n: the job's folder (default: the script's)."),
    ] = None,
    inputs: Annotated[
        list[str] | None,
        typer.Option("--input", help="URI the script reads (repeat). Stored on the Ray job."),
    ] = None,
    outputs: Annotated[
        list[str] | None,
        typer.Option("--output", help="URI the script writes (repeat). Stored on the Ray job."),
    ] = None,
    ledger: Annotated[
        Path | None,
        typer.Option("--ledger", help="With -n: the run's folder (~/.canfar/lab/runs/<name>)."),
    ] = None,
    max_in_flight: Annotated[
        int | None,
        typer.Option("--max-in-flight", min=1, help="With -n: replicas handed to Ray at once."),
    ] = None,
    retry_failed: Annotated[
        bool, typer.Option("--retry-failed", help="With -n: run failed replicas again.")
    ] = False,
    no_logs: Annotated[
        bool,
        typer.Option("--no-logs", help="With -n: keep only the last lines of each output."),
    ] = False,
    local: Annotated[
        bool, typer.Option("--local", help="With -n: run here on a local Ray.")
    ] = False,
    detach: Annotated[
        bool, typer.Option("--detach", help="With -n: submit, print how to follow, exit.")
    ] = False,
    poll: Annotated[float, typer.Option("--poll", help="With -n: seconds between updates.")] = 10.0,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="With -n: print what would run; submit nothing.")
    ] = False,
    address: Annotated[
        str | None,
        typer.Option("--address", help="Ray Jobs URL (default: your cluster, started if need be)."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Without -n: print JSON.")] = False,
) -> None:
    """Run a Python script on your Ray cluster, or a command N times with -n.

    Starts your cluster if none is running. Options go before the script;
    everything after it goes to the script.

    With -n, each replica gets CANFAR_REPLICA_INDEX (0..N-1) and
    CANFAR_REPLICA_COUNT, as in `canfar create batch`, so the same script runs
    on either, and runs in your current folder (copied to the workers when it
    is not on /arc). The run goes on if you close the session; running the
    same command again resumes it. `canfar lab jobs` shows it.

    Examples:
      canfar lab run train.py --epochs 2
      canfar lab run --cpus 2 --gpus 1 train.py
      canfar lab run -n 1000 python fit.py
      canfar lab run -n 500 --maxfail 0.1 --cpus 2 --memory 8 ./reduce.sh --deep
    """
    from . import replicas_cli

    command = list(command or [])
    if replicas is not None or manifest_path is not None:
        for flag, value in (
            ("--cwd", working_directory),
            ("--input", inputs),
            ("--output", outputs),
            ("--json", as_json),
        ):
            if value:
                raise typer.BadParameter(f"{flag} is for a single script, not with -n")
        gib = None
        if memory is not None:
            try:
                gib = parse_memory(_memory_text(memory) or "") / 1024**3
            except ValueError as exc:
                raise typer.BadParameter(str(exc), param_hint="--memory") from exc
        replicas_cli.run_replicas(
            ctx,
            command,
            replicas=replicas,
            manifest_path=manifest_path,
            maxfail=maxfail,
            cpu=cpus,
            memory=gib,
            gpus=gpus,
            timeout=timeout,
            env=env,
            retries=retries,
            name=name,
            ledger=ledger,
            max_in_flight=max_in_flight,
            retry_failed=retry_failed,
            no_logs=no_logs,
            local=local,
            detach=detach,
            address=address,
            poll=poll,
            dry_run=dry_run,
        )
        return
    for flag, value in (
        ("--maxfail", maxfail is not None),
        ("--retries", retries is not None),
        ("--ledger", ledger),
        ("--max-in-flight", max_in_flight),
        ("--retry-failed", retry_failed),
        ("--no-logs", no_logs),
        ("--local", local),
        ("--detach", detach),
        ("--dry-run", dry_run),
    ):
        if value:
            raise typer.BadParameter(
                f"{flag} is for replicas: add -n N (`canfar lab run -n 100 {flag} ...`)"
            )
    if not command:
        raise typer.BadParameter("give the script to run, e.g. `canfar lab run train.py`")
    script, args = command[0], _script_args(command[0], command[1:])
    if not script.endswith(".py"):
        raise typer.BadParameter(
            f"{script} is not a Python script: `canfar lab run -n 1 {shlex.join(command)}` "
            "runs any command once (or `canfar lab jobs submit` to submit and not wait)"
        )
    as_json = as_json or _root_opts(ctx).json
    if _root_opts(ctx).dry_run:
        _dry_run("run", as_json)
    run_id = name or f"run-{uuid.uuid4().hex[:8]}"

    def progress(line: str) -> None:
        if not as_json:
            print(f"{time.strftime('%H:%M:%S')}  {line}", file=sys.stderr, flush=True)

    if address is None and Path(script).is_file():
        address = replicas_cli.ensure_cluster(None)
    try:
        result = job_run_payload(
            script,
            address=address,
            cpus=cpus or 0.0,
            memory=_memory_text(memory),
            gpus=gpus or 0.0,
            args=args,
            env=env,
            timeout=timeout,
            working_directory=str(working_directory) if working_directory else None,
            run_id=run_id,
            inputs=inputs,
            outputs=outputs,
            progress=progress,
        )
    except KeyboardInterrupt:
        print(
            f"\nstopped waiting; {run_id} keeps running. "
            f"`canfar lab jobs logs {run_id}` shows its output, "
            f"`canfar lab jobs stop {run_id}` stops it.",
            file=sys.stderr,
        )
        raise typer.Exit(130) from None
    except (ValueError, FileNotFoundError, RuntimeError, ConnectionError, OSError) as exc:
        _cli_fail(exc)
    if as_json:
        _print_json(result)
    else:
        print(f"run_id: {result['run_id']}", file=sys.stderr)
        print(f"status: {result['status']}", file=sys.stderr)
        _note_unfinished(result)
        logs = result.get("logs") or ""
        if logs:
            print(logs, end="" if str(logs).endswith("\n") else "\n")
    raise typer.Exit(0 if result["status"] == RunStatus.SUCCEEDED.value else 1)


@app.command("submit")
def cmd_submit(
    ctx: typer.Context,
    cmd: Annotated[
        str | None,
        typer.Option("--cmd", help="Command to run on the cluster, as one string."),
    ] = None,
    argv: Annotated[
        list[str] | None,
        typer.Argument(help="Command words when --cmd is omitted."),
    ] = None,
    cpus: Annotated[
        float, typer.Option("--cpus", help="CPUs for the driver (0 = run it on the head).")
    ] = 0.0,
    memory: Annotated[
        str | None,
        typer.Option(
            "--memory",
            "-m",
            help="RAM for the driver (for example 8GiB). Omit unless that RAM is free.",
        ),
    ] = None,
    gpus: Annotated[float, typer.Option("--gpus")] = 0.0,
    address: Annotated[str | None, typer.Option("--address")] = None,
    working_directory: Annotated[Path | None, typer.Option("--cwd")] = None,
    run_id: Annotated[str | None, typer.Option("--run-id")] = None,
    env: Annotated[list[str] | None, typer.Option("--env")] = None,
    inputs: Annotated[
        list[str] | None,
        typer.Option("--input", help="URI this job reads (repeat). Stored on the Ray job."),
    ] = None,
    outputs: Annotated[
        list[str] | None,
        typer.Option("--output", help="URI this job writes (repeat). Stored on the Ray job."),
    ] = None,
    wait: Annotated[bool, typer.Option("--wait", help="Wait until the job finishes.")] = False,
    timeout: Annotated[float | None, typer.Option("--timeout")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Start a command on the Ray cluster without requiring a .py file.

    Same cluster as `run`. Use this for `python -m package` and other commands.
    Does not wait unless you pass --wait.

    Examples:
      canfar lab jobs submit --cmd 'python -m mosaic.stack --in /arc/projects/g/in'
      canfar lab jobs submit --cmd 'python train.py' --wait --cpus 2
    """
    as_json = as_json or _root_opts(ctx).json
    if _root_opts(ctx).dry_run:
        _dry_run("submit", as_json)
    if cmd:
        command = tuple(shlex.split(cmd))
    elif argv:
        command = tuple(argv)
    else:
        raise typer.BadParameter("pass --cmd '…' or the command words", param_hint="--cmd")
    try:
        result = job_submit_payload(
            command,
            address=address,
            cpus=cpus,
            memory=memory,
            gpus=gpus,
            env=env,
            timeout=timeout,
            working_directory=str(working_directory) if working_directory else None,
            run_id=run_id,
            inputs=inputs,
            outputs=outputs,
            wait=wait,
        )
    except (ValueError, RuntimeError, ConnectionError, OSError) as exc:
        _cli_fail(exc)
    if as_json:
        _print_json(result)
        if wait:
            raise typer.Exit(0 if result.get("status") == RunStatus.SUCCEEDED.value else 1)
        return
    if wait:
        print(result["run_id"])
        print(f"status: {result['status']}", file=sys.stderr)
        _note_unfinished(result)
        logs = result.get("logs") or ""
        if logs:
            print(logs, end="" if str(logs).endswith("\n") else "\n")
        raise typer.Exit(0 if result["status"] == RunStatus.SUCCEEDED.value else 1)
    print(result["run_id"])


_NameArg = Annotated[
    str | None,
    typer.Argument(help="A run name (from `run`, `run -n` or `jobs`); default: your latest run."),
]
_LedgerOpt = Annotated[
    Path | None, typer.Option("--ledger", help="A replica run's folder, read directly.")
]


def _replica_run(name: str | None, ledger: Path | None) -> Path | None:
    """The folder of replica run *name*; with no name, the latest one (or None)."""
    from . import replicas_cli

    if name is None and ledger is None:
        runs = replicas_cli._all_runs()
        return runs[0] if runs else None
    return replicas_cli.find_run(name, ledger)


def _need_name(name: str | None) -> str:
    if not name:
        raise typer.BadParameter("give the run name (`canfar lab jobs` lists them)")
    return name


@app.command("status")
def cmd_status(
    ctx: typer.Context,
    run_id: _NameArg = None,
    ledger: _LedgerOpt = None,
    address: Annotated[str | None, typer.Option("--address")] = None,
    watch: Annotated[
        bool, typer.Option("--watch", help="Replica runs: print a line every --poll s.")
    ] = False,
    poll: Annotated[float, typer.Option("--poll")] = 10.0,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Show how far a run is: replica counts and failures, or a job's status."""
    from . import replicas_cli

    as_json = as_json or _root_opts(ctx).json
    root = _replica_run(run_id, ledger)
    if root is not None:
        replicas_cli.run_status(
            ctx, root.name, ledger=root, as_json=as_json, watch=watch, poll=poll
        )
        return
    try:
        result = job_status_payload(_need_name(run_id), address)
    except (RuntimeError, ConnectionError, OSError) as exc:
        _cli_fail(exc)
    if as_json:
        _print_json(result)
    else:
        print(result["status"])


@app.command("logs")
def cmd_logs(
    run_id: _NameArg = None,
    replica: Annotated[
        str | None,
        typer.Option(
            "--replica", "-r", help="Replica runs: which replica (default: the first failed)."
        ),
    ] = None,
    ledger: _LedgerOpt = None,
    address: Annotated[str | None, typer.Option("--address")] = None,
) -> None:
    """Print a job's log, or one replica's output (like `canfar logs --replica N`)."""
    from . import replicas_cli

    root = _replica_run(run_id, ledger)
    if root is not None:
        replicas_cli.run_logs(root.name, replica=replica, ledger=root)
        return
    try:
        result = job_logs_payload(_need_name(run_id), address)
    except (RuntimeError, ConnectionError, OSError) as exc:
        _cli_fail(exc)
    logs = result["logs"]
    print(logs, end="" if str(logs).endswith("\n") else "\n")


@app.command("wait")
def cmd_wait(
    ctx: typer.Context,
    run_id: _NameArg = None,
    ledger: _LedgerOpt = None,
    address: Annotated[str | None, typer.Option("--address")] = None,
    timeout: Annotated[float | None, typer.Option("--timeout")] = None,
    poll_interval: Annotated[float, typer.Option("--poll-interval")] = 2.0,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Wait until a run finishes, then print its log (or, for replicas, the counts)."""
    from . import replicas_cli

    as_json = as_json or _root_opts(ctx).json
    root = _replica_run(run_id, ledger)
    if root is not None:
        replicas_cli.wait_run(root, poll=max(poll_interval, 5.0))
        return
    try:
        result = job_wait_payload(
            _need_name(run_id), address=address, timeout=timeout, poll_interval=poll_interval
        )
    except (RuntimeError, ConnectionError, OSError) as exc:
        _cli_fail(exc)
    if as_json:
        _print_json(result)
    else:
        print(f"status: {result['status']}", file=sys.stderr)
        _note_unfinished(result)
        logs = result.get("logs") or ""
        if logs:
            print(logs, end="" if str(logs).endswith("\n") else "\n")
    raise typer.Exit(0 if result["status"] == RunStatus.SUCCEEDED.value else 1)


@app.command("stop")
def cmd_cancel(
    ctx: typer.Context,
    run_id: Annotated[
        str | None, typer.Argument(help="A run name (from `run`, `run -n` or `jobs`).")
    ] = None,
    ledger: _LedgerOpt = None,
    address: Annotated[str | None, typer.Option("--address")] = None,
) -> None:
    """Stop a run. A replica run's unfinished replicas wait; `run` again resumes it."""
    from . import replicas_cli

    root = replicas_cli.find_run(_need_name(run_id) if ledger is None else run_id, ledger)
    if root is not None:
        replicas_cli.stop_run(ctx, root.name, ledger=root, address=address)
        return
    if _root_opts(ctx).dry_run:
        _dry_run("cancel", False)
    try:
        result = job_cancel_payload(_need_name(run_id), address)
    except (RuntimeError, ConnectionError, OSError) as exc:
        _cli_fail(exc)
    print(f"stop requested: {result['run_id']}")


app.command("cancel", hidden=True)(cmd_cancel)


@app.command("list")
def cmd_list(
    ctx: typer.Context,
    address: Annotated[str | None, typer.Option("--address")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Your replica runs, then the other jobs on your cluster."""
    from . import replicas_cli

    as_json = as_json or _root_opts(ctx).json
    jobs: list[dict[str, Any]] = []
    error = None
    try:
        jobs = list(job_list_payload(address)["jobs"])
    except (RuntimeError, ConnectionError, OSError, ValueError) as exc:
        error = str(exc)
    jobs = [
        j
        for j in jobs
        if not (j.get("metadata") or {}).get("canfar_replicas")
        and not str(j.get("submission_id") or "").startswith(replicas_cli.JOB_PREFIX)
    ]
    if as_json:
        _print_json(jobs)
        return
    if replicas_cli._all_runs():
        print("Replica runs (canfar lab run -n):")
        replicas_cli.list_runs()
        print()
    if error:
        print(f"No cluster jobs listed: {error.split('. ')[0].rstrip('.')}.")
        return
    if not jobs:
        print("No jobs." if not replicas_cli._all_runs() else "No other jobs.")
        return
    print(f"{'RUN ID':<24} {'STATUS':<12} COMMAND")
    for job in jobs:
        rid = str(job.get("submission_id") or job.get("job_id") or "-")
        status = str(job.get("status") or "-")
        entry = str(job.get("entrypoint") or "")
        print(f"{rid:<24} {status:<12} {entry}")


# =====================================================================
# Cluster lifecycle commands (manager /api/v1)
# =====================================================================


def _manager_image(config: Any = None) -> str:
    explicit = os.environ.get("RAY_MANAGER_IMAGE", "").strip()
    if explicit:
        return explicit
    if config is not None and getattr(config, "manager_image", ""):
        from .cluster_config import expand_image

        return expand_image(config.manager_image)
    from canfar_workload.settings import ray_image

    return ray_image("ray-manager")


_MANAGER_SESSION_NAME = "raymgr"


def _requested_config(
    *,
    previous: Any,
    name: str | None,
    mode: str | None,
    pools: list[str] | None,
    pools_file: str | None,
    legacy: dict[str, int | None],
    idle_timeout_minutes: int | None,
    autoscaler_version: int | None,
    gcs_reconnect_timeout_s: int | None,
) -> Any:
    """The cluster config this start asks for, layered on the previous one."""
    from .cluster_config import ClusterConfig, load_pools_file
    from .pools import NodePool, default_pools, parse_pool_spec

    config = (
        ClusterConfig.from_dict(previous.to_dict()) if previous is not None else ClusterConfig()
    )
    if name:
        config.name = name
    if mode:
        config.mode = mode
    if idle_timeout_minutes is not None:
        config.idle_timeout_minutes = int(idle_timeout_minutes)
    if autoscaler_version is not None:
        config.autoscaler_version = int(autoscaler_version)
    if gcs_reconnect_timeout_s is not None:
        config.gcs_reconnect_timeout_s = int(gcs_reconnect_timeout_s)
    # None = not given; any given value applies, even one equal to a default.
    explicit_legacy = {k: v for k, v in legacy.items() if v is not None}
    if pools_file or pools:
        new_pools: dict[str, NodePool] = {}
        if pools_file:
            new_pools.update(load_pools_file(pools_file))
        for spec in pools or []:
            pool = parse_pool_spec(spec)
            new_pools[pool.name] = pool
        config.pools = new_pools
    elif explicit_legacy:
        # --cores/--ram/--gpus/--min-workers/--max-workers shape the `cpu` pool.
        base = config.pools.get("cpu") or default_pools()["cpu"]
        data = base.to_dict()
        data.pop("name")
        mapping = {
            "cores": "cores",
            "ram": "ram_gb",
            "gpus": "gpus",
            "min_workers": "min_workers",
            "max_workers": "max_workers",
        }
        for key, value in explicit_legacy.items():
            data[mapping[key]] = int(value)
        if "max_workers" in explicit_legacy and "min_workers" not in explicit_legacy:
            data["min_workers"] = min(data["min_workers"], data["max_workers"])
        elif "min_workers" in explicit_legacy and "max_workers" not in explicit_legacy:
            data["max_workers"] = max(data["min_workers"], data["max_workers"])
        config.pools = {"cpu": NodePool.from_dict("cpu", data)}
    config.validate()
    return config


def config_changes(previous: Any, config: Any) -> tuple[list[str], list[str]]:
    """``(live, restart)``: what changed between two cluster configs.

    *live* changes (pools, idle timeout) reach a running manager: Ray's
    autoscaler, v1 and v2, re-reads the YAML every update and the provider
    re-reads ``cluster.json``. *restart* changes (``shape_key``) need a new
    manager.
    """

    def show(value: Any) -> str:
        return json.dumps(value, sort_keys=True) if isinstance(value, (dict, list)) else str(value)

    live: list[str] = []
    old_pools = previous.to_dict()["pools"]
    new_pools = config.to_dict()["pools"]
    for name in sorted(set(old_pools) | set(new_pools)):
        if name not in old_pools:
            live.append(f"pool {name} added")
        elif name not in new_pools:
            live.append(f"pool {name} removed (its workers are deleted)")
        else:
            shown = {"max_workers": _max_label}
            diffs = [
                f"{key} {shown.get(key, show)(old_pools[name][key])} -> "
                f"{shown.get(key, show)(value)}"
                for key, value in new_pools[name].items()
                if old_pools[name].get(key) != value
            ]
            if diffs:
                live.append(f"pool {name}: " + ", ".join(diffs))
    if previous.idle_timeout_minutes != config.idle_timeout_minutes:
        live.append(
            f"idle_timeout_minutes {previous.idle_timeout_minutes} -> {config.idle_timeout_minutes}"
        )
    old_key, new_key = previous.shape_key(), config.shape_key()
    restart = [
        f"{key} {show(old_key[key]) or '(default)'} -> {show(value) or '(default)'}"
        for key, value in new_key.items()
        if old_key.get(key) != value
    ]
    return live, restart


def _running_jobs(address: str | None) -> list[str]:
    """Submission IDs of jobs still RUNNING/PENDING on the live cluster.

    Raises when the Jobs API cannot be asked: callers must not guess "none".
    """
    jobs = RayExecutor(address=address).list_jobs()
    return [
        str(j.get("submission_id") or j.get("job_id"))
        for j in jobs
        if str(j.get("status") or "").lower() in {"running", "pending"}
    ]


def cluster_start_payload(
    *,
    address: str | None = None,
    min_workers: int | None = None,
    max_workers: int | None = None,
    cores: int | None = None,
    ram: int | None = None,
    gpus: int | None = None,
    idle_timeout_minutes: int | None = None,
    timeout: int = 1800,
    pools: list[str] | None = None,
    pools_file: str | None = None,
    name: str | None = None,
    mode: str | None = None,
    autoscaler_version: int | None = None,
    gcs_reconnect_timeout_s: int | None = None,
    force: bool = False,
    progress: Any = None,
) -> dict[str, Any]:
    """Start (or update) the user's one autoscaling Ray cluster.

    Shared by ``canfar lab cluster start`` and the MCP ``cluster_start`` tool.
    Writes the cluster config (``~/.canfar/lab/ray/clusters/<name>/``), starts
    the ray-manager session when none is running, waits for /readyz, and
    returns the Jobs address + Dashboard URL as a JSON-safe dict.

    ``min_workers``/``max_workers``/``cores``/``ram``/``gpus`` reshape the
    ``cpu`` pool when given (None = leave the pools alone).

    Pool changes on a running cluster apply live (Ray re-reads the config).
    A manager is only replaced when its own settings change (image, mode,
    name, autoscaler version), and never while jobs run unless ``force``.

    The control lock covers the config write and the manager launch only:
    waiting for a Pending manager can take longer than the lock's staleness
    age, after which another session would break the lock and race this one.
    """
    from .pools import image_notes

    with _cluster_control_lock(), image_notes() as notes:
        started = _cluster_start_locked(
            address=address,
            legacy={
                "min_workers": min_workers,
                "max_workers": max_workers,
                "cores": cores,
                "ram": ram,
                "gpus": gpus,
            },
            idle_timeout_minutes=idle_timeout_minutes,
            timeout=timeout,
            pools=pools,
            pools_file=pools_file,
            name=name,
            mode=mode,
            autoscaler_version=autoscaler_version,
            gcs_reconnect_timeout_s=gcs_reconnect_timeout_s,
            force=force,
        )
    say = progress or (lambda _line: None)
    for note in notes:
        say(note)
    if started["created_manager"]:
        config = started["config"]
        say(
            f"started a {config.mode} ray-manager session ({_MANAGER_SESSION_NAME}); "
            "a new session usually takes 1-3 minutes"
        )
    result = _cluster_start_wait(address=address, timeout=timeout, progress=say, **started)
    if notes:
        result["notes"] = notes
    return result


def _cluster_start_locked(
    *,
    address: str | None,
    legacy: dict[str, int | None],
    idle_timeout_minutes: int | None,
    timeout: int,
    pools: list[str] | None,
    pools_file: str | None,
    name: str | None,
    mode: str | None,
    autoscaler_version: int | None,
    gcs_reconnect_timeout_s: int | None,
    force: bool,
) -> dict[str, Any]:
    """Write the config and launch/replace the manager — caller holds the lock."""
    from .cluster_config import load_cluster_config, save_cluster_config

    previous = load_cluster_config()
    config = _requested_config(
        previous=previous,
        name=name,
        mode=mode,
        pools=pools,
        pools_file=pools_file,
        legacy=legacy,
        idle_timeout_minutes=idle_timeout_minutes,
        autoscaler_version=autoscaler_version,
        gcs_reconnect_timeout_s=gcs_reconnect_timeout_s,
    )

    created_manager = False
    replaced_manager = False
    existing_manager = False
    if previous is not None:
        live_changes, manager_changes = config_changes(previous, config)
    else:
        live_changes, manager_changes = [], ["no cluster config yet (an older manager)"]
    if not address:
        try:
            from .canfar_ops import CanfarOps
        except ImportError as exc:
            raise RuntimeError("The canfar client is required to create a manager.") from exc

        ops = CanfarOps()
        manager = ops.find_manager()
        existing_manager = manager is not None
        # A manager that booted from an older CLI (no cluster.json) cannot
        # read pools; one whose own settings changed must be replaced.
        needs_new_manager = bool(existing_manager and manager_changes)
        if needs_new_manager:
            why = "; ".join(manager_changes)
            if not force:
                try:
                    busy = _running_jobs(None)
                except Exception as exc:  # noqa: BLE001 — unknown means "maybe busy"
                    raise RuntimeError(
                        f"This change needs a new ray-manager ({why}), and the running "
                        f"one's jobs cannot be listed ({exc}). Stop it first (`canfar lab "
                        "cluster stop`) or pass --force to replace it."
                    ) from exc
                if busy:
                    raise RuntimeError(
                        f"This change needs a new ray-manager ({why}), and the running "
                        f"cluster has {len(busy)} active job(s) ({', '.join(busy[:5])}) "
                        "that replacing it would kill. Wait for them, or pass --force. "
                        "Pool and idle-timeout changes alone apply to the running cluster."
                    )
            from .autoscaler import (
                destroy_autoscaler_workers,
                sweep_workers_until_quiet,
                wait_manager_gone,
            )
            from .dashboard import clear_persisted_connect_urls

            old_name = previous.name if previous is not None else None
            # Manager first: while its autoscaler runs it replaces deleted
            # workers. Then sweep until a create it had in flight has landed.
            mid = str((manager or {}).get("id") or "").strip()
            if mid:
                _destroy_manager_or_raise(ops, mid, why)
            if not mid or wait_manager_gone(ops, mid):
                sweep_workers_until_quiet(ops, cluster_name=old_name)
            else:
                destroy_autoscaler_workers(ops, cluster_name=old_name)
            clear_persisted_connect_urls()
            replaced_manager = True
            existing_manager = False

        save_cluster_config(config)
        if not existing_manager:
            from .dashboard import forget_head_record

            # The last manager's head.json would point clients at a dead pod
            # IP until the new manager writes its own.
            forget_head_record(config.name)
            if previous is not None and previous.name != config.name:
                forget_head_record(previous.name)
            _launch_manager(ops, config)
            created_manager = True
    else:
        save_cluster_config(config)
    return {
        "config": config,
        "created_manager": created_manager,
        "replaced_manager": replaced_manager,
        "existing_manager": existing_manager,
        "live_changes": live_changes if existing_manager else [],
        "manager_changes": manager_changes if replaced_manager else [],
    }


def _destroy_manager_or_raise(ops: Any, session_id: str, why: str) -> None:
    """Delete the manager being replaced; raise if it is still there.

    A second manager next to the first would run a second autoscaler over the
    same ``ray-as-*`` workers, so nothing else changes until this one is gone.
    """
    if ops.destroy(session_id):
        return
    status = "Unknown"
    with contextlib.suppress(Exception):
        status = ops.session_status(session_id)
    if status not in {"Running", "Pending"}:
        return  # already gone (or going)
    raise RuntimeError(
        f"This change needs a new ray-manager ({why}), but Skaha did not delete the "
        f"running one ({session_id}, {status}). Nothing was changed. Delete it with "
        f"`canfar delete {session_id}`, then run `canfar lab cluster start` again."
    )


def _cluster_start_wait(
    *,
    address: str | None,
    timeout: int,
    config: Any,
    created_manager: bool,
    replaced_manager: bool,
    existing_manager: bool,
    live_changes: list[str],
    manager_changes: list[str],
    progress: Any = None,
) -> dict[str, Any]:
    """Wait for the manager to answer and build the result (no lock held)."""
    say = progress or (lambda _line: None)
    from .cluster_config import expand_image
    from .dashboard import persist_connect_url, resolve_dashboard_url

    found = address or ""
    # *timeout* is wall-clock seconds for the whole wait: each poll below asks
    # Skaha (seconds on a busy day), so counting polls would overrun it.
    deadline = time.monotonic() + (timeout or 60)
    if not found:
        # A fresh manager is Pending until its image is pulled, and a headless
        # one has no address until it writes head.json. Poll for the caller's
        # whole timeout.
        poll_s = 5
        missing = 0
        while True:
            found = resolve_dashboard_url() or ""
            if found or time.monotonic() >= deadline:
                break
            # A manager that failed (bad image, no resources) is not Running or
            # Pending any more: say why instead of polling until the timeout.
            missing = missing + 1 if _manager_gone() else 0
            if missing >= 4:
                raise RuntimeError(_manager_failed_message())
            time.sleep(max(0.0, min(poll_s, deadline - time.monotonic())))
    if not found:
        raise RuntimeError(
            f"The ray-manager did not get an address within {timeout}s. "
            "`canfar ps` shows whether the raymgr session is still Pending; "
            "`canfar logs <id>` shows why it is not starting."
        )
    # Contributed: https://<skaha>/session/contrib/<id> (+ /dashboard for Jobs).
    # Headless: http://<head pod IP>:5000 (manager) and :8265 (Jobs/Dashboard).
    base = _manager_base_url(found)
    client = _manager_client(base)
    if created_manager or replaced_manager:
        say(f"manager session is up at {base}; waiting for Ray to start")
    # What is left of the timeout, but at least a short look at a live manager.
    ready_s = int(min(600, max(30, deadline - time.monotonic())))
    if not client.wait_ready(timeout_seconds=ready_s):
        raise RuntimeError(
            f"The ray-manager at {base} did not become ready. "
            "Its session log (`canfar logs <id>`) says why."
        )

    if base.startswith("https://"):
        manager_name = base.rstrip("/").rsplit("/", 1)[-1]
        persist_connect_url(manager_name or "default", base)

    status = client.status()
    jobs_url = _jobs_url_from_base(base)
    result: dict[str, Any] = {
        "cluster": config.name,
        "mode": config.mode,
        "manager_url": base,
        "jobs_address": jobs_url,
        "dashboard_url": jobs_url,
        "dashboard_hint": dashboard_hint(jobs_url),
        "cluster_phase": (status.get("cluster") or {}).get("phase"),
        "joined_workers": status.get("joined_workers", 0),
        "autoscaling": True,
        "pools": {
            pool.name: {
                "image": pool.image,
                "image_ref": expand_image(pool.image),
                "shape": pool.shapes()[0].describe(),
                "min_workers": pool.min_workers,
                "max_workers": pool.max_workers,
            }
            for pool in config.pools.values()
        },
        "cluster_config": str(config.config_path),
    }
    if replaced_manager:
        result["replaced_manager"] = True
        result["manager_changes"] = manager_changes
    elif created_manager:
        result["created_manager"] = True
    elif existing_manager:
        result["reused_manager"] = True
        result["live_changes"] = live_changes
        result["pools_updated_live"] = any(c.startswith("pool ") for c in live_changes)
    return result


def _manager_gone() -> bool:
    """True when Skaha lists no Running or Pending ray-manager session."""
    try:
        from .canfar_ops import CanfarOps

        return CanfarOps().find_manager() is None
    except Exception:  # noqa: BLE001 — cannot tell: keep waiting
        return False


def _manager_failed_message() -> str:
    """Why the ray-manager session ended before it was ready, as far as Skaha says."""
    detail = ""
    sid = ""
    try:
        from .canfar_ops import CanfarOps

        ops = CanfarOps()
        rows = [
            r
            for r in ops.list_sessions()
            if str(r.get("name") or "") == _MANAGER_SESSION_NAME
            and str(r.get("status") or "") not in {"Running", "Pending"}
        ]
        if rows:
            row = rows[-1]
            sid = str(row.get("id") or "")
            for key in ("statusMessage", "message", "reason", "exitCode"):
                if row.get(key) not in (None, ""):
                    detail = f"{row.get('status')}: {row[key]}"
                    break
            if not detail and sid:
                tail = (ops.session_logs(sid) or "").strip().splitlines()[-3:]
                detail = f"{row.get('status')}: " + (" | ".join(tail) or "no log")
    except Exception:  # noqa: BLE001 — the message is best effort
        pass
    where = f" `canfar logs {sid}` shows its log." if sid else ""
    return (
        "The ray-manager session stopped before it was ready"
        + (f" ({detail})" if detail else "")
        + f".{where} Fix the cause, then run `canfar lab cluster start` again."
    )


def dashboard_hint(url: str) -> str:
    """Where a person can open the dashboard at *url*."""
    if url.startswith("http://") and not url.startswith(("http://127.", "http://localhost")):
        return (
            "head pod address: open it from one of your CANFAR sessions "
            "(token: ~/.ray/auth_token), or at <your CANFAR Studio URL>/ray/"
        )
    return "open in a browser (log in with the token in ~/.ray/auth_token)"


def _jobs_url_from_base(base: str) -> str:
    """Jobs/Dashboard URL for a manager base URL (ingress or pod IP)."""
    base = base.rstrip("/")
    if base.startswith("http://") and base.endswith(":5000"):
        return base[: -len(":5000")] + ":8265"
    return base + "/dashboard"


def _launch_manager(ops: Any, config: Any) -> None:
    """Create the ray-manager session: contributed (web UI) or headless."""
    image = _manager_image(config)
    flexible = getattr(config, "manager_flexible", True)
    cores = None if flexible else config.manager_cores
    ram = None if flexible else config.manager_ram_gb
    if config.mode == "headless":
        # Headless: no interactive slot, no ingress. Clients reach the head
        # pod IP (head.json on /arc); Skaha passes env to headless sessions.
        ops.create_headless(
            name=_MANAGER_SESSION_NAME,
            image=image,
            cores=cores,
            ram=ram,
            cmd="/skaha/startup.sh",
            env={"RAY_MANAGER_MODE": "headless", "RAY_CLUSTER_ID": config.name},
        )
        return
    ops.create_contributed(name=_MANAGER_SESSION_NAME, image=image, cores=cores, ram=ram)


@cluster_app.command("start")
def cluster_cmd_start(
    ctx: typer.Context,
    pools: Annotated[
        list[str] | None,
        typer.Option(
            "--pool",
            help="Worker pool (repeat): a built-in (cpu, cpu-io, mem-xl, gpu) or "
            "NAME:cores=4,ram=16,max=8,image=improc,fixed. image: ray-worker (default), "
            "improc, specproc, or a full image:tag with Ray. Replaces the cluster's pools.",
        ),
    ] = None,
    pools_file: Annotated[
        Path | None,
        typer.Option("--pools-file", help="YAML/JSON file of pools ({pools: {name: {...}}})."),
    ] = None,
    name: Annotated[
        str | None, typer.Option("--name", help="Cluster name (one cluster per user).")
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option(
            "--mode",
            help="headless (default: no interactive-session slot; your sessions "
            "reach it by pod IP) or contributed (a Skaha URL and web UI, uses a slot).",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Replace a manager even if jobs are running."),
    ] = False,
    address: Annotated[
        str | None,
        typer.Option("--address", help="Manager connect URL or Jobs API URL."),
    ] = None,
    min_workers: Annotated[
        int | None,
        typer.Option("--min-workers", help="`cpu` pool: workers kept even when idle (0)."),
    ] = None,
    max_workers: Annotated[
        int | None,
        typer.Option("--max-workers", help="`cpu` pool: most workers (default: no maximum)."),
    ] = None,
    cores: Annotated[
        int | None, typer.Option("--cores", help="`cpu` pool: CPUs per worker (2).")
    ] = None,
    ram: Annotated[
        int | None, typer.Option("--ram", help="`cpu` pool: RAM GiB per worker (8).")
    ] = None,
    gpus: Annotated[
        int | None, typer.Option("--gpus", help="`cpu` pool: GPUs per worker (0).")
    ] = None,
    idle_timeout_minutes: Annotated[
        int | None,
        typer.Option(
            "--idle-timeout-minutes",
            help="Delete idle workers after this many minutes (default 5).",
        ),
    ] = None,
    autoscaler_version: Annotated[
        int | None,
        typer.Option("--autoscaler-version", help="Ray autoscaler: 1 (default) or 2."),
    ] = None,
    gcs_reconnect_timeout: Annotated[
        int | None,
        typer.Option(
            "--gcs-reconnect-timeout",
            help="Seconds workers survive a lost head before exiting (default 60).",
        ),
    ] = None,
    timeout: Annotated[int, typer.Option("--timeout", help="Wait timeout (seconds).")] = 1800,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Start your autoscaling Ray cluster, or change its pools.

    One cluster per user. Ray adds `ray-as-*` worker sessions per pool when
    jobs need them and deletes them when idle. Running it again with new
    pools updates the live cluster without restarting it.

    Examples:
      canfar lab cluster start
      canfar lab cluster start --pool cpu-io:max=16 --pool mem-xl
      canfar lab cluster start --pool cpu:image=specproc,max=4
      canfar lab cluster start --pools-file pools.yaml --mode contributed
    """
    import httpx

    as_json = as_json or _root_opts(ctx).json
    if _root_opts(ctx).dry_run:
        _dry_run("cluster start", as_json)
    try:
        result = cluster_start_payload(
            address=address,
            min_workers=min_workers,
            max_workers=max_workers,
            cores=cores,
            ram=ram,
            gpus=gpus,
            idle_timeout_minutes=idle_timeout_minutes,
            timeout=timeout,
            pools=pools,
            pools_file=str(pools_file) if pools_file else None,
            name=name,
            mode=mode,
            autoscaler_version=autoscaler_version,
            gcs_reconnect_timeout_s=gcs_reconnect_timeout,
            force=force,
            progress=None
            if as_json
            else lambda line: print(
                f"{time.strftime('%H:%M:%S')}  {line}", file=sys.stderr, flush=True
            ),
        )
    except (RuntimeError, ValueError, OSError, httpx.HTTPError) as exc:
        _cli_fail(exc)
    if as_json:
        _print_json(result)
    else:
        print(f"cluster:     {result['cluster']} ({result['mode']} manager)")
        print(f"manager:     {result['manager_url']}")
        print(f"jobs:        {result['jobs_address']}")
        print(f"dashboard:   {result['dashboard_url']}")
        print(f"             {result['dashboard_hint']}")
        for pool_name, pool in result["pools"].items():
            print(
                f"pool {pool_name:<8} {pool['shape']:<18} "
                f"{pool['min_workers']}-{_max_label(pool['max_workers'])} workers  {pool['image']}"
            )
        if result.get("replaced_manager"):
            print("manager replaced: " + "; ".join(result.get("manager_changes") or []))
        elif result.get("reused_manager"):
            changes = result.get("live_changes") or []
            if changes:
                print("applied to the running cluster (Ray picks it up within ~10 s):")
                for change in changes:
                    print(f"  {change}")
            else:
                print("no changes: the cluster is already running with these settings")
        # Hint for the caller's shell (a CLI cannot export into its parent).
        print(f"export CANFAR_RAY_JOBS_ADDRESS={shlex.quote(str(result['jobs_address']))}")
    raise typer.Exit(0)


def cluster_status_payload(address: str | None = None) -> dict[str, Any]:
    """Cluster status (manager /api/v1/status) — CLI + MCP shared.

    Adds the provider's ``autoscaler-status.json`` from /arc when the manager
    payload lacks it, so launch errors show even from an older manager.
    """
    from .cluster_config import load_cluster_config

    payload = _cluster_payload_from(address)
    config = None
    try:
        config = load_cluster_config()
    except ValueError:
        config = None
    if config is not None:
        payload.setdefault("cluster_name", config.name)
        payload.setdefault("mode", config.mode)
    if not (payload.get("autoscaler") or {}).get("pools"):
        from .autoscaler import read_autoscaler_status

        local = read_autoscaler_status(config) if config is not None else None
        if local:
            payload["autoscaler"] = local
    return payload


def _ago(ts: Any) -> str:
    try:
        seconds = max(0, int(time.time() - float(ts)))
    except (TypeError, ValueError):
        return ""
    return f"{seconds}s" if seconds < 120 else f"{seconds // 60}m"


def _print_autoscaler(auto: dict[str, Any]) -> None:
    pools = auto.get("pools") or {}
    if auto.get("list_error"):
        print(f"autoscaler:   {auto['list_error']}")
    for name, pool in pools.items():
        ages = pool.get("pending_ages_s") or []
        unsure = int(pool.get("unconfirmed") or 0)
        notes = [f"oldest {max(ages) // 60}m"] if ages else []
        if unsure:
            notes.append(f"{unsure} unconfirmed")
        pending = int(pool.get("pending") or 0) + unsure
        print(
            f"  pool {name:<8} {pool.get('shape', ''):<18} running {pool.get('running', 0)}"
            f"  starting {pool.get('starting', 0)}  pending {pending}"
            + (f" ({', '.join(notes)})" if notes else "")
            + f"  max {_max_label(pool.get('max_workers', '?'))}"
        )
        counters = {
            "launched": pool.get("launched_total", 0),
            "failed": pool.get("failed_total", 0),
            "refused": pool.get("launch_errors_total", 0),
            "oom": pool.get("oom_kills", 0),
        }
        if any(counters.values()):
            print("       " + "  ".join(f"{k} {v}" for k, v in counters.items()))
        if pool.get("image"):
            print(f"       image {pool['image']}")
        if pool.get("blocked"):
            print(f"       BLOCKED: {pool['blocked']}")
        elif pool.get("backoff_s"):
            print(
                f"       backing off {pool['backoff_s']}s after "
                f"{pool.get('consecutive_failures', 0)} refused launch(es), "
                f"{pool.get('failed_streak', 0)} failed worker(s)"
            )
        if pool.get("last_error"):
            when = _ago(pool.get("last_error_at"))
            print(f"       last error{f' ({when} ago)' if when else ''}: {pool['last_error']}")
    for err in (auto.get("errors") or [])[-3:]:
        if err.get("pool") not in pools:
            print(f"  error: {err.get('error')}")


@cluster_app.command("status")
def cluster_cmd_status(
    ctx: typer.Context,
    address: Annotated[str | None, typer.Option("--address")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """See if the cluster is up, its pools, launch errors, and the Dashboard URL."""
    import httpx

    as_json = as_json or _root_opts(ctx).json
    try:
        payload = cluster_status_payload(address)
    except (RuntimeError, OSError, ValueError, httpx.HTTPError) as exc:
        # Unreachable manager, HTTP error, or a non-JSON (login) page.
        _cli_fail(exc)
    if as_json:
        _print_json(payload)
        return
    name = payload.get("cluster_name") or payload.get("cluster_id") or "?"
    mode = payload.get("mode")
    print(f"cluster:      {name}" + (f" ({mode} manager)" if mode else ""))
    if payload.get("manager_url"):
        print(f"manager:      {payload['manager_url']}")
    if payload.get("dashboard_url"):
        print(f"dashboard:    {payload['dashboard_url']}")
        print(f"              {dashboard_hint(str(payload['dashboard_url']))}")
    if payload.get("ray_address"):
        print(f"ray address:  {payload['ray_address']}")
    if payload.get("ray_nodes_error"):
        print(f"ray nodes:    unknown: {payload['ray_nodes_error']}")
    else:
        print(f"ray nodes:    {payload.get('ray_nodes_alive', '?')} alive (head included)")
    auth = payload.get("auth") or {}
    if auth.get("authenticated"):
        print("canfar login: ok (the manager can start workers)")
    else:
        why = auth.get("message") or "run `canfar login`"
        print(f"canfar login: MISSING on the manager, so it cannot start workers: {why}")
    phase = (payload.get("cluster") or {}).get("phase")
    if phase and phase != "Idle":
        print(f"phase:        {phase}")
    if (payload.get("autoscaler") or {}).get("pools"):
        print("pools:")
        _print_autoscaler(payload["autoscaler"])
    for w in payload.get("workers") or []:
        print(
            f"  worker {w.get('name')}: {w.get('phase')} joined={w.get('ray_joined')} "
            f"ip={w.get('worker_ip') or '-'}"
        )


def cluster_pools_payload() -> dict[str, Any]:
    """Built-in pools and the active cluster's pools — CLI + MCP shared."""
    from .cluster_config import expand_image, load_cluster_config
    from .pools import BUILTIN_POOLS, pool_resource_name

    def row(pool: Any) -> dict[str, Any]:
        return {
            "image": pool.image,
            "image_ref": expand_image(pool.image),
            "shapes": [s.describe() for s in pool.shapes()],
            "gpus": pool.gpus,
            "min_workers": pool.min_workers,
            "max_workers": pool.max_workers,
            "max_pending": pool.max_pending,
            "pending_minutes": pool.pending_minutes,
            "resource": pool_resource_name(pool.name),
            "resources": dict(pool.resources),
            "labels": pool.ray_labels(),
        }

    config = load_cluster_config()
    return {
        "builtin": {name: row(pool) for name, pool in BUILTIN_POOLS.items()},
        "cluster": config.name if config else None,
        "pools": {name: row(pool) for name, pool in config.pools.items()} if config else {},
    }


@cluster_app.command("pools")
def cluster_cmd_pools(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """List built-in pools and your cluster's pools (how to target each one)."""
    as_json = as_json or _root_opts(ctx).json
    payload = cluster_pools_payload()
    if as_json:
        _print_json(payload)
        return
    for title, rows in (
        ("cluster " + str(payload["cluster"]), payload["pools"]),
        ("built-in", payload["builtin"]),
    ):
        if not rows:
            continue
        print(f"{title}:")
        for pool_name, pool in rows.items():
            print(
                f"  {pool_name:<8} {' -> '.join(pool['shapes']):<40} "
                f"{pool['min_workers']}-{_max_label(pool['max_workers'])}  {pool['image']}  "
                f"resources={{'{pool['resource']}': 1}}"
            )


def cluster_stop_payload() -> dict[str, Any]:
    """Tear down the whole cluster — workers and manager — CLI + MCP shared.

    Deletes the ray-manager session first (its autoscaler replaces workers
    deleted while it runs), waits for it to go, then deletes this user's
    ``ray-as-*`` worker sessions until none has appeared for a quiet period
    (a create in flight when the manager died lands seconds later), plus the
    fixed workers an older manager tracked by session ID. It never calls the
    manager's own stop API. The cluster config (pools) stays, so the next
    ``cluster start`` reuses it. Runs under the control lock so a concurrent
    start/stop from another session sharing this home cannot interleave.
    Returns a JSON-safe dict.
    """
    with _cluster_control_lock():
        return _cluster_stop_locked()


def _cluster_stop_locked() -> dict[str, Any]:
    """Cluster teardown body — caller holds the control lock."""
    from .autoscaler import (
        destroy_autoscaler_workers,
        sweep_workers_until_quiet,
        wait_manager_gone,
    )
    from .dashboard import clear_persisted_connect_urls

    try:
        from .canfar_ops import CanfarOps
    except ImportError as exc:
        raise RuntimeError("The canfar client is required to tear down the manager.") from exc

    ops = CanfarOps()
    manager = ops.find_manager()
    mid = str((manager or {}).get("id") or "").strip()
    destroyed_manager = False
    manager_gone = manager is None
    detail: str | None = None
    error: str | None = None
    if mid:
        destroyed_manager = bool(ops.destroy(mid))
        if destroyed_manager:
            manager_gone = wait_manager_gone(ops, mid)
            if not manager_gone:
                error = (
                    f"the ray-manager session {mid} was still up after it was deleted; "
                    "workers it starts now may be left behind (run `canfar lab cluster "
                    "stop` again)"
                )
        else:
            detail = ops.session_failure_detail(mid)
    if destroyed_manager and manager_gone:
        destroyed_autoscaler = sweep_workers_until_quiet(ops)
    else:
        # No manager (one pass for leftovers), or one that would replace
        # what is deleted: a quiet period would never come.
        destroyed_autoscaler = destroy_autoscaler_workers(ops)
    destroyed_fixed = _stop_fixed_workers(ops, manager_id=mid)
    cleared = clear_persisted_connect_urls()
    from .dashboard import forget_head_record

    forget_head_record()
    return {
        "stopped_cluster": destroyed_manager and manager_gone,
        "manager_found": bool(manager),
        "destroyed_manager": destroyed_manager,
        "destroyed_autoscaler_workers": destroyed_autoscaler,
        "destroyed_fixed_workers": destroyed_fixed,
        "cleared_state": cleared,
        "error": error,
        "detail": detail,
    }


def _stop_fixed_workers(ops: Any, *, manager_id: str) -> list[str]:
    """Delete the fixed ``ray-w-*`` workers an older manager tracked.

    Only the exact session IDs in that manager's ``state.json`` (its cluster
    ID is the cluster name, or ``mgr-<session>`` without a cluster config),
    so nothing else of the user's is touched. Marks that state Stopped.
    """
    from .cluster_config import active_cluster_name
    from .state_store import StateStore
    from .workers import destroy_all_workers

    ids = [active_cluster_name() or "default"]
    if manager_id:
        ids.append(f"mgr-{manager_id}")
    deleted: list[str] = []
    for cluster_id in dict.fromkeys(ids):
        store = StateStore(cluster_id)
        if not store.state_path.is_file():
            continue
        try:
            results = destroy_all_workers(canfar=ops, store=store, include_terminal=True)
            deleted.extend(str(r["session_id"]) for r in results if r.get("destroyed"))
            state = store.load()
            if state is not None:
                for worker in state.workers:
                    worker.phase = "Stopped"
                state.phase = "Stopped"
                store.save(state)
        except Exception as exc:  # noqa: BLE001 — the rest of the teardown still runs
            print(f"warning: fixed workers of {cluster_id}: {exc}", file=sys.stderr)
    return deleted


@cluster_app.command("stop")
def cluster_cmd_stop(
    ctx: typer.Context,
    address: Annotated[
        str | None, typer.Option("--address", hidden=True, help="Ignored (kept for scripts).")
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Do not ask first.")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Stop the cluster: destroy the manager, then every worker session."""
    del address  # stop works through Skaha, never the manager's API
    as_json = as_json or _root_opts(ctx).json
    if _root_opts(ctx).dry_run:
        _dry_run("cluster stop", as_json)
    if not (yes or _root_opts(ctx).yes):
        if not sys.stdin.isatty():
            _cli_fail(RuntimeError("cluster stop destroys all workers and the manager: pass --yes"))
        if not typer.confirm("Destroy every worker session and the manager?"):
            raise typer.Exit(1)
    try:
        payload = cluster_stop_payload()
    except RuntimeError as exc:
        _cli_fail(exc)
    if as_json:
        _print_json(payload)
        return
    workers = len(payload.get("destroyed_autoscaler_workers") or [])
    workers += len(payload.get("destroyed_fixed_workers") or [])
    if not payload["manager_found"]:
        print("no ray-manager was running")
        print(f"deleted {workers} leftover worker session(s)" if workers else "nothing to stop")
        raise typer.Exit(0)
    if payload["destroyed_manager"]:
        print("deleted the ray-manager session")
        print(f"deleted {workers} worker session(s)")
        if payload.get("error"):
            print(f"warning: {payload['error']}", file=sys.stderr)
    else:
        print("could not destroy the manager session", file=sys.stderr)
        if payload.get("detail"):
            print(payload["detail"], file=sys.stderr)
        raise typer.Exit(1)


# =====================================================================
# Autoscaler commands
# =====================================================================


@autoscaler_app.command("manager-env")
def autoscaler_cmd_manager_env(
    legacy_env: Annotated[
        Path | None,
        typer.Option("--legacy-env", help="Old ray-manager.env to convert when no config."),
    ] = None,
) -> None:
    """Print KEY=VALUE lines for the manager startup (from the active cluster).

    Writes the cluster's autoscaler YAML first, stamped with this image's Ray
    version. Exits 1 when the user has no cluster config (and no legacy env).
    """
    from .cluster_config import (
        legacy_env_config,
        load_cluster_config,
        manager_env_lines,
        save_cluster_config,
        write_autoscaling_yaml,
    )
    from .settings import _default_ray_version

    config = load_cluster_config()
    if config is None and legacy_env is not None and legacy_env.is_file():
        config = legacy_env_config(legacy_env)
        if config is not None:
            save_cluster_config(config, ray_version=_default_ray_version())
    if config is None:
        raise typer.Exit(1)
    write_autoscaling_yaml(config, ray_version=_default_ray_version())
    print("\n".join(manager_env_lines(config)))


@autoscaler_app.command("write-config")
def autoscaler_cmd_write_config(
    path: Annotated[Path, typer.Option("--path", help="Output YAML path.")],
    cluster_name: Annotated[str, typer.Option("--cluster-name", help="Ray cluster name.")],
    workers: Annotated[int, typer.Option("--workers", help="Initial min_workers.")] = 0,
    max_workers: Annotated[int, typer.Option("--max-workers", help="Autoscaler ceiling.")] = 8,
    cores: Annotated[int, typer.Option("--cores", help="CPUs per worker session.")] = 1,
    ram_gb: Annotated[int, typer.Option("--ram-gb", help="RAM GiB per worker session.")] = 4,
    gpus: Annotated[int, typer.Option("--gpus", help="GPUs per worker session.")] = 0,
    worker_image: Annotated[str | None, typer.Option("--worker-image")] = None,
    ray_version: Annotated[str | None, typer.Option("--ray-version")] = None,
    ray_head_port: Annotated[int, typer.Option("--ray-head-port")] = 6379,
    heartbeat_path: Annotated[str | None, typer.Option("--heartbeat-path")] = None,
    spill_dir: Annotated[str | None, typer.Option("--spill-dir")] = None,
    idle_timeout_minutes: Annotated[
        int | None,
        typer.Option(
            "--idle-timeout-minutes",
            help="Idle workers are terminated after this many minutes (default: env "
            "RAY_AUTOSCALING_IDLE_TIMEOUT_MINUTES or 5).",
        ),
    ] = None,
    flexible: Annotated[
        bool, typer.Option("--flexible", help="Flexible (not fixed) worker sessions.")
    ] = False,
) -> None:
    """Write a one-pool autoscaler YAML (older managers without cluster.json).

    Feed the file to `ray start --head --autoscaling-config=<path>` on the
    manager head. Most users should `cluster start` instead, which writes a
    YAML per cluster with typed pools.

    Example:
      canfar-lab autoscaler write-config --path /tmp/autoscaling.yaml \\
          --cluster-name default --max-workers 8 --cores 2 --ram-gb 8
    """
    from .autoscaler import write_autoscaling_config

    out = write_autoscaling_config(
        path=path,
        cluster_name=cluster_name,
        worker_count=workers,
        max_workers=max_workers,
        cores=cores,
        ram_gb=ram_gb,
        gpus=gpus,
        worker_image=worker_image,
        ray_version=ray_version,
        ray_head_port=ray_head_port,
        heartbeat_path=heartbeat_path,
        spill_dir=spill_dir,
        idle_timeout_minutes=idle_timeout_minutes,
        flexible=flexible,
    )
    print(out)


# =====================================================================
# Dashboard commands
# =====================================================================


def dashboard_url_payload(address: str | None = None) -> str:
    """Resolve the Ray Dashboard / Jobs URL — CLI + MCP shared.

    Raises RuntimeError when nothing is resolvable.
    """
    from .dashboard import resolve_dashboard_url

    url = resolve_dashboard_url(address)
    if not url:
        raise RuntimeError(
            "No dashboard URL resolvable. Start a ray-manager session and run "
            "`canfar lab cluster start` first."
        )
    return url


@dashboard_app.command("url")
def dashboard_cmd_url(
    ctx: typer.Context,
    address: Annotated[str | None, typer.Option("--address")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Print the Ray Dashboard URL for the current cluster."""
    as_json = as_json or _root_opts(ctx).json
    try:
        url = dashboard_url_payload(address)
    except RuntimeError as exc:
        _cli_fail(exc)
    if as_json:
        _print_json({"dashboard_url": url})
    else:
        print(url)


@dashboard_app.command("proxy")
def dashboard_cmd_proxy(
    port: Annotated[int, typer.Option("--port", help="Local port to bind.")] = 9000,
    address: Annotated[str | None, typer.Option("--address")] = None,
    host: Annotated[str, typer.Option("--host")] = "127.0.0.1",
) -> None:
    """Local proxy so a notebook or marimo cell can embed the Ray Dashboard.

    Example:
      canfar lab cluster dashboard proxy --port 9000
      then <iframe src="http://127.0.0.1:9000/">
    """
    from .dashboard import DashboardProxy, resolve_dashboard_url

    url = resolve_dashboard_url(address)
    if not url:
        raise typer.BadParameter(
            "No dashboard URL resolvable (see `canfar lab cluster dashboard`)."
        )
    if url.endswith("/dashboard"):
        url = url[: -len("/dashboard")] + "/"
    elif not url.endswith("/"):
        url += "/"

    proxy = DashboardProxy(url, host=host, port=port)
    proxy.start()
    print(f"Ray Dashboard proxy: {proxy.url}")
    print(f"upstream:            {url}")
    print("Press Ctrl-C to stop.")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        proxy.stop()


@mcp_app.command("serve")
def mcp_cmd_serve() -> None:
    """Serve cluster and job tools over stdio for agents.

    Tools: cluster start/status/pools/stop, dashboard URL, job
    run/submit/list/status/logs/wait/cancel, a jobs report, this session's
    resources and astronomy data. Same functions as the CLI.

        canfar-lab mcp serve
    """
    from .mcp import serve_stdio

    raise typer.Exit(serve_stdio())


@dashboard_app.command("iframe")
def dashboard_cmd_iframe(
    address: Annotated[str | None, typer.Option("--address")] = None,
    height: Annotated[int, typer.Option("--height")] = 900,
) -> None:
    """Print an HTML iframe that embeds the Ray Dashboard (for a notebook cell)."""
    from .dashboard import dashboard_iframe_html, resolve_dashboard_url

    url = resolve_dashboard_url(address)
    if not url:
        raise typer.BadParameter(
            "No dashboard URL resolvable (see `canfar lab cluster dashboard`)."
        )
    print(dashboard_iframe_html(url, height=height))


@dashboard_app.callback(invoke_without_command=True)
def dashboard_default(ctx: typer.Context) -> None:
    """Print the Ray Dashboard URL when no subcommand is given."""
    if ctx.invoked_subcommand is not None:
        return
    dashboard_cmd_url(None, address=None, as_json=False)


jobs_app = typer.Typer(
    name="jobs",
    help="Your runs and Ray jobs: list (the default), status, logs, wait, stop.",
    invoke_without_command=True,
    add_completion=False,
)
jobs_app.command("list")(cmd_list)
jobs_app.command("status")(cmd_status)
jobs_app.command("logs")(cmd_logs)
jobs_app.command("wait")(cmd_wait)
jobs_app.command("stop")(cmd_cancel)
jobs_app.command("cancel", hidden=True)(cmd_cancel)
jobs_app.command("submit")(cmd_submit)


@jobs_app.callback()
def _jobs_default(ctx: typer.Context) -> None:
    """`canfar lab jobs` alone lists them."""
    if ctx.invoked_subcommand is None:
        ctx.invoke(cmd_list, ctx=ctx, address=None, as_json=False)


def _fanout_setup(manifest_path: Path, ledger_dir: Path | None) -> tuple[Any, Any]:
    from canfar_workload.fanout import Ledger, default_ledger_dir, load_manifest

    try:
        manifest = load_manifest(manifest_path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise typer.Exit(2) from exc
    ledger = Ledger(ledger_dir or default_ledger_dir(manifest.name)).load()
    return manifest, ledger


def _max_label(value: Any) -> str:
    from .pools import max_label

    return max_label(value)


def _fanout_line(counts: dict[str, int], total: int) -> str:
    order = ("done", "running", "pending", "launching", "queued", "failed")
    parts = [f"{k} {counts.get(k, 0)}" for k in order]
    return f"{time.strftime('%H:%M:%S')}  " + "  ".join(parts) + f"  of {total}"


@fanout_app.command("run")
def fanout_cmd_run(
    ctx: typer.Context,
    manifest_path: Annotated[Path, typer.Argument(help="Manifest YAML/JSON (units, image, args).")],
    ledger: Annotated[
        Path | None,
        typer.Option("--ledger", help="Ledger dir (default ~/.canfar/lab/fanout/<name>)."),
    ] = None,
    max_active: Annotated[
        int | None,
        typer.Option("--max-active", min=1, help="Override the manifest's max_active."),
    ] = None,
    once: Annotated[bool, typer.Option("--once", help="One supervisor step, then exit.")] = False,
    poll: Annotated[float, typer.Option("--poll", help="Seconds between steps.")] = 30.0,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Print the session names and args; launch nothing.")
    ] = False,
) -> None:
    """Launch and supervise one headless session per unit until all finish.

    Safe to stop and run again: done units are skipped and live sessions are
    re-attached from the ledger. One supervisor per ledger: a second
    `fanout run` on it, from any session, is refused while the first runs.
    """
    from canfar_workload.fanout import FanoutBusy, Ledger, SupervisorLease, session_name

    manifest, led = _fanout_setup(manifest_path, ledger)
    if max_active:
        manifest.max_active = max_active
    if dry_run or _root_opts(ctx).dry_run:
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
    # One supervisor per ledger: a second one would launch every queued unit again.
    lease = SupervisorLease(led.root, stale_after_s=max(300.0, 5 * poll))
    try:
        lease.acquire()
        # Re-read: a supervisor that just stopped may have saved after we loaded.
        _fanout_supervise(manifest, Ledger(led.root).load(), lease, once=once, poll=poll)
    except FanoutBusy as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise typer.Exit(1) from exc
    finally:
        lease.release()


def _fanout_supervise(manifest: Any, led: Any, lease: Any, *, once: bool, poll: float) -> None:
    from canfar_workload.canfar_ops import CanfarOps
    from canfar_workload.fanout import Fanout

    if led.cancel_requested():
        print(f"clearing the cancel request in {led.root}")
        led.clear_cancel()
    fan = Fanout(manifest, led, CanfarOps(), lease=lease)
    total = len(manifest.units)
    print(
        f"fanout {manifest.name}: {total} units, max {manifest.max_active} active, "
        f"image {fan.image}, ledger {led.root}"
    )
    if once:
        print(_fanout_line(fan.step(), total))
        return
    counts = fan.run(
        poll_s=poll, on_step=lambda c: print(_fanout_line(c, total), flush=True), lease=lease
    )
    if fan.cancelled():
        print("cancelled; run again to resume", file=sys.stderr)
        raise typer.Exit(1)
    if counts.get("failed"):
        print(f"{counts['failed']} unit(s) failed; see {led.root}/ledger.json", file=sys.stderr)
        raise typer.Exit(1)


@fanout_app.command("status")
def fanout_cmd_status(
    ctx: typer.Context,
    manifest_path: Annotated[Path, typer.Argument(help="The manifest the run used.")],
    ledger: Annotated[Path | None, typer.Option("--ledger")] = None,
    as_json: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Counts per state and the failed units with their last error."""
    manifest, led = _fanout_setup(manifest_path, ledger)
    if as_json or _root_opts(ctx).json:
        from dataclasses import asdict

        _print_json(
            {
                "meta": led.meta,
                "counts": led.counts(),
                "units": {k: asdict(v) for k, v in led.units.items()},
            }
        )
        return
    print(_fanout_line(led.counts(), len(manifest.units)))
    for uid, st in sorted(led.units.items()):
        if st.status == "failed" or (st.last_error and st.status != "done"):
            print(f"  {uid:<24} {st.status:<8} attempts {st.attempts}  {st.last_error or ''}")


@fanout_app.command("cancel")
def fanout_cmd_cancel(
    ctx: typer.Context,
    manifest_path: Annotated[Path, typer.Argument(help="The manifest the run used.")],
    ledger: Annotated[Path | None, typer.Option("--ledger")] = None,
) -> None:
    """Stop this fanout: delete its live sessions and stop a running supervisor.

    Units go back to queued; `fanout run` resumes them.
    """
    from canfar_workload.canfar_ops import CanfarOps
    from canfar_workload.fanout import Fanout

    manifest, led = _fanout_setup(manifest_path, ledger)
    if _root_opts(ctx).dry_run:
        _dry_run(
            f"cancel fanout {manifest.name}: delete its live fo-{manifest.name}-* sessions", False
        )
    deleted = Fanout(manifest, led, CanfarOps()).cancel()
    print(f"deleted {len(deleted)} session(s)")


def register(parent: typer.Typer, *, jobs_as: str = "jobs") -> None:
    """Mount cluster/job commands on the CLI.

    Job verbs that would collide with session ``status`` go under ``jobs_as``.
    ``run`` stays a top-level command.
    """
    parent.add_typer(cluster_app, name="cluster")
    parent.add_typer(fanout_app, name="fanout")
    parent.add_typer(autoscaler_app, name="autoscaler", hidden=True)
    parent.add_typer(mcp_app, name="mcp", hidden=True)
    parent.command("run", context_settings=_RUN_CONTEXT)(cmd_run)
    parent.add_typer(jobs_app, name=jobs_as)


if __name__ == "__main__":
    app()

"""Minimal MCP (Model Context Protocol) server over stdio for Ray cluster ops
and astronomy data.

Exposes cluster lifecycle, jobs, this session's own resources, and a
markdown job report so agents can start workers, run programs, and report
on them with the same functions as the CLI. Cluster tools need the
canfar client. Job tools need Ray (a ray-manager image, or Ray in this
venv). Astronomy data tools (name resolution, TAP, CADC, VOSpace, ADS,
arXiv) live in :mod:`canfar_workload.astro_data`.

Transport: MCP stdio — newline-delimited JSON-RPC 2.0 messages on stdin/stdout.
Deliberately zero-dependency (stdlib ``json`` only) to keep lean images lean;
the protocol surface is just ``initialize`` / ``notifications/initialized`` /
``ping`` / ``tools/list`` / ``tools/call``.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from canfar_workload import __version__
from canfar_workload.astro_data import TOOLS as ASTRO_DATA_TOOLS
from canfar_workload.cli import (
    cluster_start_payload,
    cluster_status_payload,
    dashboard_url_payload,
    job_cancel_payload,
    job_list_payload,
    job_logs_payload,
    job_run_payload,
    job_status_payload,
    job_submit_payload,
    job_wait_payload,
)

PROTOCOL_VERSION = "2024-11-05"
# Client-negotiated versions with an identical tools surface: echo the client's
# requested version when known so newer MCP clients (2025-03-26/2025-06-18)
# don't reject the server, else fall back to the base version.
_SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
SERVER_INFO = {"name": "astroai", "version": __version__}

# JSON-RPC 2.0 error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


def _json_result(msg_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _json_error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


# ---------------------------------------------------------------------------
# Tool registry
# ---------------------------------------------------------------------------


def _env_items(args: dict[str, Any]) -> list[str] | None:
    env = args.get("env")
    if env is None:
        return None
    if isinstance(env, dict):
        return [f"{key}={value}" for key, value in env.items()]
    if isinstance(env, list):
        return [str(item) for item in env]
    raise ValueError("env must be an object of KEY: VALUE")


def _str_list(value: Any, name: str) -> list[str] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise ValueError(f"{name} must be a list of strings")
    return [str(item) for item in value]


def _opt_int(args: dict[str, Any], key: str) -> int | None:
    return None if args.get(key) is None else int(args[key])


def _tool_cluster_start(args: dict[str, Any]) -> dict[str, Any]:
    return cluster_start_payload(
        address=args.get("address"),
        min_workers=_opt_int(args, "min_workers"),
        max_workers=_opt_int(args, "max_workers"),
        cores=_opt_int(args, "cores"),
        ram=_opt_int(args, "ram"),
        gpus=_opt_int(args, "gpus"),
        idle_timeout_minutes=_opt_int(args, "idle_timeout_minutes"),
        timeout=int(args.get("timeout", 1800)),
        pools=_str_list(args.get("pools"), "pools"),
        pools_file=args.get("pools_file"),
        name=args.get("name"),
        mode=args.get("mode"),
        autoscaler_version=_opt_int(args, "autoscaler_version"),
        gcs_reconnect_timeout_s=_opt_int(args, "gcs_reconnect_timeout_s"),
        force=bool(args.get("force", False)),
    )


def _tool_cluster_pools(args: dict[str, Any]) -> dict[str, Any]:
    from canfar_workload.cli import cluster_pools_payload

    del args
    return cluster_pools_payload()


def _tool_cluster_status(args: dict[str, Any]) -> dict[str, Any]:
    return cluster_status_payload(args.get("address"))


def _tool_cluster_stop(args: dict[str, Any]) -> dict[str, Any]:
    from canfar_workload.cli import cluster_stop_payload

    del args
    return cluster_stop_payload()


def _tool_dashboard_url(args: dict[str, Any]) -> dict[str, Any]:
    url = dashboard_url_payload(args.get("address"))
    return {"dashboard_url": url}


def _tool_job_run(args: dict[str, Any]) -> dict[str, Any]:
    script = args.get("script")
    if not script:
        raise ValueError("script is required")
    return job_run_payload(
        str(script),
        address=args.get("address"),
        cpus=float(args.get("cpus", 0.0)),
        memory=args.get("memory"),
        gpus=float(args.get("gpus", 0.0)),
        args=_str_list(args.get("args"), "args"),
        env=_env_items(args),
        timeout=None if args.get("timeout") is None else float(args["timeout"]),
        working_directory=args.get("cwd"),
        run_id=args.get("run_id"),
        inputs=_str_list(args.get("inputs"), "inputs"),
        outputs=_str_list(args.get("outputs"), "outputs"),
    )


def _tool_job_submit(args: dict[str, Any]) -> dict[str, Any]:
    import shlex

    cmd = args.get("cmd")
    if not cmd:
        raise ValueError("cmd is required")
    return job_submit_payload(
        tuple(shlex.split(str(cmd))),
        address=args.get("address"),
        cpus=float(args.get("cpus", 0.0)),
        memory=args.get("memory"),
        gpus=float(args.get("gpus", 0.0)),
        env=_env_items(args),
        timeout=None if args.get("timeout") is None else float(args["timeout"]),
        working_directory=args.get("cwd"),
        run_id=args.get("run_id"),
        inputs=_str_list(args.get("inputs"), "inputs"),
        outputs=_str_list(args.get("outputs"), "outputs"),
        wait=bool(args.get("wait", False)),
    )


def _tool_job_status(args: dict[str, Any]) -> dict[str, Any]:
    run_id = args.get("run_id")
    if not run_id:
        raise ValueError("run_id is required")
    return job_status_payload(str(run_id), args.get("address"))


def _tool_job_logs(args: dict[str, Any]) -> dict[str, Any]:
    run_id = args.get("run_id")
    if not run_id:
        raise ValueError("run_id is required")
    return job_logs_payload(str(run_id), args.get("address"))


def _tool_job_cancel(args: dict[str, Any]) -> dict[str, Any]:
    run_id = args.get("run_id")
    if not run_id:
        raise ValueError("run_id is required")
    return job_cancel_payload(str(run_id), args.get("address"))


def _tool_job_wait(args: dict[str, Any]) -> dict[str, Any]:
    run_id = args.get("run_id")
    if not run_id:
        raise ValueError("run_id is required")
    return job_wait_payload(
        str(run_id),
        address=args.get("address"),
        timeout=None if args.get("timeout") is None else float(args["timeout"]),
        poll_interval=float(args.get("poll_interval", 2.0)),
    )


def _tool_job_list(args: dict[str, Any]) -> dict[str, Any]:
    return job_list_payload(args.get("address"))


def _tool_session_resources(args: dict[str, Any]) -> dict[str, Any]:
    """This session's CPU/RAM/GPU/scratch/home headroom.

    Cheap and read-only. An agent should call it before promising heavy work:
    on CANFAR the interactive session is capped, home is quota-constrained and
    scratch is per-session. Absent data is reported as null rather than guessed.
    """
    del args
    payload: dict[str, Any] = {}
    try:
        from canfar_lab.core.session_resources import collect_resources

        payload = collect_resources().to_dict()
    except Exception as exc:  # noqa: BLE001 — the tool must never break a session
        payload = {"error": f"resource snapshot unavailable: {exc}"}
    try:
        from canfar_lab.core.paths import resolve_paths

        paths = resolve_paths()
        payload["paths"] = {
            "work_dir": str(paths.work_dir),
            "scratch_dir": str(paths.scratch_dir) if paths.scratch_dir else None,
            "arc_projects": str(paths.arc_projects) if paths.arc_projects else None,
        }
    except Exception as exc:  # noqa: BLE001
        payload.setdefault("paths", {})["error"] = str(exc)
    return payload


def _tool_jobs_report(args: dict[str, Any]) -> dict[str, Any]:
    """A markdown report over every job on the cluster, for pasting into a reply."""
    rows = job_list_payload(args.get("address")).get("jobs") or []
    if not isinstance(rows, list):
        rows = []
    keep = str(args.get("run_id") or "").strip()
    if keep:
        rows = [row for row in rows if _row_id(row) == keep]

    counts: dict[str, int] = {}
    for row in rows:
        state = _row_field(row, "status") or "unknown"
        counts[state] = counts.get(state, 0) + 1

    lines = [f"# Cluster job report ({len(rows)} job(s))", ""]
    if counts:
        lines.append("Status: " + ", ".join(f"{n}× {name}" for name, n in sorted(counts.items())))
        lines.append("")
    if rows:
        lines += [
            "| run id | status | cpus | gpus | started |",
            "| --- | --- | --- | --- | --- |",
        ]
        for row in rows:
            lines.append(
                "| {id} | {status} | {cpus} | {gpus} | {started} |".format(
                    id=_row_id(row) or "(unnamed)",
                    status=_row_field(row, "status") or "unknown",
                    cpus=_row_field(row, "cpus") or "-",
                    gpus=_row_field(row, "gpus") or "-",
                    started=_row_field(row, "start_time") or "-",
                )
            )
    else:
        lines.append("No jobs on this cluster.")
    lines += [
        "",
        "Next actions: `job_status` / `job_logs` for one run; `job_cancel` to stop one; ",
        "`cluster_status` for workers; `session_resources` before promising more work.",
    ]
    return {
        "markdown": "\n".join(lines),
        "job_count": len(rows),
        "status_counts": counts,
        "jobs": rows,
    }


def _row_field(row: Any, name: str) -> Any:
    """Best-effort field read: dashboard rows vary between Ray versions."""
    if isinstance(row, dict):
        if name in row:
            return row[name]
        for key in ("metadata", "runtime_env", "resources"):
            nested = row.get(key)
            if isinstance(nested, dict) and name in nested:
                return nested[name]
        return None
    return None


def _row_id(row: Any) -> str:
    for name in ("run_id", "submission_id", "job_id", "id"):
        value = _row_field(row, name)
        if value:
            return str(value)
    return ""


TOOLS: list[dict[str, Any]] = [
    {
        "name": "cluster_start",
        "description": (
            "Start the user's one autoscaling Ray cluster, or change its worker "
            "pools. Ray adds `ray-as-*` workers per pool when jobs need them. "
            "Calling it again with new pools updates the running cluster; it "
            "refuses to replace a manager that has running jobs unless force. "
            "Returns the URL to use as CANFAR_RAY_JOBS_ADDRESS."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "Manager connect URL or Jobs API URL.",
                },
                "min_workers": {
                    "type": "integer",
                    "description": "`cpu` pool: workers kept even when idle (0). Omit to keep.",
                },
                "max_workers": {
                    "type": "integer",
                    "description": "`cpu` pool: most workers (default: no maximum). Omit to keep.",
                },
                "cores": {"type": "integer", "description": "`cpu` pool: CPUs per worker (2)."},
                "ram": {"type": "integer", "description": "`cpu` pool: RAM GiB per worker (8)."},
                "gpus": {"type": "integer", "description": "`cpu` pool: GPUs per worker (0)."},
                "idle_timeout_minutes": {
                    "type": "integer",
                    "description": "Minutes before idle workers are stopped (5).",
                },
                "timeout": {
                    "type": "integer",
                    "description": "Wait timeout (seconds).",
                    "default": 1800,
                },
                "pools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Worker pools, e.g. ['cpu-io:max=16', 'cpu:image=specproc', "
                        "'mem-xl']. Built-ins: cpu, cpu-io (improc image), mem-xl, gpu. "
                        "image=: ray-worker (default), improc, specproc, or a full "
                        "registry/project/name:tag of an image with the cluster's Ray "
                        "and /opt/astroai/bin/start-ray-worker.sh (ray-worker-improc is "
                        "retired and means improc). Replaces the cluster's pools; "
                        "cores/ram/gpus/min/max then do not apply."
                    ),
                },
                "pools_file": {
                    "type": "string",
                    "description": "YAML/JSON pools file ({pools: {name: {...}}}).",
                },
                "name": {"type": "string", "description": "Cluster name (one per user)."},
                "mode": {
                    "type": "string",
                    "enum": ["headless", "contributed"],
                    "description": (
                        "headless (default): no interactive slot, reached by pod IP. "
                        "contributed: a Skaha URL and web UI."
                    ),
                },
                "autoscaler_version": {"type": "integer", "enum": [1, 2]},
                "gcs_reconnect_timeout_s": {
                    "type": "integer",
                    "description": "Seconds workers survive a lost head before exiting (60).",
                },
                "force": {
                    "type": "boolean",
                    "description": "Replace the manager even if jobs are running.",
                    "default": False,
                },
            },
        },
        "handler": _tool_cluster_start,
    },
    {
        "name": "cluster_pools",
        "description": (
            "List built-in worker pools and the cluster's pools, with the "
            "resource name that pins a task to each pool "
            "(@ray.remote(resources={'pool_cpu_io': 1}))."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "handler": _tool_cluster_pools,
    },
    {
        "name": "cluster_status",
        "description": (
            "See if the Ray cluster is up, per-pool worker counts (running, "
            "pending and their ages, launches, failures, OOM kills), each pool's "
            "worker image, the last launch errors with Skaha's text, a pool's "
            "`blocked` reason when its image cannot run Ray, and the Dashboard path."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "Manager connect URL or Jobs API URL.",
                },
            },
        },
        "handler": _tool_cluster_status,
    },
    {
        "name": "cluster_stop",
        "description": (
            "Tear down the whole cluster: destroy the ray-manager session, "
            "then every worker session, and clear persisted state."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "handler": _tool_cluster_stop,
    },
    {
        "name": "dashboard_url",
        "description": "Ray Dashboard URL for the current cluster.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "address": {
                    "type": "string",
                    "description": "Manager connect URL or Jobs API URL.",
                },
            },
        },
        "handler": _tool_dashboard_url,
    },
    {
        "name": "job_run",
        "description": (
            "Run a Python script on the existing Ray cluster and wait until it "
            "finishes. Does not start workers. Use cluster_start first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "script": {"type": "string", "description": "Path to the Python script."},
                "args": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Arguments passed to the script.",
                },
                "cpus": {"type": "number", "default": 0},
                "memory": {"type": "string", "description": "Driver RAM, for example 8GiB."},
                "gpus": {"type": "number", "default": 0},
                "cwd": {"type": "string"},
                "run_id": {"type": "string"},
                "address": {"type": "string"},
                "timeout": {"type": "number"},
                "inputs": {"type": "array", "items": {"type": "string"}},
                "outputs": {"type": "array", "items": {"type": "string"}},
                "env": {"type": "object", "additionalProperties": {"type": "string"}},
            },
            "required": ["script"],
        },
        "handler": _tool_job_run,
    },
    {
        "name": "job_submit",
        "description": (
            "Start a command on the existing Ray cluster (python -m …). "
            "Does not wait unless wait=true. Does not start workers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cmd": {"type": "string", "description": "Command string to run."},
                "cpus": {"type": "number", "default": 0},
                "memory": {"type": "string"},
                "gpus": {"type": "number", "default": 0},
                "cwd": {"type": "string"},
                "run_id": {"type": "string"},
                "address": {"type": "string"},
                "timeout": {"type": "number"},
                "wait": {"type": "boolean", "default": False},
                "inputs": {"type": "array", "items": {"type": "string"}},
                "outputs": {"type": "array", "items": {"type": "string"}},
                "env": {"type": "object", "additionalProperties": {"type": "string"}},
            },
            "required": ["cmd"],
        },
        "handler": _tool_job_submit,
    },
    {
        "name": "job_status",
        "description": "Show whether one job is still running, succeeded, or failed.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "address": {"type": "string"},
            },
            "required": ["run_id"],
        },
        "handler": _tool_job_status,
    },
    {
        "name": "job_logs",
        "description": "Print the driver log for one job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "address": {"type": "string"},
            },
            "required": ["run_id"],
        },
        "handler": _tool_job_logs,
    },
    {
        "name": "job_cancel",
        "description": "Ask the cluster to stop a job.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "address": {"type": "string"},
            },
            "required": ["run_id"],
        },
        "handler": _tool_job_cancel,
    },
    {
        "name": "job_wait",
        "description": (
            "Wait until a job finishes (or timeout seconds pass), then return its "
            "status and driver log."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {"type": "string"},
                "address": {"type": "string"},
                "timeout": {"type": "number"},
                "poll_interval": {"type": "number", "default": 2},
            },
            "required": ["run_id"],
        },
        "handler": _tool_job_wait,
    },
    {
        "name": "job_list",
        "description": "List jobs on the current cluster.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "address": {"type": "string"},
            },
        },
        "handler": _tool_job_list,
    },
    {
        "name": "session_resources",
        "description": (
            "This session's CPU, RAM, GPU, /scratch and $HOME headroom, plus the "
            "work/scratch/arc paths. Call before promising heavy work: CANFAR "
            "interactive sessions are capped and home is quota-constrained."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "handler": _tool_session_resources,
    },
    {
        "name": "jobs_report",
        "description": (
            "Markdown report over every job on the cluster (or one run_id), with "
            "status counts and next actions. Use it to report results directly."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "run_id": {
                    "type": "string",
                    "description": "Restrict the report to one job.",
                },
                "address": {"type": "string"},
            },
        },
        "handler": _tool_jobs_report,
    },
]
TOOLS += ASTRO_DATA_TOOLS

_TOOL_BY_NAME = {t["name"]: t for t in TOOLS}


def _tool_definitions() -> list[dict[str, Any]]:
    return [
        {
            "name": t["name"],
            "description": t["description"],
            "inputSchema": t["inputSchema"],
        }
        for t in TOOLS
    ]


# ---------------------------------------------------------------------------
# JSON-RPC dispatch
# ---------------------------------------------------------------------------


def handle_message(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Handle one decoded JSON-RPC message; return the response (None for notifications)."""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return _json_error(None, INVALID_REQUEST, "Invalid Request")
    method = msg.get("method")
    msg_id = msg.get("id")
    params = msg.get("params")
    if not isinstance(params, dict):
        params = {}

    if method == "initialize":
        requested = (params.get("protocolVersion") or "").strip()
        version = requested if requested in _SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
        return _json_result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        )
    if method == "notifications/initialized":
        return None
    if method == "ping":
        return _json_result(msg_id, {})
    if method == "tools/list":
        return _json_result(msg_id, {"tools": _tool_definitions()})
    if method == "tools/call":
        return _handle_tools_call(msg_id, params)
    # JSON-RPC forbids responding to notifications (messages without an id),
    # so unknown notification methods (e.g. notifications/cancelled) get no
    # response — only id-carrying requests get METHOD_NOT_FOUND.
    if msg_id is None:
        return None
    return _json_error(msg_id, METHOD_NOT_FOUND, f"Method not found: {method}")


def _handle_tools_call(msg_id: Any, params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    tool = _TOOL_BY_NAME.get(name)
    if tool is None:
        return _json_error(msg_id, INVALID_PARAMS, f"Unknown tool: {name}")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return _json_error(msg_id, INVALID_PARAMS, f"Invalid arguments for {name}: expected object")
    try:
        result = tool["handler"](arguments)
    except (TypeError, ValueError) as exc:
        return _json_error(msg_id, INVALID_PARAMS, f"Invalid arguments for {name}: {exc}")
    except RuntimeError as exc:
        # Business failure (no manager, not ready, unreachable) — report as an
        # error result so the agent sees a clean message, not a JSON-RPC error.
        return _json_result(
            msg_id,
            {
                "content": [{"type": "text", "text": f"{exc}"}],
                "isError": True,
            },
        )
    except Exception as exc:  # noqa: BLE001 — keep the server alive; surface to the client
        return _json_result(
            msg_id,
            {
                "content": [{"type": "text", "text": f"Error: {exc}"}],
                "isError": True,
            },
        )
    text = json.dumps(result, indent=2, sort_keys=True, default=str)
    return _json_result(
        msg_id,
        {
            "content": [{"type": "text", "text": text}],
        },
    )


# ---------------------------------------------------------------------------
# stdio loop
# ---------------------------------------------------------------------------


def serve_stdio() -> int:
    """Run the MCP server over stdin/stdout until EOF.

    Each line is one JSON-RPC message; notifications get no response. Returns 0
    on clean EOF.
    """
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            sys.stdout.write(
                json.dumps(_json_error(None, PARSE_ERROR, f"Parse error: {exc}")) + "\n"
            )
            sys.stdout.flush()
            continue
        response = handle_message(msg)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0

"""Ray head membership helpers.

Moved from the ray-manager container (``ray/manager/ray_cluster.py``).
"""

from __future__ import annotations

import os
from typing import Any

# Why the last list_ray_nodes() came back empty (None when it worked).
_nodes_error: str | None = None


def ray_address() -> str:
    from canfar_workload.settings import manager_pod_ip

    port = os.environ.get("RAY_HEAD_PORT", "6379")
    return f"{manager_pod_ip()}:{port}"


def dashboard_url() -> str:
    """The head's local Ray Dashboard (Jobs, State API). Not the public proxy."""
    explicit = os.environ.get("RAY_DASHBOARD_LOCAL_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    host = os.environ.get("RAY_DASHBOARD_HOST", "127.0.0.1").strip() or "127.0.0.1"
    if host == "0.0.0.0":
        host = "127.0.0.1"
    port = os.environ.get("RAY_DASHBOARD_PORT", "8265").strip() or "8265"
    return f"http://{host}:{port}"


def dashboard_get(path: str, *, timeout: float = 10.0) -> Any:
    """GET a Ray Dashboard endpoint with the user's Ray token.

    Returns parsed JSON (or text for non-JSON bodies). Raises on HTTP or
    network errors so callers decide what "unreachable" means.
    """
    import httpx

    from canfar_workload.ray_auth import ray_auth_headers

    headers = ray_auth_headers()
    # The local dashboard is not behind the CANFAR ingress: send only the Ray token.
    xray = headers.get("X-Ray-Authorization")
    if xray:
        headers = {"Authorization": xray}
    resp = httpx.get(f"{dashboard_url()}{path}", headers=headers, timeout=timeout)
    if resp.status_code in (401, 403):
        from canfar_workload.ray_auth import RayAuthError, token_refused_message

        raise RayAuthError(token_refused_message(dashboard_url(), f"HTTP {resp.status_code}"))
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError:
        return resp.text


def ray_running() -> bool:
    """True when the head's GCS answers (dashboard ``/api/gcs_healthz``).

    One HTTP call, not a ``ray status`` subprocess or a new driver per poll.
    """
    try:
        body = dashboard_get("/api/gcs_healthz", timeout=5.0)
    except Exception:  # noqa: BLE001 — any failure means "not up yet"
        return False
    return str(body).strip().lower().startswith("success") or body is True


def nodes_error() -> str | None:
    """Why the last :func:`list_ray_nodes` returned no nodes, or None if it worked.

    Status pages show it next to the node count, so a token mismatch reads as
    an auth error, not as "0 nodes".
    """
    return _nodes_error


def list_ray_nodes(*, include_dead: bool = True, strict: bool = False) -> list[dict[str, Any]]:
    """Ray nodes from the dashboard State API, in ``ray.nodes()`` shape.

    Rows keep the ``ray.nodes()`` keys callers already use (``Alive``,
    ``NodeID``, ``NodeManagerAddress``, ``Resources``) plus ``Labels``,
    ``StateMessage`` and ``IsHead``. An unreachable dashboard, or one that
    refuses the token, returns ``[]`` and records why (:func:`nodes_error`);
    with *strict* a refused token raises
    :class:`~canfar_workload.ray_auth.RayAuthError` instead.
    """
    global _nodes_error
    from canfar_workload.ray_auth import RayAuthError

    try:
        body = dashboard_get("/api/v0/nodes?detail=true&limit=10000")
    except RayAuthError as exc:
        _nodes_error = str(exc)
        if strict:
            raise
        return []
    except Exception as exc:  # noqa: BLE001 — status pages must not 500
        _nodes_error = f"Ray dashboard unreachable at {dashboard_url()}: {exc}"
        return []
    _nodes_error = None
    try:
        rows = body["data"]["result"]["result"]
    except (KeyError, TypeError):
        return []
    nodes: list[dict[str, Any]] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        alive = str(row.get("state") or "").upper() == "ALIVE"
        if not alive and not include_dead:
            continue
        nodes.append(
            {
                "NodeID": row.get("node_id"),
                "Alive": alive,
                "NodeManagerAddress": row.get("node_ip"),
                "Resources": dict(row.get("resources_total") or {}),
                "Labels": dict(row.get("labels") or {}),
                "StateMessage": row.get("state_message"),
                "IsHead": bool(row.get("is_head_node")),
                "StartTimeMs": row.get("start_time_ms"),
                "EndTimeMs": row.get("end_time_ms"),
            }
        )
    return nodes


def cluster_status() -> dict[str, Any] | None:
    """Autoscaler report from the dashboard (``/api/cluster_status``), or None."""
    try:
        body = dashboard_get("/api/cluster_status")
    except Exception:  # noqa: BLE001
        return None
    data = body.get("data") if isinstance(body, dict) else None
    return data if isinstance(data, dict) else None


def parse_worker_ip_from_logs(logs: str) -> str | None:
    for line in logs.splitlines():
        if line.startswith("Worker ") and " joining " in line:
            parts = line.split()
            if len(parts) >= 2:
                return parts[1]
    return None


def live_worker_node_ips(nodes: list[dict[str, Any]] | None = None) -> set[str]:
    if nodes is None:
        nodes = list_ray_nodes()
    ips: set[str] = set()
    for node in nodes:
        if not node.get("Alive"):
            continue
        addr = str(node.get("NodeManagerAddress") or "")
        if addr:
            ips.add(addr.split(":")[0])
    return ips


def node_ip_to_id(nodes: list[dict[str, Any]] | None = None) -> dict[str, str]:
    if nodes is None:
        nodes = list_ray_nodes()
    mapping: dict[str, str] = {}
    for node in nodes:
        if not node.get("Alive"):
            continue
        addr = str(node.get("NodeManagerAddress") or "")
        if not addr:
            continue
        mapping[addr.split(":")[0]] = str(node.get("NodeID") or "")
    return mapping


def count_live_nodes(nodes: list[dict[str, Any]] | None = None) -> int:
    if nodes is None:
        nodes = list_ray_nodes()
    return sum(1 for node in nodes if node.get("Alive"))


def wait_for_node_count(
    *,
    minimum: int,
    timeout_seconds: int,
    poll_seconds: int = 5,
) -> int:
    import time

    deadline = time.monotonic() + timeout_seconds
    count = count_live_nodes()
    while time.monotonic() < deadline:
        count = count_live_nodes()
        if count >= minimum:
            return count
        time.sleep(poll_seconds)
    return count

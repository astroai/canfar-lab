"""Ray head membership helpers.

Moved from the ray-manager container (``ray/manager/ray_cluster.py``).
"""

from __future__ import annotations

import json
import os
import subprocess
from typing import Any


def ray_address() -> str:
    from canfar_workload.settings import manager_pod_ip

    port = os.environ.get("RAY_HEAD_PORT", "6379")
    return f"{manager_pod_ip()}:{port}"


def ray_running() -> bool:
    ray_bin = os.environ.get("RAY_BIN", "/opt/astroai/venv/ray/bin/ray")
    try:
        out = subprocess.run(
            [ray_bin, "status"],
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        return "Started" in out.stdout or "node_" in out.stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return False


def list_ray_nodes() -> list[dict[str, Any]]:
    python_bin = os.environ.get("PYTHON_BIN", "/opt/astroai/venv/ray/bin/python")
    script = """
import json
import ray

ray.init(address=__import__("os").environ.get("RAY_ADDRESS"), ignore_reinit_error=True)
print(json.dumps(ray.nodes()))
"""
    env = os.environ.copy()
    env["RAY_ADDRESS"] = ray_address()
    try:
        out = subprocess.run(
            [python_bin, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
            env=env,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError):
        return []
    # ray.init may log to stdout before the JSON line: read the last line.
    lines = out.stdout.strip().splitlines()
    try:
        nodes = json.loads(lines[-1]) if lines else []
    except json.JSONDecodeError:
        return []
    return nodes if isinstance(nodes, list) else []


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

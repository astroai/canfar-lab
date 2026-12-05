"""HTTP client for a CANFAR ray-manager's /api/v1 endpoints.

Lets any AstroAI session (terminal, notebook, marimo, or an agent like
orx/hermes) drive cluster lifecycle over the manager's public connect URL
without running inside the manager pod. Uses the same auth path as the
``canfar`` CLI (client cert or bearer token) for HTTPS requests, and sends the
user's Ray token, which the manager requires on ``/api/v1``.

Requires the canfar client (no Ray).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Literal

import httpx

PartialPolicy = Literal["fail_and_cleanup", "accept_partial", "continue_waiting"]


class NoManagerError(RuntimeError):
    """No Ray manager address is known: the cluster is not running here.

    A ``RuntimeError`` (not a CLI usage error), so ``cluster stop`` still tears
    down the manager session and status callers can say "not running".
    """


def _client_cert() -> tuple[str, str] | str | None:
    """Return the CANFAR client cert for httpx if one is available."""
    pem = os.environ.get("CANFAR_CLIENT_CERT", "").strip()
    if not pem:
        candidates = [
            Path.home() / ".ssl" / "cadcproxy.pem",
            Path(os.environ.get("HOME", "/tmp")) / ".ssl" / "cadcproxy.pem",
        ]
        pem = next((str(p) for p in candidates if p.is_file()), "")
    if pem:
        key = os.environ.get("CANFAR_CLIENT_KEY", "").strip()
        if key:
            return (pem, key)
        return pem
    return None


def _auth_headers(url: str | None = None) -> dict[str, str]:
    """CANFAR platform token (ingress) plus the Ray token (manager API auth).

    The manager accepts the Ray token in ``Authorization`` or
    ``X-Ray-Authorization``; see :func:`canfar_workload.ray_auth.ray_auth_headers`.
    """
    from canfar_workload.ray_auth import ray_auth_headers

    return ray_auth_headers(url=url)


class ManagerClient:
    """Thin client over a ray-manager's public HTTP API."""

    def __init__(self, base_url: str, *, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        cert = _client_cert()
        headers = _auth_headers(self.base_url)
        headers.update(kwargs.pop("headers", {}))
        with httpx.Client(timeout=self.timeout, cert=cert, headers=headers) as client:
            return client.request(method, f"{self.base_url}{path}", **kwargs)

    def _ok(self, resp: httpx.Response) -> httpx.Response:
        """``raise_for_status``, with refused credentials as :class:`RayAuthError`.

        The manager answers 401 with a JSON ``detail`` naming the Ray token;
        anything else refusing us (the Skaha ingress) is the CANFAR login.
        """
        if resp.status_code in (401, 403):
            from canfar_workload.ray_auth import (
                RayAuthError,
                platform_refused_message,
                token_refused_message,
            )

            try:
                detail = str((resp.json() or {}).get("detail") or "")
            except ValueError:
                detail = ""
            if "token" in detail.lower() or not self.base_url.startswith("https://"):
                raise RayAuthError(
                    token_refused_message(
                        self.base_url, f"HTTP {resp.status_code}", what="ray-manager"
                    )
                )
            raise RayAuthError(platform_refused_message(self.base_url, resp.status_code))
        resp.raise_for_status()
        return resp

    def readyz(self) -> bool:
        try:
            resp = self._request("GET", "/readyz")
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def healthz(self) -> bool:
        try:
            resp = self._request("GET", "/healthz")
            return resp.status_code == 200
        except httpx.HTTPError:
            return False

    def status(self) -> dict[str, Any]:
        resp = self._request("GET", "/api/v1/status")
        return self._ok(resp).json()

    def auth_status(self) -> dict[str, Any]:
        resp = self._request("GET", "/api/v1/auth/status")
        return self._ok(resp).json()

    def preflight(self, *, async_mode: bool = True) -> dict[str, Any]:
        query = "?async=1" if async_mode else ""
        resp = self._request("POST", f"/api/v1/preflight/run{query}")
        return self._ok(resp).json()

    def create_cluster(
        self,
        *,
        name: str = "",
        worker_count: int = 2,
        cores: int = 1,
        ram_gb: int = 4,
        gpus: int = 0,
        min_joined: int | None = None,
        partial_policy: PartialPolicy = "accept_partial",
        require_preflight: bool = True,
        async_mode: bool = True,
    ) -> dict[str, Any]:
        body = {
            "name": name,
            "worker_count": worker_count,
            "cores": cores,
            "ram_gb": ram_gb,
            "gpus": gpus,
            "min_joined": min_joined,
            "partial_policy": partial_policy,
            "require_preflight": require_preflight,
        }
        query = "?async=1" if async_mode else ""
        resp = self._request("POST", f"/api/v1/cluster/create{query}", json=body)
        return self._ok(resp).json()

    def stop_cluster(self) -> dict[str, Any]:
        resp = self._request("POST", "/api/v1/cluster/stop")
        return self._ok(resp).json()

    def reconcile(self) -> dict[str, Any]:
        resp = self._request("POST", "/api/v1/cluster/reconcile")
        return self._ok(resp).json()

    def clean_orphans(self) -> dict[str, Any]:
        resp = self._request("POST", "/api/v1/cluster/clean-orphans")
        return self._ok(resp).json()

    def launch_worker(
        self, *, cores: int = 1, ram_gb: int = 4, gpus: int = 0, require_preflight: bool = True
    ) -> dict[str, Any]:
        body = {
            "cores": cores,
            "ram_gb": ram_gb,
            "gpus": gpus,
            "require_preflight": require_preflight,
        }
        resp = self._request("POST", "/api/v1/workers/launch", json=body)
        return self._ok(resp).json()

    def destroy_worker(self, session_id: str) -> dict[str, Any]:
        resp = self._request("DELETE", f"/api/v1/workers/{session_id}")
        return self._ok(resp).json()

    def destroy_all_workers(self) -> dict[str, Any]:
        resp = self._request("POST", "/api/v1/workers/destroy-all")
        return self._ok(resp).json()

    def wait_ready(self, *, timeout_seconds: int = 600, poll_seconds: int = 5) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if self.readyz():
                return True
            time.sleep(poll_seconds)
        return False

    def wait_operation(
        self, *, timeout_seconds: int = 1800, poll_seconds: int = 10
    ) -> dict[str, Any]:
        """Poll /api/v1/status until no background operation is running."""
        deadline = time.monotonic() + timeout_seconds
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            try:
                last = self.status()
            except httpx.HTTPError:
                time.sleep(poll_seconds)
                continue
            op = last.get("operation") or {}
            if not op.get("running"):
                return last
            time.sleep(poll_seconds)
        return last

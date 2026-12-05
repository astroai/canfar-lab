"""HTTP client for a CANFAR ray-manager's /api/v1 endpoints.

Lets any session (terminal, notebook, marimo, an agent) ask a manager whether
it is ready, read its status and stop it, over its pod IP (headless) or its
connect URL (contributed), without running inside the manager pod. Uses the same auth path as the
``canfar`` CLI (client cert or bearer token) for HTTPS requests, and sends the
user's Ray token, which the manager requires on ``/api/v1``.

Requires the canfar client (no Ray).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import httpx


class NoManagerError(RuntimeError):
    """No Ray manager address is known: the cluster is not running here.

    A ``RuntimeError`` (not a CLI usage error), so ``cluster stop`` still tears
    down the manager session and status callers can say "not running".
    """


def _client_cert() -> tuple[str, str] | str | None:
    """Return the CANFAR client cert for httpx if one is available."""
    pem = os.environ.get("CANFAR_CLIENT_CERT", "").strip()
    if not pem:
        default = Path.home() / ".ssl" / "cadcproxy.pem"
        pem = str(default) if default.is_file() else ""
    if pem:
        key = os.environ.get("CANFAR_CLIENT_KEY", "").strip()
        if key:
            return (pem, key)
        return pem
    return None


class ManagerClient:
    """Thin client over a ray-manager's HTTP API: readiness, status and stop.

    The manager still serves its older fixed-worker endpoints (create,
    preflight, workers) for its own web UI; the autoscaling CLI does not use
    them, so this client does not wrap them.
    """

    def __init__(self, base_url: str, *, timeout: float = 60.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        from canfar_workload.ray_auth import ray_auth_headers

        cert = _client_cert()
        # CANFAR platform token for the HTTPS ingress, the Ray token for the
        # manager API (it accepts Authorization or X-Ray-Authorization).
        headers = ray_auth_headers(url=self.base_url)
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

    def status(self) -> dict[str, Any]:
        resp = self._request("GET", "/api/v1/status")
        return self._ok(resp).json()

    def stop_cluster(self) -> dict[str, Any]:
        resp = self._request("POST", "/api/v1/cluster/stop")
        return self._ok(resp).json()

    def wait_ready(self, *, timeout_seconds: int = 600, poll_seconds: int = 5) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            if self.readyz():
                return True
            time.sleep(poll_seconds)
        return False

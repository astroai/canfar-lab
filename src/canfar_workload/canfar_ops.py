"""CANFAR session API helpers for AstroAI Ray clusters.

Moved from the ray-manager container (``ray/manager/canfar_ops.py``) so cluster
lifecycle is a single library in ``canfar_workload``. Requires the
canfar client.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from canfar.models.config import Configuration
from canfar.sessions import Session


@dataclass
class AuthStatus:
    authenticated: bool
    idp: str | None = None
    server: str | None = None
    message: str | None = None


@dataclass
class SessionLaunch:
    session_id: str
    name: str


class CanfarOps:
    def _fresh_session(self) -> Session:
        """New session client so registry/auth config reflects current env."""
        return Session()

    def auth_status(self) -> AuthStatus:
        try:
            config = Configuration()
        except Exception as exc:  # noqa: BLE001 — unreadable/too-new config.yaml
            return AuthStatus(authenticated=False, message=str(exc).strip() or repr(exc))
        idp = config.active.authentication
        server = config.active.server
        if not idp:
            return AuthStatus(
                authenticated=False,
                message="No CANFAR authentication configured. Run: canfar login",
            )
        # canfar>=1.5 keeps credentials in ``Configuration.authentication`` keyed
        # by IDP (``get_credential`` is gone).
        if idp not in (getattr(config, "authentication", None) or {}):
            return AuthStatus(
                authenticated=False,
                idp=idp,
                message=f"No saved credentials for IDP '{idp}'. Run: canfar login",
            )
        try:
            # ``Session.fetch`` takes no ``view``; the caller's own catalog proves auth.
            self._fresh_session().fetch()
        except Exception as exc:  # noqa: BLE001 — surface to UI
            return AuthStatus(
                authenticated=False,
                idp=idp,
                server=server,
                message=str(exc),
            )
        return AuthStatus(authenticated=True, idp=idp, server=server)

    def create_headless(
        self,
        *,
        name: str,
        image: str,
        cores: int | None = None,
        ram: int | None = None,
        gpu: int | None = None,
        cmd: str | None = None,
        args: str | None = None,
        env: dict[str, Any] | None = None,
        replicas: int = 1,
    ) -> list[SessionLaunch]:
        session = self._fresh_session()
        credential = _registry_credential(session, image)
        if credential is None:
            host = registry_host(image)
            raise RuntimeError(
                f"Harbor registry credentials required for headless worker launches "
                f"({host}). Run: canfar registry login {host} "
                "or set CANFAR_REGISTRY__USERNAME/SECRET in the manager session."
            )
        merged_env = _registry_env(credential)
        if env:
            merged_env.update(env)
        create_error: Exception | None = None
        ids: list[str] = []
        try:
            ids = list(
                session.create(
                    name=name,
                    image=image,
                    cores=cores,
                    ram=ram,
                    gpu=gpu,
                    kind="headless",
                    cmd=cmd,
                    args=args,
                    env=merged_env or None,
                    replicas=replicas,
                    # canfar>=1.6 sends X-Skaha-Registry-Auth only for private launches.
                    private=True,
                )
                or []
            )
        except Exception as exc:  # noqa: BLE001 — Skaha may still accept the session
            create_error = exc
            ids = []

        if not ids:
            # Client timeout / empty ID list is common on slow pulls; Skaha often
            # still accepted the create. Resolve by exact name (and replica suffixes).
            ids = self._resolve_ids_by_name(name=name, replicas=replicas)
        if not ids:
            detail = f" ({create_error})" if create_error else ""
            raise RuntimeError(
                f"CANFAR session create returned no session ID{detail}"
            ) from create_error

        launches: list[SessionLaunch] = []
        for idx, session_id in enumerate(ids):
            worker_name = name if replicas == 1 else f"{name}-{idx + 1}"
            launches.append(SessionLaunch(session_id=str(session_id).strip(), name=worker_name))
        return launches

    def create_contributed(
        self,
        *,
        name: str,
        image: str,
        cores: int = 2,
        ram: int = 8,
    ) -> SessionLaunch:
        """Launch a contributed session (ray-manager). Does not pass ``-e`` env."""
        session = self._fresh_session()
        create_error: Exception | None = None
        ids: list[str] = []
        try:
            ids = list(
                session.create(
                    name=name,
                    image=image,
                    cores=cores,
                    ram=ram,
                    kind="contributed",
                )
                or []
            )
        except Exception as exc:  # noqa: BLE001 — Skaha may still accept the session
            create_error = exc
            ids = []
        if not ids:
            ids = self._resolve_ids_by_name(name=name, replicas=1)
        if not ids:
            detail = f" ({create_error})" if create_error else ""
            raise RuntimeError(
                f"CANFAR session create returned no session ID{detail}"
            ) from create_error
        return SessionLaunch(session_id=str(ids[0]).strip(), name=name)

    _MANAGER_NAMES = frozenset({"raymgr", "orx-ray-stg", "ray-manager", "astroai-compute"})

    def find_manager(self) -> dict[str, Any] | None:
        """Running or Pending ray-manager session, if any."""
        for row in self.list_sessions():
            status = str(row.get("status") or "")
            if status not in {"Running", "Pending"}:
                continue
            image = str(row.get("image") or row.get("imageName") or "").lower()
            name = str(row.get("name") or "").lower()
            if "ray-manager" in image or name in self._MANAGER_NAMES:
                return row
        return None

    def _resolve_ids_by_name(self, *, name: str, replicas: int) -> list[str]:
        """Probe the session catalog when create returns no IDs."""
        expected = [name] if replicas == 1 else [f"{name}-{i}" for i in range(1, replicas + 1)]
        found: dict[str, str] = {}
        for attempt in range(1, 7):
            try:
                # Own sessions only — view=all strips id/name (platform privacy).
                rows = self._fresh_session().fetch()
            except Exception:  # noqa: BLE001 — catalog race; retry
                rows = []
            for row in rows or []:
                row_name = str(row.get("name") or "")
                row_id = str(row.get("id") or "").strip()
                if row_name in expected and row_id:
                    found[row_name] = row_id
            if len(found) >= replicas:
                break
            time.sleep(attempt * 2)
        return [found[n] for n in expected if n in found]

    def list_headless_sessions(self, *, name_prefix: str) -> list[dict[str, Any]]:
        # Do not pass view=all: that returns every user's sessions with id/name
        # stripped, so the autoscaler hard-cap cannot see live ray-as-* workers.
        # Cluster boundary: "ray-as-c1" must not match "ray-as-c10-…". A prefix
        # that already ends with "-" (e.g. "ray-as-") is used as a startswith.
        rows = self._fresh_session().fetch(kind="headless")
        out: list[dict[str, Any]] = []
        for row in rows:
            name = str(row.get("name", ""))
            if name_prefix.endswith("-"):
                if name.startswith(name_prefix):
                    out.append(row)
            elif name == name_prefix or name.startswith(f"{name_prefix}-"):
                out.append(row)
        return out

    def list_sessions(self) -> list[dict[str, Any]]:
        """All sessions visible to the user (any kind)."""
        # Own catalog only (full fields). view=all is anonymized.
        rows = self._fresh_session().fetch()
        return list(rows or [])

    def session_info(self, session_id: str) -> dict[str, Any]:
        rows = self._fresh_session().info(session_id)
        if not rows:
            return {}
        return rows[0]

    def session_status(self, session_id: str) -> str:
        info = self.session_info(session_id)
        return str(info.get("status") or "Unknown")

    def session_failure_detail(self, session_id: str) -> str | None:
        info = self.session_info(session_id)
        if not info:
            return None
        for key in ("statusMessage", "message", "reason", "statusDetails", "exitCode"):
            val = info.get(key)
            if val not in (None, ""):
                return f"{key}={val}"
        return None

    def session_logs(self, session_id: str) -> str:
        logs = self._fresh_session().logs(session_id)
        if not logs:
            return ""
        return logs.get(session_id, "")

    def wait_for_status(
        self,
        session_id: str,
        *,
        target: set[str],
        timeout_seconds: int,
        poll_seconds: int = 10,
    ) -> str:
        deadline = time.monotonic() + timeout_seconds
        status = "Unknown"
        while time.monotonic() < deadline:
            status = self.session_status(session_id)
            if status in target:
                return status
            if status in {"Failed", "Error", "Terminating"}:
                return status
            time.sleep(poll_seconds)
        return status

    def destroy(self, session_id: str) -> bool:
        try:
            result = self._fresh_session().destroy(session_id)
            return bool(result.get(session_id))
        except Exception:  # noqa: BLE001 — missing auth or unknown session
            return False


_DEFAULT_REGISTRY_HOST = "images.canfar.net"


def registry_host(image: str) -> str:
    """Container Registry ``host[:port]`` an image reference names.

    Mirrors the canfar client: the first path segment is a host when it holds
    ``.`` or ``:`` or is ``localhost``; otherwise the image lives on the
    CANFAR registry.
    """
    first, sep, _rest = image.strip().partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        return first.lower()
    return _DEFAULT_REGISTRY_HOST


def _registry_credential(session: Session, image: str) -> Any:
    """Saved (or ``CANFAR_REGISTRY__*``) credential for the image's registry host.

    canfar>=1.6 keys credentials by host (``registries``) and dropped the single
    ``registry`` block; ``Configuration.registry_credential`` also falls back to
    the ``CANFAR_REGISTRY__USERNAME/SECRET`` environment.
    """
    host = registry_host(image)
    for config in (session.config, Configuration()):
        lookup = getattr(config, "registry_credential", None)
        if lookup is None:
            continue
        credential = lookup(host)
        if credential is not None:
            return credential
    return None


def _registry_env(credential: Any) -> dict[str, str]:
    """Harbor pull credentials forwarded to headless workers."""
    secret = credential.secret
    if hasattr(secret, "get_secret_value"):
        secret = secret.get_secret_value()
    return {
        "CANFAR_REGISTRY__USERNAME": str(credential.username),
        "CANFAR_REGISTRY__SECRET": str(secret),
    }


def parse_probe_logs(logs: str) -> dict[str, Any]:
    worker_ip = None
    checks: list[dict[str, str]] = []
    overall = "UNKNOWN"
    for line in logs.splitlines():
        if line.startswith("WORKER_IP="):
            worker_ip = line.split("=", 1)[1].strip()
            continue
        match = re.match(r"PROBE worker->manager:(\d+) (PASS|FAIL)", line)
        if match:
            checks.append({"port": match.group(1), "result": match.group(2)})
            continue
        if line.startswith("PROBE_RESULT "):
            overall = line.split(" ", 1)[1].strip()
    return {"worker_ip": worker_ip, "checks": checks, "result": overall}


def manager_to_worker_probe(
    manager_ip: str, worker_ip: str, ports: list[int]
) -> list[dict[str, str]]:
    import socket

    results: list[dict[str, str]] = []
    for port in ports:
        label = f"manager->worker:{port}"
        try:
            with socket.create_connection((worker_ip, port), timeout=10):
                results.append({"check": label, "result": "PASS"})
        except OSError:
            results.append({"check": label, "result": "FAIL"})
    return results

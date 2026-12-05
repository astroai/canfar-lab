"""CANFAR session API helpers for AstroAI Ray clusters.

Moved from the ray-manager container (``ray/manager/canfar_ops.py``) so cluster
lifecycle is a single library in ``canfar_workload``. Requires the
canfar client.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

from canfar_workload.canfar_config import use_private_canfar_config

use_private_canfar_config()

from canfar.models.config import Configuration  # noqa: E402
from canfar.sessions import Session  # noqa: E402

logger = logging.getLogger(__name__)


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


class LaunchError(RuntimeError):
    """A Skaha launch failed; ``launches`` lists sessions that did start.

    ``refused`` is True when Skaha rejected every failed replica with a 4xx
    (bad image, bad args): retrying the same request will not help.
    ``unsure`` names replicas whose request timed out or got a 5xx and that
    were not found by name afterwards: Skaha may still list them later.
    """

    def __init__(
        self,
        message: str,
        *,
        launches: list[SessionLaunch] | None = None,
        refused: bool = False,
        unsure: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.launches = list(launches or [])
        self.refused = refused
        self.unsure = list(unsure or [])


class CanfarOps:
    @property
    def _private_images(self) -> set[str]:
        """Images that needed the Harbor credential (this process)."""
        return self.__dict__.setdefault("_private_image_cache", set())

    def _fresh_session(self) -> Session:
        """New session client so registry/auth config reflects current env."""
        use_private_canfar_config()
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
        private: bool | None = None,
        name_probes: int = 6,
    ) -> list[SessionLaunch]:
        """Launch *replicas* headless sessions; ``cores``/``ram`` None = flexible.

        After a timeout or 5xx the session list is searched for the replica
        names up to *name_probes* times (2 s, 4 s, ... apart; ~30 s for 6).
        A caller that must not block (the autoscaler's update loop) passes 1
        and tracks :attr:`LaunchError.unsure` names itself.

        ``private=None`` (default) tries a public launch first and retries with
        the saved Harbor credential only when Skaha rejects it and a
        credential exists (CANFAR_REGISTRY__* or ``canfar registry login``).
        Images that needed it are remembered for this process. The credential
        is sent to Skaha as a header only, never in the session env.

        Raises :class:`LaunchError` carrying Skaha's error text; sessions that
        did start before a failure are in ``LaunchError.launches``.
        """
        session = self._fresh_session()
        want_private = private if private is not None else image in self._private_images
        has_credential = _registry_credential(session, image) is not None
        if want_private and not has_credential:
            host = registry_host(image)
            raise LaunchError(
                f"{image} needs a Harbor credential for {host}. Run: canfar registry "
                f"login {host}, or ask the image owner to label the tag public."
            )
        kwargs: dict[str, Any] = {
            "name": name,
            "image": image,
            "cores": cores,
            "ram": ram,
            "gpu": gpu,
            "kind": "headless",
            "cmd": cmd,
            "args": args,
            "env": dict(env) if env else None,
        }
        started, failed = self._create_with_policy(session, kwargs, replicas, private=want_private)
        # A timeout or 5xx does not mean Skaha refused: it often created the
        # session anyway (slow image pull). Look those replicas up by name so
        # they are tracked, not relaunched next to an untracked twin.
        unsure = [n for n, exc in failed.items() if not _is_client_error(exc)]
        if unsure and name_probes > 0:
            for found_name, sid in self._resolve_names(unsure, attempts=name_probes).items():
                started[found_name] = sid
                failed.pop(found_name, None)
        refused = [exc for exc in failed.values() if _is_client_error(exc)]
        if refused and not want_private and private is None and has_credential:
            logger.info(
                "public launch of %s rejected (%s); retrying private",
                image,
                _skaha_error_text(refused[0]),
            )
            retry = [n for n, exc in failed.items() if _is_client_error(exc)]
            more, more_failed = self._create_with_policy(
                session, kwargs, len(retry), private=True, offset=len(started)
            )
            if more or not more_failed:
                self._private_images.add(image)
            for retried in retry:
                failed.pop(retried, None)
            started.update(more)
            failed.update(more_failed)
        launches = [SessionLaunch(session_id=sid, name=n) for n, sid in started.items()]
        if failed:
            first = next(iter(failed.values()))
            refused = all(_is_client_error(e) for e in failed.values())
            verb = "refused" if refused else "did not start"
            texts = list(dict.fromkeys(_skaha_error_text(e) for e in failed.values()))
            hint = launch_hint(
                failed.values(), image=image, kind="headless", logged_in=has_credential
            )
            raise LaunchError(
                f"Skaha {verb} {len(failed)} of {replicas} '{name}' session(s): "
                + "; ".join(texts)
                + (f". {hint}" if hint else ""),
                launches=launches,
                refused=refused,
                unsure=[n for n, e in failed.items() if not _is_client_error(e)],
            ) from first
        if not launches:
            raise LaunchError("CANFAR session create returned no session ID")
        return launches

    def _create_with_policy(
        self,
        session: Session,
        kwargs: dict[str, Any],
        replicas: int,
        *,
        private: bool,
        offset: int = 0,
    ) -> tuple[dict[str, str], dict[str, BaseException]]:
        """``session.create`` with ``errors='raise'``, per replica session name.

        Returns ``({name: session id}, {name: error})``. The canfar client
        names replica *k* ``<name>-<k>`` (just ``<name>`` for one) and reports
        failures keyed by 1-based replica number, with the IDs of the replicas
        that did start, in order, as ``results``.
        """
        if replicas <= 0:
            return {}, {}
        call = dict(kwargs)
        if offset:
            call["name"] = f"{kwargs['name']}-r{offset}"
        base = call["name"]
        names = [base] if replicas == 1 else [f"{base}-{k}" for k in range(1, replicas + 1)]
        try:
            ids = session.create(**call, replicas=replicas, private=private, errors="raise")
        except Exception as exc:  # noqa: BLE001 — classify per replica below
            partial = [str(i).strip() for i in getattr(exc, "results", None) or []]
            errors = getattr(exc, "errors", None)
            if isinstance(errors, dict) and errors:
                failed = {
                    names[int(k) - 1]: err
                    for k, err in errors.items()
                    if str(k).isdigit() and 1 <= int(k) <= replicas
                }
                ok_names = [n for n in names if n not in failed]
            else:
                failed = {n: exc for n in names[len(partial) :]}
                ok_names = names[: len(partial)]
            return dict(zip(ok_names, partial, strict=False)), failed
        ids = [str(i).strip() for i in ids or [] if str(i).strip()]
        started = dict(zip(names, ids, strict=False))
        # No ID back for a replica: Skaha may still have created it.
        missing = names[len(ids) :]
        return started, {n: RuntimeError("Skaha returned no session ID") for n in missing}

    def create_contributed(
        self,
        *,
        name: str,
        image: str,
        cores: int | None = 2,
        ram: int | None = 8,
    ) -> SessionLaunch:
        """Launch a contributed session (ray-manager). Does not pass ``-e`` env.

        ``cores``/``ram`` None asks Skaha for flexible resources.
        """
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
                    errors="raise",
                )
                or []
            )
        except Exception as exc:  # noqa: BLE001 — Skaha may still accept the session
            create_error = exc
            ids = []
        if create_error is not None and _is_client_error(create_error):
            # Skaha refused (session limit, image not allowed): say why, no probe.
            hint = launch_hint([create_error], image=image, kind="contributed")
            raise RuntimeError(
                f"Skaha refused the '{name}' session: {_skaha_error_text(create_error)}"
                + (f". {hint}" if hint else "")
            ) from create_error
        if not ids:
            ids = self._resolve_ids_by_name(name=name, replicas=1)
        if not ids:
            detail = f" ({_skaha_error_text(create_error)})" if create_error else ""
            raise RuntimeError(
                f"CANFAR session create returned no session ID{detail}"
            ) from create_error
        return SessionLaunch(session_id=str(ids[0]).strip(), name=name)

    _MANAGER_NAMES = frozenset({"raymgr", "orx-ray-stg", "ray-manager", "astroai-compute"})

    def find_manager(self) -> dict[str, Any] | None:
        """Running or Pending ray-manager session, if any.

        Callers delete what this returns (``cluster stop``, a manager
        replacement), so a row must run a ray-manager image; a session that
        only shares one of the names is someone else's work. The names alone
        decide only for a row that carries no image.
        """
        for row in self.list_sessions():
            status = str(row.get("status") or "")
            if status not in {"Running", "Pending"}:
                continue
            image = str(row.get("image") or row.get("imageName") or "").lower()
            name = str(row.get("name") or "").lower()
            if "ray-manager" in image or (not image and name in self._MANAGER_NAMES):
                return row
        return None

    def _resolve_ids_by_name(self, *, name: str, replicas: int) -> list[str]:
        """Probe the session catalog when create returns no IDs."""
        expected = [name] if replicas == 1 else [f"{name}-{i}" for i in range(1, replicas + 1)]
        found = self._resolve_names(expected)
        return [found[n] for n in expected if n in found]

    def _resolve_names(self, expected: list[str], *, attempts: int = 6) -> dict[str, str]:
        """``{name: session id}`` for live sessions named in *expected* (retries)."""
        found: dict[str, str] = {}
        replicas = len(expected)
        for attempt in range(1, attempts + 1):
            try:
                # Own sessions only — view=all strips id/name (platform privacy).
                rows = self._fresh_session().fetch()
            except Exception:  # noqa: BLE001 — catalog race; retry
                rows = []
            for row in rows or []:
                row_name = str(row.get("name") or "")
                row_id = str(row.get("id") or "").strip()
                gone = str(row.get("status") or "") in _GONE_STATUSES
                if row_name in expected and row_id and not gone:
                    found[row_name] = row_id
            if len(found) >= replicas or attempt == attempts:
                break
            time.sleep(attempt * 2)
        return found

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
        return row_failure_detail(self.session_info(session_id) or {})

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


def row_failure_detail(row: dict[str, Any]) -> str | None:
    """Why Skaha says a session ended (``key=value``), from a listing or info row."""
    for key in ("statusMessage", "message", "reason", "statusDetails", "exitCode"):
        val = row.get(key)
        if val not in (None, ""):
            return f"{key}={val}"
    return None


_DEFAULT_REGISTRY_HOST = "images.canfar.net"
# A session in one of these is not the one a create just started.
_GONE_STATUSES = frozenset({"Terminating", "Failed", "Error", "Succeeded", "Completed"})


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


def _is_client_error(exc: BaseException) -> bool:
    """True for a Skaha 4xx (bad request, image not allowed); False otherwise."""
    for err in _http_errors(exc):
        status = getattr(getattr(err, "response", None), "status_code", None)
        if status is not None and 400 <= int(status) < 500:
            return True
    return False


def _http_errors(exc: BaseException) -> list[BaseException]:
    errors = getattr(exc, "errors", None)
    if isinstance(errors, dict) and errors:
        return list(errors.values())
    return [exc]


def launch_hint(errors: Any, *, image: str, kind: str, logged_in: bool = False) -> str:
    """What to do about a launch Skaha refused (4xx), or ``""``.

    Skaha refuses a Harbor image that does not carry the label of the session
    type (``headless``, ``contributed``) or that it cannot pull without a
    registry credential; 401 is the CANFAR login itself.
    """
    statuses: set[int] = set()
    texts: list[str] = []
    for exc in errors:
        for err in _http_errors(exc):
            status = getattr(getattr(err, "response", None), "status_code", None)
            if status is not None and 400 <= int(status) < 500:
                statuses.add(int(status))
                texts.append(_skaha_error_text(err).lower())
    if not statuses:
        return ""
    text = " ".join(texts)
    host = registry_host(image)
    if statuses == {401}:
        return "CANFAR did not accept your login: run `canfar login`, then retry."
    if "illegal group reference" in text:
        return "Skaha rejects '$' in session args and env; put the logic in a script on /arc."
    if re.search(r"limit|quota|exceed|maximum|too many|insufficient", text):
        return ""
    login = (
        f"run `canfar registry login {host}` again (your saved credential was refused)"
        if logged_in
        else f"run `canfar registry login {host}` (a Harbor CLI secret)"
    )
    if re.search(r"unauthori[sz]ed|denied|forbidden|credential|pull|private", text):
        return (
            f"Skaha could not pull {image}: {login}, or give the tag the Harbor "
            f"`{kind}` label so it is public."
        )
    return (
        f"If {image} is not labelled for {kind} sessions: in Harbor ({host}) add the "
        f"`{kind}` label to that tag; if it is private, {login}."
    )


def _skaha_error_text(exc: BaseException, *, limit: int = 400) -> str:
    """Skaha's own error text (HTTP status + body) for status and logs."""
    parts: list[str] = []
    for err in _http_errors(exc):
        response = getattr(err, "response", None)
        status = getattr(response, "status_code", None)
        body = ""
        try:
            body = (response.text or "").strip() if response is not None else ""
        except Exception:  # noqa: BLE001 — streamed or closed body
            body = ""
        text = f"HTTP {status}: {body}" if status is not None else (body or str(err))
        text = " ".join(text.split())
        if text not in parts:
            parts.append(text)
    return ("; ".join(parts) or type(exc).__name__)[:limit]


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

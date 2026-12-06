"""Submit and watch Ray Jobs (the cluster itself is ``canfar lab cluster start``)."""

from __future__ import annotations

import json
import shlex
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .models import DataProductRef, ResourceRequest, RunSpec, RunStatus

_DEFAULT_JOBS_ADDRESS = "http://127.0.0.1:8265"
_ADDRESS_HINT = (
    "Cannot reach the Ray cluster. Start one with `canfar lab cluster start` "
    "(or Studio Settings > Cluster), wait until it is ready, then retry. "
    "Address discovery is automatic "
    "(CANFAR_RAY_JOBS_ADDRESS / live manager / persisted connect URL); "
    "inside the manager session localhost:8265 is used. "
    "Do not invent hostnames like ray-manager:8265."
)
_RAY_MISSING_HINT = (
    "Ray is not installed in this Python. Run inside a ray-manager / ray-worker "
    "image (or install Ray in this venv) to use the Jobs client. "
    "Cluster lifecycle (`canfar lab cluster ...`) does not need Ray."
)


def _job_submission_client_class() -> type[Any]:
    """Import the Ray Jobs client lazily; raise a clear error when Ray is absent."""
    try:
        from ray.job_submission import JobSubmissionClient
    except ImportError as exc:  # noqa: BLE001 — any failure to import ray is actionable
        raise RuntimeError(_RAY_MISSING_HINT) from exc
    return JobSubmissionClient


def make_jobs_client(address: str, *, cls: type[Any] | None = None) -> Any:
    """A Ray ``JobSubmissionClient`` that authenticates on CANFAR.

    Sends ``Authorization: Bearer <ray token>`` (and ``X-Ray-Authorization``;
    see :mod:`canfar_workload.ray_auth`) on every request, and presents the
    CADC x509 proxy (``CANFAR_CLIENT_CERT`` or ``~/.ssl/cadcproxy.pem``) to the
    session ingress through the client's ``_do_request`` hook. Plain-HTTP
    addresses (the head itself, or a headless manager's pod IP) get the token
    only.
    """
    from .manager_client import _client_cert
    from .ray_auth import ray_auth_headers

    base = cls or _job_submission_client_class()
    headers = ray_auth_headers(url=address)
    # Only the HTTPS session ingress wants the x509 proxy; the head's own
    # dashboard (127.0.0.1, or a headless manager's pod IP) takes the token.
    cert = _client_cert() if address.startswith("https://") else None

    class _CanfarJobClient(base):  # type: ignore[misc,valid-type]
        def _do_request(self, method: str, endpoint: str, **kwargs: Any) -> Any:
            if cert is not None:
                kwargs.setdefault("cert", cert)
            return super()._do_request(method, endpoint, **kwargs)

    _CanfarJobClient.__name__ = "CanfarJobClient"
    return _CanfarJobClient(address, headers=headers)


def resolve_jobs_address(address: str | None = None) -> str:
    """Resolve the Ray Jobs / Dashboard URL without guessing cluster DNS.

    Same discovery as :func:`canfar_workload.dashboard.resolve_dashboard_url`
    (explicit → env → live ray-manager → persisted connect URL), then
    localhost:8265 for the manager session itself.
    """
    from .dashboard import resolve_dashboard_url

    discovered = resolve_dashboard_url(address)
    if discovered:
        return discovered
    return _DEFAULT_JOBS_ADDRESS


class RayExecutor:
    """Submit driver commands through the Ray Jobs API.

    Does not start workers. Use ``canfar lab cluster start`` for that.
    With no ``address``, discovers the manager (env / live ``canfar ps`` /
    persisted connect URL), else localhost:8265 inside the manager session.
    """

    def __init__(self, address: str | None = None, *, client: Any | None = None) -> None:
        if client is None:
            resolved = resolve_jobs_address(address)
            cls = _job_submission_client_class()
            try:
                client = make_jobs_client(resolved, cls=cls)
            except Exception as exc:  # noqa: BLE001 — surface actionable hint
                from .ray_auth import RayAuthError, is_auth_failure, token_refused_message

                if is_auth_failure(exc):
                    detail = str(exc).strip().splitlines()[0] if str(exc).strip() else ""
                    raise RayAuthError(token_refused_message(resolved, detail)) from exc
                why = (str(exc).strip().splitlines() or [type(exc).__name__])[0][:300]
                raise ConnectionError(f"{_ADDRESS_HINT} (tried {resolved!r}: {why})") from exc
        self._client = client

    def submit(self, spec: RunSpec) -> str:
        runtime_env: dict[str, Any] = {"env_vars": dict(spec.environment)}
        if spec.working_directory is not None:
            runtime_env["working_dir"] = spec.working_directory
        metadata = {"astroai_run_id": spec.run_id}
        metadata.update({str(key): str(value) for key, value in spec.metadata.items()})
        metadata["astroai_contract"] = "astroai-workload.v1"
        metadata["astroai_resources"] = json.dumps(
            spec.resources.to_dict(), sort_keys=True, separators=(",", ":")
        )
        metadata["astroai_inputs"] = json.dumps(
            [product.to_dict() for product in spec.inputs],
            sort_keys=True,
            separators=(",", ":"),
        )
        metadata["astroai_expected_outputs"] = json.dumps(
            [product.to_dict() for product in spec.expected_outputs],
            sort_keys=True,
            separators=(",", ":"),
        )
        if spec.resources.memory_bytes is not None:
            metadata["astroai_memory_bytes"] = str(spec.resources.memory_bytes)
        if spec.resources.walltime_seconds is not None:
            metadata["astroai_walltime_seconds"] = str(spec.resources.walltime_seconds)
        submit_kwargs: dict[str, Any] = {
            "entrypoint": shlex.join(spec.command),
            "submission_id": spec.run_id,
            "runtime_env": runtime_env,
            "metadata": metadata,
            "entrypoint_num_cpus": spec.resources.cpus,
            "entrypoint_num_gpus": spec.resources.gpus,
            "entrypoint_resources": dict(spec.resources.custom),
        }
        # Honor memory as a real Ray Jobs entrypoint reservation (not metadata-only).
        if spec.resources.memory_bytes is not None:
            submit_kwargs["entrypoint_memory"] = spec.resources.memory_bytes
        return str(self._client.submit_job(**submit_kwargs))

    def submit_raw(self, **kwargs: Any) -> str:
        """``JobSubmissionClient.submit_job`` with the caller's own arguments.

        For drivers that need more than :class:`RunSpec` says (a
        ``runtime_env`` with a staged working_dir, ``entrypoint_num_cpus=0``).
        """
        return str(self._client.submit_job(**kwargs))

    def status(self, run_id: str) -> RunStatus:
        raw = self._client.get_job_status(run_id)
        value = str(getattr(raw, "value", raw)).lower()
        return {
            "pending": RunStatus.PENDING,
            "running": RunStatus.RUNNING,
            "succeeded": RunStatus.SUCCEEDED,
            "completed": RunStatus.SUCCEEDED,
            "failed": RunStatus.FAILED,
            "stopped": RunStatus.STOPPED,
            "stopping": RunStatus.STOPPED,
            "cancelled": RunStatus.STOPPED,
            "canceled": RunStatus.STOPPED,
        }.get(value, RunStatus.UNKNOWN)

    def cancel(self, run_id: str) -> None:
        self._client.stop_job(run_id)

    def logs(self, run_id: str) -> str:
        return str(self._client.get_job_logs(run_id))

    def list_jobs(self) -> list[dict[str, Any]]:
        """Return Jobs known to the Dashboard API (newest-friendly summary rows)."""
        raw = self._client.list_jobs()
        rows: list[dict[str, Any]] = []
        for job in raw or ():
            if isinstance(job, dict):
                rows.append(dict(job))
                continue
            status = getattr(job, "status", None)
            status_value = getattr(status, "value", status)
            rows.append(
                {
                    "submission_id": getattr(job, "submission_id", None)
                    or getattr(job, "job_id", None),
                    "job_id": getattr(job, "job_id", None),
                    "status": str(status_value).lower() if status_value is not None else None,
                    "entrypoint": getattr(job, "entrypoint", None),
                    "start_time": getattr(job, "start_time", None),
                    "end_time": getattr(job, "end_time", None),
                    "metadata": dict(getattr(job, "metadata", None) or {}),
                }
            )
        return rows

    def wait(
        self,
        run_id: str,
        *,
        poll_interval: float = 2.0,
        timeout: float | None = None,
        on_status: Callable[[RunStatus], None] | None = None,
    ) -> tuple[RunStatus, str]:
        """Block until *run_id* reaches a terminal status.

        Returns ``(status, logs)``.  When *timeout* expires the job's current
        (not terminal) status is returned: the wait ends, the job does not.
        *on_status* is called with each new status.
        """
        start = time.monotonic()
        last: RunStatus | None = None
        while True:
            status = self.status(run_id)
            if on_status is not None and status is not last:
                on_status(status)
            last = status
            if status.terminal:
                return status, self.logs(run_id)
            if timeout is not None and (time.monotonic() - start) >= timeout:
                return status, self.logs(run_id)
            time.sleep(poll_interval)

    def submit_and_wait(
        self,
        spec: RunSpec,
        *,
        poll_interval: float = 2.0,
        timeout: float | None = None,
    ) -> tuple[RunStatus, str]:
        """Submit a run and block until it finishes.  Returns ``(status, logs)``."""
        self.submit(spec)
        return self.wait(spec.run_id, poll_interval=poll_interval, timeout=timeout)


def run_script(
    script: str | Path,
    *,
    address: str | None = None,
    cpus: float = 0,
    memory: str | None = None,
    gpus: float = 0,
    args: list[str] | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
    working_directory: str | None = None,
    run_id: str | None = None,
    inputs: list[str] | None = None,
    expected_outputs: list[str] | None = None,
    progress: Callable[[str], None] | None = None,
) -> tuple[RunStatus, str]:
    """Run a Python script on the Ray cluster and wait until it finishes.

    The cluster must already be up. This does not start workers.

    ``cpus`` defaults to 0 so the driver runs on the head (which advertises no
    CPUs) and every worker CPU goes to the job's tasks.

    ``memory`` (for example ``"4GiB"``) reserves RAM for the driver process.
    Leave it unset unless the cluster actually has that RAM free.

    ``inputs`` / ``expected_outputs`` are URIs recorded on the Ray job
    (same fields as ``RunSpec``). They are not copied for you.

    Ray uploads the working directory (the script's folder unless
    *working_directory* is given) and runs the job inside it, so the script
    is named relative to it; a script outside it keeps its absolute path.

    *progress* gets one line when the job is submitted and one per status
    change.

    Returns ``(status, logs)``.
    """
    script_path = Path(script)
    if not script_path.exists():
        raise FileNotFoundError(f"Script not found: {script_path}")

    workdir = Path(working_directory).resolve() if working_directory else None
    resolved = script_path.resolve()
    if workdir is None:
        workdir = resolved.parent
    try:
        script_arg = resolved.relative_to(workdir).as_posix()
    except ValueError:
        script_arg = str(resolved)
    command = ["python", script_arg]
    if args:
        command.extend(args)

    resources = ResourceRequest(cpus=cpus, gpus=gpus)
    if memory is not None:
        resources = ResourceRequest(cpus=cpus, gpus=gpus, memory=memory)

    spec = RunSpec(
        run_id=run_id or f"run-{uuid.uuid4().hex[:8]}",
        command=tuple(command),
        resources=resources,
        environment=env or {},
        working_directory=str(workdir),
        inputs=tuple(DataProductRef(uri) for uri in inputs or ()),
        expected_outputs=tuple(DataProductRef(uri) for uri in expected_outputs or ()),
    )

    ex = RayExecutor(address=address)
    if progress is None:
        return ex.submit_and_wait(spec, timeout=timeout)
    ex.submit(spec)
    progress(f"submitted {spec.run_id} (driver: {_driver_where(cpus, gpus)})")
    return ex.wait(
        spec.run_id,
        timeout=timeout,
        on_status=lambda status: progress(_status_line(status)),
    )


def _driver_where(cpus: float, gpus: float) -> str:
    if not cpus and not gpus:
        return "on the head"
    return "on a worker; the cluster adds one if none is free"


def _status_line(status: RunStatus) -> str:
    notes = {
        RunStatus.PENDING: "waiting for the driver to start "
        "(new workers take a minute or more; `canfar lab cluster status`)",
        RunStatus.RUNNING: "",
    }
    note = notes.get(status, "")
    return f"{status.value}" + (f": {note}" if note else "")

"""Ray cluster start/stop/status, dashboard link and recent jobs.

Thin wrappers over the ``canfar_workload`` payload functions that already back
``canfar lab cluster`` and the MCP tools. :func:`status` never raises for a
cluster that is simply not running; it reports ``running: False`` instead.
Start/stop raise :class:`LabError` with the manager's message on failure.
"""

from __future__ import annotations

import contextlib
import os
from typing import Any

from canfar_lab.errors import LabError

_RUNTIME_ERRORS: tuple[type[BaseException], ...] = (RuntimeError, ConnectionError, OSError)


def _errors() -> tuple[type[BaseException], ...]:
    """Errors the workload layer raises for an absent or unreachable manager."""
    extra: list[type[BaseException]] = []
    try:
        import httpx

        extra.append(httpx.HTTPError)
    except ImportError:
        pass
    return _RUNTIME_ERRORS + tuple(extra)


def _message(exc: BaseException) -> str:
    return str(exc).strip() or type(exc).__name__


def dashboard_url(address: str | None = None) -> str | None:
    from canfar_workload.cli import dashboard_url_payload

    try:
        return dashboard_url_payload(address)
    except _errors():
        return None


_ADDRESS_ENV = ("CANFAR_RAY_JOBS_ADDRESS", "ASTROAI_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL")


def _list_manager() -> tuple[str | None, bool | None, str | None]:
    """(connect URL, manager session visible, manager id) from the CANFAR listing.

    ``visible`` is ``None`` when the listing could not be made (not logged in,
    Skaha error): unknown, which is not the same as "no manager".
    """
    from canfar_workload.canfar_ops import CanfarOps
    from canfar_workload.dashboard import persist_connect_url

    try:
        ops = CanfarOps()
        if not ops.auth_status().authenticated:
            return None, None, None
        row = ops.find_manager()
    except Exception:  # noqa: BLE001 — discovery must never raise to callers
        return None, None, None
    if not row:
        return None, False, None
    connect = str(row.get("connectURL") or row.get("connectUrl") or "").strip()
    manager_id = str(row.get("id") or row.get("sessionId") or "").strip() or None
    if connect:
        with contextlib.suppress(Exception):
            persist_connect_url(f"mgr-{manager_id or 'discovered'}", connect)
    return (connect or None), True, manager_id


def _live_manager() -> tuple[str | None, bool | None, str | None]:
    """(jobs address, manager session visible, manager session id) from CANFAR.

    A contributed manager has a connect URL; a headless one is reached on the
    pod IP its ``head.json`` records. ``visible`` is ``None`` when unknown.
    """
    from canfar_workload.dashboard import headless_jobs_url, jobs_url_from_connect

    connect, visible, manager_id = _list_manager()
    if connect:
        return jobs_url_from_connect(connect), visible, manager_id
    return (headless_jobs_url(manager_id) if visible else None), visible, manager_id


def _forget_stale_address() -> None:
    """The boot-time export pointed at a manager that is gone: drop it everywhere."""
    from canfar_workload.dashboard import clear_persisted_connect_urls

    for name in _ADDRESS_ENV:
        os.environ.pop(name, None)
    with contextlib.suppress(Exception):
        clear_persisted_connect_urls()


def _not_running(state: str, message: str, detail: str = "", **extra: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "running": False,
        "state": state,
        "message": message,
        "detail": detail,
        "dashboard_url": None,
        **extra,
    }


def status(address: str | None = None) -> dict[str, Any]:
    """Manager phase, workers and dashboard URL; ``running: False`` when none is up.

    ``state`` is ``running``, ``none``, ``starting`` (a manager session exists
    but has no address yet), ``unreachable`` (it exists but does not answer)
    or ``unauthorized`` (it answered and refused the Ray token or CANFAR login).
    A Jobs address exported at session start can name a manager that has
    since gone; then the live CANFAR listing decides, and the stale address
    is forgotten.
    """
    from canfar_workload.cli import cluster_status_payload
    from canfar_workload.ray_auth import RayAuthError

    try:
        payload = cluster_status_payload(address)
    except RayAuthError as exc:
        # Something answered and refused us: a running cluster, not "none".
        return _not_running(
            "unauthorized",
            "A cluster is running but refused your credentials (Ray token or CANFAR login).",
            _message(exc),
        )
    except _errors() as exc:
        detail = _message(exc)
        exported = address is None and any(os.environ.get(n) for n in _ADDRESS_ENV)
        # An explicit address that fails is just down; with none, ask CANFAR.
        live, visible, manager_id = _live_manager() if address is None else (None, None, None)
        if exported and live:
            try:
                payload = cluster_status_payload(live)
            except _errors() as retry_exc:
                detail = _message(retry_exc)
            else:
                os.environ["CANFAR_RAY_JOBS_ADDRESS"] = live
                return _running(payload, live)
        if exported and visible is False:
            # Only when CANFAR answered and has no manager: a failed listing
            # (expired login, Skaha error) must not drop a working address.
            _forget_stale_address()
        if visible and not live:
            return _not_running(
                "starting",
                "A cluster is starting. This usually takes a minute or two.",
                detail,
                manager_id=manager_id,
            )
        if visible:
            return _not_running(
                "unreachable",
                "A cluster session exists but is not answering. It may still be starting; "
                "if this lasts, stop it and start a new one.",
                detail,
                manager_id=manager_id,
            )
        return _not_running("none", "No cluster is running.", detail)
    return _running(payload, address)


def _running(payload: dict[str, Any], address: str | None) -> dict[str, Any]:
    cluster = payload.get("cluster") or {}
    return {
        "ok": True,
        "running": True,
        "state": "running",
        "address": address,
        "phase": cluster.get("phase") or "Idle",
        "ray_address": payload.get("ray_address"),
        "nodes_alive": payload.get("ray_nodes_alive"),
        "workers_joined": payload.get("joined_workers"),
        "workers": payload.get("workers") or [],
        "authenticated": bool((payload.get("auth") or {}).get("authenticated")),
        "dashboard_url": dashboard_url(address),
        "max_workers": cluster.get("max_workers"),
        "raw": payload,
    }


def start(
    *,
    max_workers: int | None = None,
    cores: int | None = None,
    ram: int | None = None,
    gpus: int | None = None,
    idle_timeout_minutes: int | None = None,
    timeout: int = 1800,
) -> dict[str, Any]:
    """Start (or reuse) the autoscaling Ray cluster and wait until it is ready.

    Shape arguments left at None keep the cluster's pools as they are.
    """
    from canfar_workload.cli import cluster_start_payload

    try:
        payload = cluster_start_payload(
            max_workers=max_workers,
            cores=cores,
            ram=ram,
            gpus=gpus,
            idle_timeout_minutes=idle_timeout_minutes,
            timeout=timeout,
        )
    except _errors() as exc:
        raise LabError(f"Cluster start failed: {_message(exc)}") from exc
    return {"ok": True, **payload}


def stop() -> dict[str, Any]:
    """Tear down workers and the ray-manager session."""
    from canfar_workload.cli import cluster_stop_payload

    try:
        payload = cluster_stop_payload()
    except _errors() as exc:
        raise LabError(f"Cluster stop failed: {_message(exc)}") from exc
    return {"ok": True, **payload}


def jobs(address: str | None = None, *, limit: int = 10) -> dict[str, Any]:
    """Most recent jobs on the running cluster (empty when none is up)."""
    from canfar_workload.cli import job_list_payload

    try:
        rows = list(job_list_payload(address).get("jobs") or [])
    except _errors() as exc:
        return {"ok": True, "jobs": [], "detail": _message(exc)}
    rows.sort(key=lambda j: j.get("start_time") or 0, reverse=True)
    return {
        "ok": True,
        "jobs": [
            {
                "id": str(j.get("submission_id") or j.get("job_id") or ""),
                "status": str(j.get("status") or ""),
                "entrypoint": str(j.get("entrypoint") or ""),
                "start_time": j.get("start_time"),
                "end_time": j.get("end_time"),
                "message": str(j.get("message") or ""),
            }
            for j in rows[: max(limit, 0)]
        ],
    }


# --------------------------------------------------------------------------
# Worker images (Settings → Cluster)
# --------------------------------------------------------------------------

_LIVE_KEYS = ("running", "starting", "pending", "last_error", "last_error_at", "blocked")


def _status_file(config: Any) -> dict[str, Any]:
    import json

    try:
        data = json.loads(config.status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def pools(autoscaler: dict[str, Any] | None = None, *, live: bool = False) -> dict[str, Any]:
    """The cluster's pools and their worker images, for the Settings picker.

    From ``cluster.json`` (the built-in ``cpu`` pool when there is none yet).
    With *live*, each pool also carries the autoscaler's counts, last error
    and ``blocked`` reason (from *autoscaler*, or the provider's status file).
    """
    from canfar_workload.cluster_config import expand_image, load_cluster_config
    from canfar_workload.pools import DEFAULT_WORKER_IMAGE, WORKER_IMAGES, default_pools

    error = None
    try:
        config = load_cluster_config()
    except ValueError as exc:  # a cluster.json this version cannot use
        config, error = None, _message(exc)
    configured = config.pools if config is not None else default_pools()
    auto_pools: dict[str, Any] = {}
    if live:
        auto = autoscaler or (_status_file(config) if config is not None else {})
        auto_pools = dict((auto or {}).get("pools") or {})
    rows = []
    for name, pool in configured.items():
        row: dict[str, Any] = {
            "name": name,
            "image": pool.image,
            "image_ref": expand_image(pool.image),
            "choice": pool.image if pool.image in WORKER_IMAGES else "custom",
            "shape": pool.shapes()[0].describe(),
            "min_workers": pool.min_workers,
            "max_workers": pool.max_workers,
        }
        state = auto_pools.get(name) or {}
        row.update({k: state.get(k) for k in _LIVE_KEYS if k in state})
        rows.append(row)
    return {
        "configured": config is not None,
        "cluster": config.name if config is not None else None,
        "error": error,
        "pools": rows,
        "images": [{"value": k, "label": v} for k, v in WORKER_IMAGES.items()],
        "default_image": DEFAULT_WORKER_IMAGE,
    }


def _older_manager_running() -> bool:
    """A ray-manager is up but there is no cluster.json: an older CLI started it."""
    try:
        from canfar_workload.canfar_ops import CanfarOps

        return CanfarOps().find_manager() is not None
    except Exception:  # noqa: BLE001 — cannot tell (no login): do not block the choice
        return False


def set_worker_image(image: str, pool: str | None = None) -> dict[str, Any]:
    """Make *image* the worker image of *pool* (all pools when ``None``).

    Saved in the cluster's ``cluster.json``, so **Start** reuses it and a
    running cluster launches new workers with it (running ones keep theirs).
    *image* is ``ray-worker``, ``improc``, ``specproc`` or a full reference.
    """
    from canfar_workload.cli import _cluster_control_lock
    from canfar_workload.cluster_config import (
        ClusterConfig,
        expand_image,
        load_cluster_config,
        save_cluster_config,
    )
    from canfar_workload.pools import check_worker_image, image_notes, normalize_worker_image

    with image_notes() as notes:
        image = normalize_worker_image(str(image or "").strip())
    problem = check_worker_image(image)
    if problem:
        raise LabError(problem[0].upper() + problem[1:] + ".")
    try:
        with _cluster_control_lock():
            try:
                config = load_cluster_config()
            except ValueError as exc:
                raise LabError(
                    f"Your cluster config cannot be read: {_message(exc)}",
                    hint="Fix or remove ~/.canfar/lab/ray/clusters/<name>/cluster.json.",
                ) from exc
            created = config is None
            if config is None:
                if _older_manager_running():
                    raise LabError(
                        "A cluster started by an older canfar-lab is running and has no "
                        "pools to change.",
                        hint="Stop it here, then choose the image and start the cluster.",
                    )
                config = ClusterConfig()
            if pool is not None and pool not in config.pools:
                raise LabError(
                    f"The cluster has no pool {pool!r} (pools: {', '.join(config.pools)})."
                )
            targets = [pool] if pool is not None else list(config.pools)
            changed = [name for name in targets if config.pools[name].image != image]
            for name in targets:
                config.pools[name].image = image
            config.validate()
            if changed or created:
                save_cluster_config(config)
    except RuntimeError as exc:  # the control lock is busy
        raise LabError(_message(exc)) from exc
    return {
        "ok": True,
        "image": image,
        "image_ref": expand_image(image),
        "pools": targets,
        "changed": changed,
        "notes": notes,
    }

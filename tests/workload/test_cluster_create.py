"""create_cluster / retry_worker / startup GC against a fake CANFAR and Ray."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from canfar_workload import cluster as cl
from canfar_workload.canfar_ops import AuthStatus, SessionLaunch
from canfar_workload.settings import ManagerSettings
from canfar_workload.state_store import ClusterState, StateStore, WorkerRecord

PASSED = {"passed": True, "manager_ip": "10.0.0.1"}


@pytest.fixture
def env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[ManagerSettings, StateStore, MagicMock]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_NODE_IP_ADDRESS", "10.0.0.1")
    settings = ManagerSettings(
        cluster_id="cid",
        worker_image="img/w",
        probe_image="img/p",
        ray_version="2.56.1",
        scratch_dir=str(tmp_path),
        ray_head_port=6379,
        heartbeat_timeout_seconds=120,
        worker_launch_timeout_seconds=5,
        preflight_timeout_seconds=60,
    )
    store = StateStore(cluster_id="cid")
    store.ensure_dir()
    canfar = MagicMock()
    canfar.auth_status.return_value = AuthStatus(True)
    canfar.list_headless_sessions.return_value = []
    canfar.session_logs.return_value = ""
    canfar.destroy.return_value = True
    canfar.create_headless.side_effect = lambda **kw: [
        SessionLaunch(f"s{i}", f"{kw['name']}-{i}") for i in range(kw["replicas"])
    ]
    monkeypatch.setattr(cl.time, "sleep", lambda _s: None)
    monkeypatch.setattr(cl, "count_live_nodes", lambda nodes=None: 1)
    monkeypatch.setattr(cl, "wait_for_node_count", lambda **kw: 1)
    return settings, store, canfar


def _with_preflight(store: StateStore, **kwargs: Any) -> None:
    store.save(
        ClusterState(
            cluster_id="cid", manager_ip="10.0.0.1", ray_address="x", preflight=PASSED, **kwargs
        )
    )


def _reconciler(joined: int, phase: str, failed: int = 0):
    """Mark the first *joined* workers joined, *failed* next ones failed, set *phase*."""

    def reconcile(*, canfar: Any, store: StateStore, state: ClusterState, nodes: Any = None):
        for i, w in enumerate(state.workers):
            if i < joined:
                w.ray_joined, w.phase = True, "Ray Healthy"
            elif i < joined + failed:
                w.phase, w.canfar_status = "CANFAR Failed", "Failed"
        state.phase = phase
        store.save(state)
        return state

    return reconcile


def _create(settings, store, canfar, **req: Any) -> cl.ClusterCreateResult:
    return cl.create_cluster(
        settings=settings,
        canfar=canfar,
        store=store,
        heartbeat_path="/hb",
        req=cl.ClusterCreateRequest(name="c", **req),
    )


def test_create_runs_workers_with_the_requested_shape(env, monkeypatch) -> None:
    settings, store, canfar = env
    _with_preflight(store)
    monkeypatch.setattr(cl, "reconcile_cluster", _reconciler(joined=3, phase="Running"))
    result = _create(settings, store, canfar, worker_count=3, cores=2, ram_gb=8, gpus=1)
    assert result.success is True
    assert result.state.phase == "Running"
    kwargs = canfar.create_headless.call_args.kwargs
    assert (kwargs["replicas"], kwargs["cores"], kwargs["ram"], kwargs["gpu"]) == (3, 2, 8, 1)
    assert kwargs["env"]["RAY_WORKER_CPUS"] == "2"
    assert kwargs["env"]["RAY_WORKER_GPUS"] == "1"
    assert kwargs["name"].startswith("ray-w-cid-")
    saved = store.load()
    assert saved is not None and saved.preflight == PASSED  # kept across the recreate
    assert [w.session_id for w in saved.workers] == ["s0", "s1", "s2"]


def test_create_rejects_a_stale_preflight(env, monkeypatch) -> None:
    settings, store, canfar = env
    _with_preflight(store)
    monkeypatch.setenv("RAY_NODE_IP_ADDRESS", "10.0.0.99")  # manager pod moved
    with pytest.raises(RuntimeError, match="stale"):
        _create(settings, store, canfar)
    canfar.create_headless.assert_not_called()


def test_create_rejects_bad_policy_and_zero_workers(env) -> None:
    settings, store, canfar = env
    with pytest.raises(RuntimeError, match="partial_policy"):
        _create(settings, store, canfar, partial_policy="yolo", require_preflight=False)
    with pytest.raises(RuntimeError, match="min_joined"):
        _create(settings, store, canfar, worker_count=0, require_preflight=False)


def test_unexpected_error_marks_failed_and_destroys_workers(env, monkeypatch) -> None:
    """Never leave Creating with live workers behind."""
    settings, store, canfar = env
    _with_preflight(store)

    def explode(**_kw: Any) -> None:
        raise ValueError("reconcile blew up")

    monkeypatch.setattr(cl, "reconcile_cluster", explode)
    result = _create(settings, store, canfar, worker_count=2)
    assert result.success is False
    assert result.message == "reconcile blew up"
    assert result.state.phase == "Failed"
    destroyed = {c.args[0] for c in canfar.destroy.call_args_list}
    assert {"s0", "s1"} <= destroyed
    assert all(w.phase in {"Stopped", "Stopping"} for w in store.load().workers)  # type: ignore[union-attr]


def test_fail_and_cleanup_policy_cleans_up_on_a_failed_worker(env, monkeypatch) -> None:
    settings, store, canfar = env
    _with_preflight(store)
    monkeypatch.setattr(cl, "reconcile_cluster", _reconciler(1, "Creating", failed=1))
    result = _create(settings, store, canfar, worker_count=2, partial_policy="fail_and_cleanup")
    assert result.success is False
    assert "cleaned up" in (result.message or "")
    assert store.load().phase == "Failed"  # type: ignore[union-attr]


def test_accept_partial_succeeds_once_degraded(env, monkeypatch) -> None:
    settings, store, canfar = env
    _with_preflight(store)
    monkeypatch.setattr(cl, "reconcile_cluster", _reconciler(2, "Degraded", failed=1))
    result = _create(settings, store, canfar, worker_count=3, min_joined=2)
    assert result.success is True
    assert result.message == "Partial cluster: 2/3 workers joined"


def test_timeout_without_a_stable_phase_fails_and_cleans_up(env, monkeypatch) -> None:
    settings, store, canfar = env
    _with_preflight(store)
    settings = dataclasses.replace(settings, worker_launch_timeout_seconds=0)
    monkeypatch.setattr(cl, "reconcile_cluster", _reconciler(0, "Creating"))
    result = _create(settings, store, canfar, worker_count=2)
    assert result.success is False
    assert result.message.startswith("Startup timeout")  # type: ignore[union-attr]
    assert store.load().phase == "Failed"  # type: ignore[union-attr]


def test_create_refuses_an_active_cluster(env) -> None:
    settings, store, canfar = env
    _with_preflight(store, phase="Running")
    with pytest.raises(RuntimeError, match="already active"):
        _create(settings, store, canfar)


# ------------------------------------------------------------------ retry


def _worker_state(store: StateStore, phase: str) -> None:
    store.save(
        ClusterState(
            cluster_id="cid",
            manager_ip="10.0.0.1",
            ray_address="x",
            phase="Degraded",
            workers=[WorkerRecord("old", "ray-w-cid-old", phase=phase, cores=2, ram_gb=8)],
        )
    )


def test_retry_rejects_unknown_and_healthy_workers(env) -> None:
    settings, store, canfar = env
    with pytest.raises(RuntimeError, match="No cluster state"):
        cl.retry_worker(
            settings=settings, canfar=canfar, store=store, heartbeat_path="/hb", session_id="x"
        )
    _worker_state(store, "Ray Healthy")
    with pytest.raises(RuntimeError, match="Unknown worker"):
        cl.retry_worker(
            settings=settings, canfar=canfar, store=store, heartbeat_path="/hb", session_id="x"
        )
    with pytest.raises(RuntimeError, match="not in retriable state"):
        cl.retry_worker(
            settings=settings, canfar=canfar, store=store, heartbeat_path="/hb", session_id="old"
        )
    canfar.destroy.assert_not_called()


def test_retry_replaces_a_failed_worker_with_the_same_shape(env, monkeypatch) -> None:
    settings, store, canfar = env
    _worker_state(store, "CANFAR Failed")
    canfar.wait_for_status.return_value = "Running"
    monkeypatch.setattr(cl, "reconcile_cluster", _reconciler(0, "Degraded"))
    out = cl.retry_worker(
        settings=settings, canfar=canfar, store=store, heartbeat_path="/hb", session_id="old"
    )
    assert out.session_id == "s0"
    assert canfar.destroy.call_args.args[0] == "old"
    kwargs = canfar.create_headless.call_args.kwargs
    assert (kwargs["cores"], kwargs["ram"], kwargs["replicas"]) == (2, 8, 1)
    assert kwargs["name"].startswith("ray-retry-cid-")


def test_retry_that_never_runs_is_marked_failed(env) -> None:
    settings, store, canfar = env
    _worker_state(store, "Orphaned")
    canfar.wait_for_status.return_value = "Failed"
    out = cl.retry_worker(
        settings=settings, canfar=canfar, store=store, heartbeat_path="/hb", session_id="old"
    )
    assert out.phase == "CANFAR Failed"
    assert out.last_error == "retry status=Failed"


# --------------------------------------------------------------- startup GC


def test_startup_gc_destroys_workers_of_a_failed_cluster(env, monkeypatch) -> None:
    settings, store, canfar = env
    store.save(
        ClusterState(
            cluster_id="cid",
            manager_ip="10.0.0.1",
            ray_address="x",
            phase="Failed",
            workers=[WorkerRecord("ghost", "ray-w-cid-ghost", phase="Ray Healthy")],
        )
    )
    monkeypatch.setattr(cl, "reconcile_cluster", lambda **kw: kw["state"])
    out = cl.gc_terminal_cluster_workers(settings=settings, canfar=canfar, store=store)
    assert out is not None
    assert all(w.phase == "Stopped" for w in out.workers)
    assert "ghost" in {c.args[0] for c in canfar.destroy.call_args_list}


def test_startup_gc_leaves_an_active_cluster_alone(env, monkeypatch) -> None:
    settings, store, canfar = env
    store.save(
        ClusterState(
            cluster_id="cid",
            manager_ip="10.0.0.1",
            ray_address="x",
            phase="Running",
            workers=[WorkerRecord("live", "ray-w-cid-live", phase="Ray Healthy")],
        )
    )

    def offline(**_kw: Any) -> None:
        raise OSError("no CANFAR here")

    monkeypatch.setattr(cl, "reconcile_cluster", offline)
    out = cl.gc_terminal_cluster_workers(settings=settings, canfar=canfar, store=store)
    assert out is not None and out.phase == "Running"
    canfar.destroy.assert_not_called()


def test_orphan_sweep_spares_tracked_workers_and_autoscaler_sessions(env) -> None:
    settings, store, canfar = env
    store.save(
        ClusterState(
            cluster_id="cid",
            manager_ip="10.0.0.1",
            ray_address="x",
            phase="Running",
            workers=[WorkerRecord("tracked", "ray-w-cid-a")],
        )
    )

    def sessions(name_prefix: str) -> list[dict[str, str]]:
        if name_prefix == "ray-w-cid":
            return [
                {"id": "tracked", "name": "ray-w-cid-a"},
                {"id": "stray", "name": "ray-w-cid-b"},
                {"id": "auto", "name": "ray-as-cid-1"},
            ]
        if name_prefix == "ray-preflight-":
            return [{"id": "other", "name": "ray-preflight-othercluster-1"}]
        return []

    canfar.list_headless_sessions.side_effect = sessions
    destroyed = cl.clean_orphaned_workers(settings=settings, canfar=canfar, store=store)
    assert [d["session_id"] for d in destroyed] == ["stray"]


def test_orphan_sweep_without_auth_only_touches_tracked_state(env) -> None:
    settings, store, canfar = env
    canfar.auth_status.side_effect = RuntimeError("no certificate")
    assert cl.clean_orphaned_workers(settings=settings, canfar=canfar, store=store) == []
    canfar.list_headless_sessions.assert_not_called()

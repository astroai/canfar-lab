"""Unit tests for cluster lifecycle + state store + canfar ops (moved from ray/manager)."""

from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# Stub heavy/optional deps so tests run without a live canfar client or Ray.
_canfar = types.ModuleType("canfar")
_canfar_models = types.ModuleType("canfar.models")
_canfar_config = types.ModuleType("canfar.models.config")
_canfar_sessions = types.ModuleType("canfar.sessions")


class _Configuration:
    def __init__(self) -> None:
        self.active = MagicMock(authentication=None, server=None)
        self.registry = MagicMock(username=None, secret=None, url=None)

    def get_credential(self, _idp: str) -> None:
        raise KeyError(_idp)


class _Session:
    def __init__(self) -> None:
        self.config = MagicMock(registry=MagicMock(username=None, secret=None))

    def fetch(self, **_kwargs):
        return []

    def create(self, **_kwargs):
        return []

    def info(self, *_a, **_k):
        return []

    def logs(self, *_a, **_k):
        return {}

    def destroy(self, *_a, **_k):
        return {}


_canfar_config.Configuration = _Configuration
_canfar_sessions.Session = _Session
try:  # the real client is a hard dependency; stub only when it is missing
    import canfar.models.config  # noqa: F401
    import canfar.sessions  # noqa: F401
except ImportError:
    sys.modules.setdefault("canfar", _canfar)
    sys.modules.setdefault("canfar.models", _canfar_models)
    sys.modules.setdefault("canfar.models.config", _canfar_config)
    sys.modules.setdefault("canfar.sessions", _canfar_sessions)
try:  # stub Ray only when it is missing: a MagicMock "ray" would hide the real one
    import ray  # noqa: F401
except ImportError:
    sys.modules.setdefault("ray", MagicMock(__version__="2.56.1"))

from canfar_workload.canfar_ops import (  # noqa: E402
    CanfarOps,
    parse_probe_logs,
)
from canfar_workload.cluster import (  # noqa: E402
    ClusterCreateRequest,
    clean_orphaned_workers,
    gc_terminal_cluster_workers,
    stop_cluster,
    validate_cluster_create,
)
from canfar_workload.reconcile import (  # noqa: E402
    ORPHAN_MISS_THRESHOLD,
    _apply_canfar_phase,
    _refresh_cluster_phase,
    reconcile_cluster,
)
from canfar_workload.settings import ManagerSettings  # noqa: E402
from canfar_workload.state_store import (  # noqa: E402
    ClusterState,
    StateStore,
    WorkerRecord,
)
from canfar_workload.workers import (  # noqa: E402
    build_worker_env,
    destroy_all_workers,
    destroy_worker,
)


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StateStore:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("RAY_CLUSTER_ID", "testcid")
    s = StateStore(cluster_id="testcid")
    s.ensure_dir()
    return s


@pytest.fixture()
def settings() -> ManagerSettings:
    return ManagerSettings(
        cluster_id="testcid",
        worker_image="images.canfar.net/astroai/ray-worker:local",
        probe_image="images.canfar.net/astroai/ray-worker:local",
        ray_version="2.56.1",
        scratch_dir="/scratch",
        ray_head_port=6379,
        heartbeat_timeout_seconds=120,
        worker_launch_timeout_seconds=30,
        preflight_timeout_seconds=60,
    )


def _state(**kwargs) -> ClusterState:
    kwargs.setdefault("cluster_id", "testcid")
    kwargs.setdefault("manager_ip", "10.0.0.1")
    kwargs.setdefault("ray_address", "10.0.0.1:6379")
    return ClusterState(**kwargs)


def _auth_ok(canfar: MagicMock) -> None:
    status = MagicMock()
    status.authenticated = True
    status.message = None
    canfar.auth_status.return_value = status


# ===============================================================
# canfar_ops
# ===============================================================
class TestParseProbeLogs:
    def test_pass(self) -> None:
        logs = (
            "WORKER_IP=10.0.0.5\n"
            "PROBE worker->manager:6379 PASS\n"
            "PROBE worker->manager:6380 PASS\n"
            "PROBE_RESULT PASS\n"
        )
        result = parse_probe_logs(logs)
        assert result["worker_ip"] == "10.0.0.5"
        assert result["result"] == "PASS"
        assert len(result["checks"]) == 2

    def test_fail(self) -> None:
        result = parse_probe_logs("PROBE_RESULT FAIL\n")
        assert result["result"] == "FAIL"

    def test_empty(self) -> None:
        result = parse_probe_logs("")
        assert result["worker_ip"] is None
        assert result["result"] == "UNKNOWN"


class TestCanfarOpsCreateHeadless:
    def test_success_single_replica(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ops = CanfarOps()
        with (
            patch("canfar_workload.canfar_ops._registry_credential", return_value=MagicMock()),
            patch.object(ops, "_fresh_session") as mock_new,
        ):
            mock_sess = MagicMock()
            mock_sess.create.return_value = ["sid-1"]
            mock_new.return_value = mock_sess
            results = ops.create_headless(
                name="ray-w-test", image="img", cores=2, ram=8, gpu=1, replicas=1
            )
            assert len(results) == 1
            assert results[0].session_id == "sid-1"
            assert results[0].name == "ray-w-test"

    def test_multiple_replicas(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ops = CanfarOps()
        with (
            patch("canfar_workload.canfar_ops._registry_credential", return_value=MagicMock()),
            patch.object(ops, "_fresh_session") as mock_new,
        ):
            mock_sess = MagicMock()
            mock_sess.create.return_value = ["sid-1", "sid-2", "sid-3"]
            mock_new.return_value = mock_sess
            results = ops.create_headless(name="ray-w-test", image="img", replicas=3)
            assert len(results) == 3
            assert results[1].name == "ray-w-test-2"

    def test_no_registry_credentials_launches_public(self) -> None:
        ops = CanfarOps()
        with (
            patch("canfar_workload.canfar_ops._registry_credential", return_value=None),
            patch.object(ops, "_fresh_session") as mock_new,
        ):
            mock_new.return_value.create.return_value = ["sid-pub"]
            results = ops.create_headless(name="x", image="img")
            assert results[0].session_id == "sid-pub"
            assert mock_new.return_value.create.call_args.kwargs["private"] is False

    def test_private_without_credential_is_refused(self) -> None:
        ops = CanfarOps()
        with (
            patch("canfar_workload.canfar_ops._registry_credential", return_value=None),
            patch.object(ops, "_fresh_session"),
            pytest.raises(RuntimeError, match="needs a Harbor credential"),
        ):
            ops.create_headless(name="x", image="img", private=True)

    def test_create_empty_recovers_via_name_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        ops = CanfarOps()
        with (
            patch("canfar_workload.canfar_ops._registry_credential", return_value=MagicMock()),
            patch.object(ops, "_fresh_session") as mock_new,
            patch.object(
                ops, "_resolve_names", return_value={"ray-w-test": "recovered-sid"}
            ) as probe,
        ):
            mock_sess = MagicMock()
            mock_sess.create.return_value = []
            mock_new.return_value = mock_sess
            results = ops.create_headless(name="ray-w-test", image="img")
            assert results[0].session_id == "recovered-sid"
            probe.assert_called_once_with(["ray-w-test"], attempts=6)

    def test_create_contributed(self) -> None:
        ops = CanfarOps()
        with patch.object(ops, "_fresh_session") as mock_new:
            mock_sess = MagicMock()
            mock_sess.create.return_value = ["sid-m"]
            mock_new.return_value = mock_sess
            launch = ops.create_contributed(name="raymgr", image="img", cores=2, ram=8)
            assert launch.session_id == "sid-m"
            assert launch.name == "raymgr"
            kwargs = mock_sess.create.call_args.kwargs
            assert kwargs["kind"] == "contributed"
            assert kwargs["name"] == "raymgr"
            assert "env" not in kwargs

    def test_find_manager_matches_image_or_name(self) -> None:
        ops = CanfarOps()
        ops.list_sessions = MagicMock(
            return_value=[
                {
                    "name": "notebook",
                    "status": "Running",
                    "image": "images.canfar.net/astroai/jupyterlab:latest",
                },
                {
                    "name": "raymgr",
                    "status": "Pending",
                    "image": "images.canfar.net/astroai/ray-manager:latest",
                },
            ]
        )
        found = ops.find_manager()
        assert found is not None
        assert found["name"] == "raymgr"

    def test_find_manager_skips_stopped(self) -> None:
        ops = CanfarOps()
        ops.list_sessions = MagicMock(
            return_value=[
                {"name": "raymgr", "status": "Succeeded", "image": "astroai/ray-manager"},
            ]
        )
        assert ops.find_manager() is None


# ===============================================================
# state / workers
# ===============================================================
class TestBuildWorkerEnv:
    def test_basic_env(self, settings: ManagerSettings, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("canfar_workload.workers.manager_pod_ip", lambda: "10.0.0.1")
        env = build_worker_env(settings, "/arc/home/u/heartbeat")
        assert env["RAY_CLUSTER_ID"] == "testcid"
        assert env["RAY_HEAD_IP"] == "10.0.0.1"
        assert env["RAY_VERSION_EXPECTED"] == "2.56.1"
        assert env["RAY_SPILL_DIR"] == "/scratch/ray/testcid"
        assert env["RAY_MANAGER_HEARTBEAT_TIMEOUT_SECONDS"] == "120"


class TestDestroyWorker:
    def test_destroys_and_updates_phase(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        canfar = MagicMock()
        canfar.destroy.return_value = True
        store.save(
            _state(
                phase="Running",
                workers=[WorkerRecord(session_id="w1", name="ray-w-1", phase="Ray Healthy")],
            )
        )
        with patch("canfar_workload.workers.archive_session_logs"):
            result = destroy_worker(canfar=canfar, store=store, session_id="w1")
        assert result["destroyed"] is True
        state = store.load()
        assert state is not None
        assert state.workers[0].phase == "Stopping"


class TestDestroyAllWorkers:
    def test_skips_stopped_by_default(self, store: StateStore) -> None:
        canfar = MagicMock()
        canfar.destroy.return_value = True
        store.save(
            _state(
                phase="Running",
                workers=[
                    WorkerRecord(session_id="active", name="w-active", phase="Ray Healthy"),
                    WorkerRecord(session_id="done", name="w-done", phase="Stopped"),
                ],
            )
        )
        with (
            patch("canfar_workload.workers.archive_session_logs"),
            patch("canfar_workload.workers.destroy_worker", wraps=destroy_worker),
        ):
            results = destroy_all_workers(canfar=canfar, store=store)
        destroyed_ids = {r["session_id"] for r in results}
        assert "active" in destroyed_ids
        assert "done" not in destroyed_ids


# ===============================================================
# reconcile
# ===============================================================
class TestApplyCanfarPhase:
    def test_pending(self) -> None:
        w = WorkerRecord(session_id="w1", name="w", phase="Requested", canfar_status="Pending")
        _apply_canfar_phase(w)
        assert w.phase == "CANFAR Pending"

    def test_failed(self) -> None:
        w = WorkerRecord(session_id="w1", name="w", phase="Requested", canfar_status="Failed")
        _apply_canfar_phase(w)
        assert w.phase == "CANFAR Failed"


class TestRefreshClusterPhase:
    def test_all_joined_running(self) -> None:
        from datetime import UTC, datetime, timedelta

        since = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
        state = _state(
            phase="Creating",
            worker_count=2,
            min_joined=2,
            setup_ready=True,
            setup_ready_since=since,
            workers=[
                WorkerRecord(session_id="w1", name="w1", phase="Ray Healthy", ray_joined=True),
                WorkerRecord(session_id="w2", name="w2", phase="Ray Healthy", ray_joined=True),
            ],
        )
        _refresh_cluster_phase(state)
        assert state.phase == "Running"

    def test_partial_degraded(self) -> None:
        state = _state(
            phase="Creating",
            worker_count=3,
            min_joined=1,
            workers=[
                WorkerRecord(session_id="w1", name="w1", phase="Ray Healthy", ray_joined=True),
                WorkerRecord(session_id="w2", name="w2", phase="Ray Joining"),
                WorkerRecord(session_id="w3", name="w3", phase="CANFAR Failed"),
            ],
        )
        _refresh_cluster_phase(state)
        assert state.phase == "Degraded"

    def test_stopping_all_terminal_becomes_stopped(self) -> None:
        state = _state(
            phase="Stopping",
            worker_count=2,
            workers=[
                WorkerRecord(session_id="w1", name="w1", phase="Stopped"),
                WorkerRecord(session_id="w2", name="w2", phase="Orphaned"),
            ],
        )
        _refresh_cluster_phase(state)
        assert state.phase == "Stopped"


class TestReconcileCluster:
    def test_marks_workers_joined(self, store: StateStore, monkeypatch: pytest.MonkeyPatch) -> None:
        canfar = MagicMock()
        _auth_ok(canfar)
        canfar.session_info.return_value = {"status": "Running"}
        store.save(
            _state(
                phase="Creating",
                workers=[
                    WorkerRecord(
                        session_id="w1", name="w1", phase="CANFAR Pending", worker_ip="10.0.0.5"
                    ),
                ],
            )
        )
        monkeypatch.setattr("canfar_workload.reconcile.manager_pod_ip", lambda: "10.0.0.1")
        monkeypatch.setattr("canfar_workload.reconcile.ray_address", lambda: "10.0.0.1:6379")
        monkeypatch.setattr("canfar_workload.reconcile.list_ray_nodes", lambda *a, **k: [])
        monkeypatch.setattr(
            "canfar_workload.reconcile.live_worker_node_ips", lambda *a, **k: {"10.0.0.5"}
        )
        monkeypatch.setattr(
            "canfar_workload.reconcile.node_ip_to_id", lambda *a, **k: {"10.0.0.5": "node-1"}
        )
        with patch("canfar_workload.reconcile.archive_session_logs"):
            result = reconcile_cluster(canfar=canfar, store=store)
        assert result is not None
        w = result.workers[0]
        assert w.ray_joined is True
        assert w.ray_node_id == "node-1"
        assert w.phase == "Ray Healthy"

    def test_single_session_info_miss_does_not_orphan_live_worker(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # CANFAR session listings are eventually consistent — a single miss on
        # a worker Ray still sees must NOT orphan it (Milestone B remote run:
        # canfar_status=Running + ray_joined=true but phase=Orphaned).
        canfar = MagicMock()
        _auth_ok(canfar)
        canfar.session_info.return_value = {}
        store.save(
            _state(
                phase="Creating",
                workers=[
                    WorkerRecord(
                        session_id="w1",
                        name="w1",
                        phase="Ray Healthy",
                        canfar_status="Running",
                        ray_joined=True,
                        worker_ip="10.0.0.5",
                    ),
                ],
            )
        )
        monkeypatch.setattr("canfar_workload.reconcile.manager_pod_ip", lambda: "10.0.0.1")
        monkeypatch.setattr("canfar_workload.reconcile.ray_address", lambda: "10.0.0.1:6379")
        monkeypatch.setattr("canfar_workload.reconcile.list_ray_nodes", lambda *a, **k: [])
        monkeypatch.setattr(
            "canfar_workload.reconcile.live_worker_node_ips", lambda *a, **k: {"10.0.0.5"}
        )
        monkeypatch.setattr(
            "canfar_workload.reconcile.node_ip_to_id", lambda *a, **k: {"10.0.0.5": "node-1"}
        )
        with patch("canfar_workload.reconcile.archive_session_logs"):
            result = reconcile_cluster(canfar=canfar, store=store)
        assert result is not None
        w = result.workers[0]
        assert w.phase == "Ray Healthy"
        assert w.last_error is None
        assert w.orphan_misses == 0

    def test_orphan_only_after_consecutive_misses(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        canfar = MagicMock()
        _auth_ok(canfar)
        canfar.session_info.return_value = {}
        store.save(
            _state(
                phase="Creating",
                workers=[
                    WorkerRecord(
                        session_id="w1",
                        name="w1",
                        phase="CANFAR Pending",
                        canfar_status="Running",
                        worker_ip="10.0.0.5",
                    ),
                ],
            )
        )
        monkeypatch.setattr("canfar_workload.reconcile.manager_pod_ip", lambda: "10.0.0.1")
        monkeypatch.setattr("canfar_workload.reconcile.ray_address", lambda: "10.0.0.1:6379")
        monkeypatch.setattr("canfar_workload.reconcile.list_ray_nodes", lambda *a, **k: [])
        monkeypatch.setattr("canfar_workload.reconcile.live_worker_node_ips", lambda *a, **k: set())
        monkeypatch.setattr("canfar_workload.reconcile.node_ip_to_id", lambda *a, **k: {})
        # Below the threshold: worker survives, miss counter accumulates.
        with patch("canfar_workload.reconcile.archive_session_logs"):
            result = reconcile_cluster(canfar=canfar, store=store)
        assert result is not None
        assert result.workers[0].phase != "Orphaned"
        assert result.workers[0].orphan_misses == 1
        # Reach the threshold across more reconciles.
        for _ in range(ORPHAN_MISS_THRESHOLD - 1):
            with patch("canfar_workload.reconcile.archive_session_logs"):
                result = reconcile_cluster(canfar=canfar, store=store)
        assert result is not None
        w = result.workers[0]
        assert w.phase == "Orphaned"
        assert w.last_error == "session not found in CANFAR"

    def test_miss_counter_resets_on_success(
        self, store: StateStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        canfar = MagicMock()
        _auth_ok(canfar)
        store.save(
            _state(
                phase="Creating",
                workers=[
                    WorkerRecord(
                        session_id="w1",
                        name="w1",
                        phase="CANFAR Pending",
                        canfar_status="Running",
                        worker_ip="10.0.0.5",
                        orphan_misses=2,
                    ),
                ],
            )
        )
        monkeypatch.setattr("canfar_workload.reconcile.manager_pod_ip", lambda: "10.0.0.1")
        monkeypatch.setattr("canfar_workload.reconcile.ray_address", lambda: "10.0.0.1:6379")
        monkeypatch.setattr("canfar_workload.reconcile.list_ray_nodes", lambda *a, **k: [])
        monkeypatch.setattr("canfar_workload.reconcile.live_worker_node_ips", lambda *a, **k: set())
        monkeypatch.setattr("canfar_workload.reconcile.node_ip_to_id", lambda *a, **k: {})
        canfar.session_info.return_value = {"status": "Running"}
        with patch("canfar_workload.reconcile.archive_session_logs"):
            result = reconcile_cluster(canfar=canfar, store=store)
        assert result is not None
        w = result.workers[0]
        assert w.orphan_misses == 0
        assert w.phase != "Orphaned"


# ===============================================================
# cluster lifecycle
# ===============================================================
class TestValidateClusterCreate:
    def test_rejects_no_auth(self, store: StateStore) -> None:
        canfar = MagicMock()
        status = MagicMock()
        status.authenticated = False
        status.message = "not authed"
        canfar.auth_status.return_value = status
        req = ClusterCreateRequest(name="x")
        with pytest.raises(RuntimeError, match="not authed"):
            validate_cluster_create(canfar=canfar, store=store, req=req)

    def test_rejects_active_cluster(self, store: StateStore) -> None:
        canfar = MagicMock()
        _auth_ok(canfar)
        store.save(_state(phase="Running"))
        req = ClusterCreateRequest(name="x", require_preflight=False)
        with pytest.raises(RuntimeError, match="already active"):
            validate_cluster_create(canfar=canfar, store=store, req=req)

    def test_rejects_no_preflight(self, store: StateStore) -> None:
        canfar = MagicMock()
        _auth_ok(canfar)
        req = ClusterCreateRequest(name="x", require_preflight=True)
        with pytest.raises(RuntimeError, match="preflight"):
            validate_cluster_create(canfar=canfar, store=store, req=req)

    def test_accepts_idle_without_preflight_when_optional(self, store: StateStore) -> None:
        canfar = MagicMock()
        _auth_ok(canfar)
        req = ClusterCreateRequest(name="x", require_preflight=False)
        validate_cluster_create(canfar=canfar, store=store, req=req)


class TestStopCluster:
    def test_full_stop_flow(
        self, store: StateStore, settings: ManagerSettings, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        canfar = MagicMock()
        canfar.destroy.return_value = True
        canfar.session_info.return_value = {}
        canfar.session_logs.return_value = ""
        store.save(
            _state(
                phase="Running",
                worker_count=2,
                workers=[
                    WorkerRecord(
                        session_id="w1", name="w1", phase="Ray Healthy", canfar_status="Running"
                    ),
                    WorkerRecord(
                        session_id="w2", name="w2", phase="Ray Healthy", canfar_status="Running"
                    ),
                ],
            )
        )
        with (
            patch("canfar_workload.cluster.archive_session_logs"),
            patch("canfar_workload.cluster.reconcile_cluster") as mock_reconcile,
        ):

            def reconcile_side(canfar=None, store=None, state=None, nodes=None):
                s = store.load() if store else state
                if s:
                    for w in s.workers:
                        w.phase = "Stopped"
                    s.phase = "Stopping"
                    store.save(s)
                return s

            mock_reconcile.side_effect = reconcile_side
            result = stop_cluster(canfar=canfar, store=store)

        assert result is not None
        assert result.phase == "Stopped"
        assert all(w.phase == "Stopped" for w in result.workers)

    def test_stop_empty_state(self, store: StateStore) -> None:
        canfar = MagicMock()
        assert stop_cluster(canfar=canfar, store=store) is None


class TestCleanOrphans:
    def test_destroys_preflight_when_idle(
        self, store: StateStore, settings: ManagerSettings
    ) -> None:
        canfar = MagicMock()
        store.save(_state(phase="Failed", workers=[]))

        def list_sessions(name_prefix: str):
            if name_prefix.startswith("ray-preflight"):
                return [{"id": "pf1", "name": f"ray-preflight-{settings.cluster_id}-x"}]
            return []

        canfar.list_headless_sessions.side_effect = list_sessions
        canfar.destroy.return_value = True
        destroyed = clean_orphaned_workers(settings=settings, canfar=canfar, store=store)
        assert any(d["session_id"] == "pf1" for d in destroyed)

    def test_destroys_tracked_when_terminal(
        self, store: StateStore, settings: ManagerSettings
    ) -> None:
        canfar = MagicMock()
        canfar.list_headless_sessions.return_value = []
        canfar.destroy.return_value = True
        store.save(
            _state(
                phase="Stopped",
                workers=[
                    WorkerRecord(
                        session_id="ghost",
                        name="ray-w-testcid-ghost",
                        phase="Stopped",
                        canfar_status="Running",
                    )
                ],
            )
        )
        destroyed = clean_orphaned_workers(settings=settings, canfar=canfar, store=store)
        assert any(d.get("session_id") == "ghost" for d in destroyed)


class TestGcTerminalClusterWorkers:
    def test_handles_no_saved_state(self, store: StateStore, settings: ManagerSettings) -> None:
        canfar = MagicMock()
        canfar.list_headless_sessions.return_value = []
        canfar.destroy.return_value = True
        with patch("canfar_workload.cluster.reconcile_cluster", return_value=None):
            result = gc_terminal_cluster_workers(settings=settings, canfar=canfar, store=store)
        assert result is None


class _FakeManagerClient:
    def __init__(self) -> None:
        self.stop_calls = 0

    def wait_ready(self, timeout_seconds: int = 0) -> bool:
        return True

    def status(self) -> dict:
        return {"cluster": {"phase": "Running", "worker_count": 0}, "joined_workers": 0}

    def stop_cluster(self) -> dict:
        self.stop_calls += 1
        return {"cluster": {"phase": "Idle"}}


class _StartOps:
    """Fake CanfarOps for cluster start."""

    manager: dict | None = None

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.headless: list[dict] = []
        self.destroyed: list[str] = []

    def find_manager(self):
        return type(self).manager

    def create_contributed(self, **kwargs):
        self.created.append(kwargs)

    def create_headless(self, **kwargs):
        self.headless.append(kwargs)
        return []

    def list_headless_sessions(self, **kwargs):
        return [{"id": "as-1", "status": "Running", "name": "ray-as-default-cpu-s0-1764710000000"}]

    def destroy(self, session_id: str) -> bool:
        self.destroyed.append(session_id)
        return True


class TestClusterStart:
    @pytest.fixture()
    def env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        ops = _StartOps()
        _StartOps.manager = None
        monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
        monkeypatch.setattr(
            "canfar_workload.dashboard.resolve_dashboard_url", lambda: "https://mgr/dashboard"
        )
        monkeypatch.setattr("canfar_workload.dashboard.persist_connect_url", lambda *a, **k: None)
        monkeypatch.setattr("canfar_workload.dashboard.clear_persisted_connect_urls", lambda: 0)
        monkeypatch.setattr(
            "canfar_workload.cli._manager_client", lambda base: _FakeManagerClient()
        )
        jobs: list[str] = []
        monkeypatch.setattr("canfar_workload.cli._running_jobs", lambda address: list(jobs))
        return tmp_path, ops, jobs

    def test_writes_cluster_config_and_creates_manager(self, env) -> None:
        from canfar_workload.cli import cluster_start_payload
        from canfar_workload.cluster_config import load_cluster_config

        home, ops, _ = env
        result = cluster_start_payload(pools=["cpu-io:max=6", "mem-xl"])
        assert result["created_manager"] is True
        # Flexible headless manager by default: a fixed request can Pend for hours.
        assert ops.headless[0]["name"] == "raymgr" and ops.headless[0]["cores"] is None
        config = load_cluster_config()
        assert config is not None and set(config.pools) == {"cpu-io", "mem-xl"}
        assert config.pools["cpu-io"].max_workers == 6
        assert (home / ".canfar/lab/ray/clusters/default/autoscaling.yaml").is_file()
        assert not (home / ".config/canfar/lab/ray-manager.env").exists()
        assert set(result["pools"]) == {"cpu-io", "mem-xl"}

    def test_legacy_flags_shape_the_cpu_pool(self, env) -> None:
        from canfar_workload.cli import cluster_start_payload
        from canfar_workload.cluster_config import load_cluster_config

        cluster_start_payload(max_workers=3, cores=4, ram=16)
        pool = load_cluster_config().pools["cpu"]
        assert (pool.max_workers, pool.cores, pool.ram_gb) == (3, 4, 16)

    def test_pool_change_on_live_manager_applies_without_recycle(self, env) -> None:
        from canfar_workload.cli import cluster_start_payload
        from canfar_workload.cluster_config import load_cluster_config

        _home, ops, jobs = env
        cluster_start_payload(pools=["cpu"])
        _StartOps.manager = {"id": "mgr-1", "name": "raymgr", "status": "Running"}
        jobs.append("run-1")  # jobs running: a pool change must not touch them
        result = cluster_start_payload(pools=["cpu", "mem-xl"])
        assert result["reused_manager"] is True and result["pools_updated_live"] is True
        assert ops.destroyed == []
        assert set(load_cluster_config().pools) == {"cpu", "mem-xl"}

    def test_refuses_to_replace_manager_with_running_jobs(self, env) -> None:
        """F9: no destructive recycle while jobs run."""
        from canfar_workload.cli import cluster_start_payload

        _home, ops, jobs = env
        cluster_start_payload()
        _StartOps.manager = {"id": "mgr-1", "name": "raymgr", "status": "Running"}
        jobs.append("run-1")
        with pytest.raises(RuntimeError, match="1 active job"):
            cluster_start_payload(mode="contributed")
        assert ops.destroyed == []
        result = cluster_start_payload(mode="contributed", force=True)
        assert result["replaced_manager"] is True
        assert "mgr-1" in ops.destroyed and "as-1" in ops.destroyed
        assert ops.created[-1]["name"] == "raymgr"

    def test_unknown_manager_is_replaced_only_when_idle(self, env) -> None:
        from canfar_workload.cli import cluster_start_payload

        _home, ops, jobs = env
        _StartOps.manager = {"id": "old", "name": "raymgr", "status": "Running"}
        result = cluster_start_payload()
        assert result["replaced_manager"] is True and "old" in ops.destroyed

    def test_jobs_unknown_means_refuse(self, env, monkeypatch: pytest.MonkeyPatch) -> None:
        from canfar_workload.cli import cluster_start_payload

        _StartOps.manager = {"id": "old", "name": "raymgr", "status": "Running"}

        def boom(address):  # noqa: ANN001
            raise ConnectionError("401")

        monkeypatch.setattr("canfar_workload.cli._running_jobs", boom)
        with pytest.raises(RuntimeError, match="cannot be listed"):
            cluster_start_payload()


class TestClusterStopTeardown:
    def _write_connect_url(self, home: Path) -> Path:
        path = home / ".canfar" / "lab" / "ray" / "clusters" / "default" / "connect-url"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("https://mgr/", encoding="utf-8")
        return path

    def test_destroys_workers_manager_and_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from canfar_workload.cli import cluster_stop_payload

        monkeypatch.setenv("HOME", str(tmp_path))
        url_file = self._write_connect_url(tmp_path)
        destroyed: list[str] = []

        class _Ops:
            def find_manager(self):
                if "sess-1" in destroyed:
                    return None
                return {"id": "sess-1", "name": "raymgr", "status": "Running"}

            def destroy(self, session_id: str) -> bool:
                destroyed.append(session_id)
                return True

            def list_headless_sessions(self, **kwargs):
                status = "Terminating" if "as-9" in destroyed else "Running"
                return [{"id": "as-9", "status": status, "name": "ray-as-x-cpu-s0-1764710000000"}]

            def session_failure_detail(self, session_id: str):
                return None

        client = _FakeManagerClient()
        monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", _Ops)
        monkeypatch.setattr("canfar_workload.cli._manager_client", lambda addr=None: client)

        result = cluster_stop_payload()
        assert result["stopped_cluster"] is True
        assert result["destroyed_manager"] is True
        assert result["destroyed_autoscaler_workers"] == ["as-9"]
        assert result["cleared_state"] == 1
        assert destroyed == ["sess-1", "as-9"]  # manager first
        assert client.stop_calls == 0  # never the manager's API while it scales
        assert not url_file.exists()

    def test_reports_already_down_when_no_manager(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from canfar_workload.cli import cluster_stop_payload

        monkeypatch.setenv("HOME", str(tmp_path))

        class _Ops:
            def find_manager(self):
                return None

        def _no_manager(addr=None):
            raise RuntimeError("No ray-manager found")

        monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", _Ops)
        monkeypatch.setattr("canfar_workload.cli._manager_client", _no_manager)

        result = cluster_stop_payload()
        assert result["manager_found"] is False
        assert result["destroyed_manager"] is False


def test_ray_image_tag_falls_back_to_latest_for_local(monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_workload.settings import ray_image

    monkeypatch.delenv("BUILD_TAG", raising=False)
    monkeypatch.delenv("REGISTRY", raising=False)
    monkeypatch.delenv("OWNER", raising=False)
    monkeypatch.setenv("RAY_IMAGE_TAG", "26.12")
    assert ray_image("ray-worker") == "images.canfar.net/astroai/ray-worker:26.12"
    monkeypatch.setenv("RAY_IMAGE_TAG", "local")
    assert ray_image("ray-manager") == "images.canfar.net/astroai/ray-manager:latest"
    monkeypatch.delenv("RAY_IMAGE_TAG")
    assert ray_image("ray-worker").endswith(":latest")


class _LiveAutoscalerOps:
    """Skaha where the manager's autoscaler replaces deleted workers while it lives."""

    def __init__(self) -> None:
        self.manager_alive = True
        self.workers = {"as-1": "ray-as-default-cpu-s0-1764710000000"}
        self.destroyed: list[str] = []
        self._n = 1

    def find_manager(self):
        if not self.manager_alive:
            return None
        return {"id": "mgr-1", "name": "raymgr", "status": "Running"}

    def list_headless_sessions(self, **kwargs):
        return [{"id": k, "name": v, "status": "Pending"} for k, v in self.workers.items()]

    def destroy(self, session_id: str) -> bool:
        self.destroyed.append(session_id)
        if session_id == "mgr-1":
            self.manager_alive = False
            return True
        self.workers.pop(session_id, None)
        if self.manager_alive:  # min_workers / queued tasks: Ray relaunches
            self._n += 1
            self.workers[f"as-{self._n}"] = "ray-as-default-cpu-s0-1764710000001"
        return True

    def session_failure_detail(self, session_id: str):
        return None

    def create_contributed(self, **kwargs):
        return None

    def create_headless(self, **kwargs):
        return []


def test_cluster_stop_leaves_no_worker_the_autoscaler_relaunched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_workload.cli import cluster_stop_payload

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _LiveAutoscalerOps()
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr(
        "canfar_workload.cli._manager_client", lambda addr=None: _FakeManagerClient()
    )
    result = cluster_stop_payload()
    assert result["destroyed_manager"] is True
    assert ops.workers == {}, ops.workers


def test_cluster_start_replacing_a_manager_leaves_no_old_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_workload.cli import cluster_start_payload

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _LiveAutoscalerOps()
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr(
        "canfar_workload.dashboard.resolve_dashboard_url", lambda: "https://mgr/dashboard"
    )
    monkeypatch.setattr("canfar_workload.dashboard.persist_connect_url", lambda *a, **k: None)
    monkeypatch.setattr("canfar_workload.dashboard.clear_persisted_connect_urls", lambda: 0)
    monkeypatch.setattr("canfar_workload.cli._manager_client", lambda base: _FakeManagerClient())
    monkeypatch.setattr("canfar_workload.cli._running_jobs", lambda address: [])
    result = cluster_start_payload()  # no cluster.json: an older manager is replaced
    assert result["replaced_manager"] is True
    assert ops.workers == {}, ops.workers


def test_cluster_start_waits_for_the_manager_outside_the_control_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Pending manager can take longer than the lock's stale age (600 s)."""
    from canfar_workload.cli import cluster_start_payload

    monkeypatch.setenv("HOME", str(tmp_path))
    lock = tmp_path / ".canfar/lab/ray/control.lock"
    ops = _StartOps()
    _StartOps.manager = None
    seen: list[bool] = []

    class Client(_FakeManagerClient):
        def wait_ready(self, timeout_seconds: int = 0) -> bool:
            seen.append(lock.exists())
            return True

    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr(
        "canfar_workload.dashboard.resolve_dashboard_url", lambda: "https://mgr/dashboard"
    )
    monkeypatch.setattr("canfar_workload.dashboard.persist_connect_url", lambda *a, **k: None)
    monkeypatch.setattr("canfar_workload.cli._manager_client", lambda base: Client())
    result = cluster_start_payload()
    assert result["created_manager"] is True
    assert seen == [False]


class TestHeadlessManager:
    """A headless manager is the default; clients reach it on the head pod IP."""

    @pytest.fixture()
    def env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        for var in ("CANFAR_RAY_JOBS_ADDRESS", "ASTROAI_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL"):
            monkeypatch.delenv(var, raising=False)
        ops = _StartOps()
        _StartOps.manager = None
        monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
        monkeypatch.setattr(
            "canfar_workload.dashboard.resolve_dashboard_url", lambda: "http://10.0.0.5:8265"
        )
        persisted: list[str] = []
        monkeypatch.setattr(
            "canfar_workload.dashboard.persist_connect_url",
            lambda _name, url: persisted.append(url),
        )
        monkeypatch.setattr("canfar_workload.dashboard.clear_persisted_connect_urls", lambda: 0)
        bases: list[str] = []

        def client(base: str) -> _FakeManagerClient:
            bases.append(base)
            return _FakeManagerClient()

        monkeypatch.setattr("canfar_workload.cli._manager_client", client)
        monkeypatch.setattr("canfar_workload.cli._running_jobs", lambda address: [])
        return tmp_path, ops, bases, persisted

    def test_start_launches_a_headless_manager_by_default(self, env) -> None:
        from canfar_workload.cli import cluster_start_payload
        from canfar_workload.cluster_config import load_cluster_config

        _home, ops, _bases, _ = env
        result = cluster_start_payload()
        assert ops.created == []  # no contributed (interactive) session
        (launch,) = ops.headless
        assert launch["name"] == "raymgr" and launch["cmd"] == "/skaha/startup.sh"
        assert launch["env"]["RAY_MANAGER_MODE"] == "headless"
        assert launch["cores"] is None and launch["ram"] is None  # flexible
        assert load_cluster_config().mode == "headless"
        assert result["mode"] == "headless"

    def test_contributed_stays_opt_in(self, env) -> None:
        from canfar_workload.cli import cluster_start_payload

        _home, ops, _bases, _ = env
        cluster_start_payload(mode="contributed")
        assert ops.headless == [] and ops.created[0]["name"] == "raymgr"

    def test_headless_endpoints_are_the_pod_ip_ports(self, env) -> None:
        from canfar_workload.cli import cluster_start_payload

        _home, _ops, bases, persisted = env
        result = cluster_start_payload()
        assert result["jobs_address"] == "http://10.0.0.5:8265"
        assert result["dashboard_url"] == "http://10.0.0.5:8265"
        assert result["manager_url"] == "http://10.0.0.5:5000"
        assert set(bases) == {"http://10.0.0.5:5000"}
        assert persisted == []  # pod IPs are not connect URLs
        assert "CANFAR session" in result["dashboard_hint"]

    def test_a_new_manager_never_uses_the_last_ones_head_record(self, env) -> None:
        """head.json of a stopped manager must not point the new one at a dead IP."""
        from canfar_workload.cli import cluster_start_payload
        from canfar_workload.cluster_config import cluster_dir

        home, _ops, _bases, _ = env
        head = cluster_dir("default") / "head.json"
        head.parent.mkdir(parents=True)
        head.write_text('{"ip": "10.9.9.9", "mode": "headless", "session_id": ""}')
        cluster_start_payload()
        assert not head.exists()

    def test_stop_forgets_the_head_record(self, env, monkeypatch: pytest.MonkeyPatch) -> None:
        from canfar_workload.cli import cluster_stop_payload
        from canfar_workload.cluster_config import cluster_dir

        _home, ops, _bases, _ = env
        ops.session_failure_detail = lambda sid: None
        _StartOps.manager = {"id": "mgr-1", "name": "raymgr", "status": "Running"}
        head = cluster_dir("default") / "head.json"
        head.parent.mkdir(parents=True)
        head.write_text('{"ip": "10.0.0.5", "mode": "headless", "session_id": "mgr-1"}')
        result = cluster_stop_payload()
        assert result["destroyed_manager"] is True
        assert not head.exists()


def test_head_record_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fields the manager writes and Studio's dashboard route reads."""
    from canfar_workload.cluster_config import cluster_dir
    from canfar_workload.dashboard import headless_jobs_url, read_head_record

    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".canfar/lab/ray").mkdir(parents=True)
    (tmp_path / ".canfar/lab/ray/active").write_text("default\n")
    head = cluster_dir("default") / "head.json"
    head.parent.mkdir(parents=True)
    record = {
        "session_id": "abc123",
        "ip": "10.0.0.5",
        "port": 6379,
        "dashboard_port": 8265,
        "manager_port": 5000,
        "mode": "headless",
        "started": 1764710000,
    }
    head.write_text(json.dumps(record))
    assert read_head_record() == record
    assert headless_jobs_url("abc123") == "http://10.0.0.5:8265"
    assert headless_jobs_url("other") is None  # a stale record of another manager


class TestLegacyShapeFlags:
    """--max-workers/--cores/... apply whenever given, even at their old defaults."""

    @pytest.fixture()
    def start(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        ops = _StartOps()
        _StartOps.manager = None
        monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
        monkeypatch.setattr(
            "canfar_workload.dashboard.resolve_dashboard_url", lambda: "https://mgr/dashboard"
        )
        monkeypatch.setattr("canfar_workload.dashboard.persist_connect_url", lambda *a, **k: None)
        monkeypatch.setattr("canfar_workload.cli._manager_client", lambda b: _FakeManagerClient())
        monkeypatch.setattr("canfar_workload.cli._running_jobs", lambda address: [])
        from canfar_workload.cli import cluster_start_payload
        from canfar_workload.cluster_config import load_cluster_config

        def run(**kw):
            cluster_start_payload(**kw)
            return load_cluster_config().pools["cpu"]

        return run

    def test_max_workers_can_go_back_to_8(self, start) -> None:
        assert start(max_workers=4).max_workers == 4
        assert start(max_workers=8).max_workers == 8

    def test_values_equal_to_the_old_defaults_apply(self, start) -> None:
        pool = start(cores=1, ram=4, min_workers=0, gpus=0)
        assert (pool.cores, pool.ram_gb) == (1, 4)  # the built-in cpu pool is 2c/8G
        pool = start(min_workers=2, max_workers=3)
        assert (pool.min_workers, pool.max_workers) == (2, 3)
        assert start(min_workers=0).min_workers == 0

    def test_no_flags_keep_the_pools(self, start) -> None:
        start(max_workers=3, cores=4)
        pool = start()
        assert (pool.max_workers, pool.cores) == (3, 4)


def test_cli_passes_no_legacy_shape_unless_given(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from canfar_workload.cli import app

    seen: list[dict] = []

    def fake(**kw):
        seen.append(kw)
        return {"autoscaling": True}

    monkeypatch.setattr("canfar_workload.cli.cluster_start_payload", fake)
    runner = CliRunner()
    assert runner.invoke(app, ["cluster", "start", "--json"]).exit_code == 0
    assert runner.invoke(app, ["cluster", "start", "--json", "--max-workers", "8"]).exit_code == 0
    keys = ("min_workers", "max_workers", "cores", "ram", "gpus")
    assert all(seen[0][k] is None for k in keys)
    assert seen[1]["max_workers"] == 8


def test_config_changes_say_what_applies_live_and_what_replaces_the_manager() -> None:
    from canfar_workload.cli import config_changes
    from canfar_workload.cluster_config import ClusterConfig
    from canfar_workload.pools import NodePool

    old = ClusterConfig(pools={"cpu": NodePool("cpu", max_workers=4), "mem-xl": NodePool("mem-xl")})
    new = ClusterConfig.from_dict(old.to_dict())
    new.pools = {"cpu": NodePool("cpu", max_workers=1), "big": NodePool("big")}
    new.idle_timeout_minutes = 10
    live, restart = config_changes(old, new)
    assert live == [
        "pool big added",
        "pool cpu: max_workers 4 -> 1",
        "pool mem-xl removed (its workers are deleted)",
        "idle_timeout_minutes 5 -> 10",
    ]
    assert restart == []
    new.mode = "contributed"
    new.autoscaler_version = 2
    _live, restart = config_changes(old, new)
    assert restart == ["mode headless -> contributed", "autoscaler_version 1 -> 2"]
    assert config_changes(old, ClusterConfig.from_dict(old.to_dict())) == ([], [])


def test_start_on_a_running_manager_reports_live_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from canfar_workload.cli import app

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _StartOps()
    _StartOps.manager = None
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr(
        "canfar_workload.dashboard.resolve_dashboard_url", lambda: "http://10.0.0.5:8265"
    )
    monkeypatch.setattr("canfar_workload.cli._manager_client", lambda b: _FakeManagerClient())
    monkeypatch.setattr("canfar_workload.cli._running_jobs", lambda address: ["run-1"])
    runner = CliRunner()
    assert runner.invoke(app, ["cluster", "start", "--pool", "cpu"]).exit_code == 0
    _StartOps.manager = {"id": "mgr-1", "name": "raymgr", "status": "Running"}
    out = runner.invoke(app, ["cluster", "start", "--pool", "cpu:max=2", "--pool", "mem-xl"])
    assert out.exit_code == 0, out.output
    assert "applied to the running cluster" in out.output
    assert "pool mem-xl added" in out.output and "pool cpu: max_workers auto -> 2" in out.output
    assert ops.destroyed == []
    out = runner.invoke(app, ["cluster", "start", "--pool", "cpu:max=2", "--pool", "mem-xl"])
    assert "no changes" in out.output
    # A manager setting needs a new manager: refused while jobs run, and says why.
    out = runner.invoke(app, ["cluster", "start", "--autoscaler-version", "2"])
    assert out.exit_code == 1
    assert "autoscaler_version 1 -> 2" in out.output


def test_start_and_stop_say_what_they_did(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from canfar_workload.cli import app

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _StartOps()
    _StartOps.manager = None
    ops.session_failure_detail = lambda sid: None
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr(
        "canfar_workload.dashboard.resolve_dashboard_url", lambda: "http://10.0.0.5:8265"
    )
    monkeypatch.setattr("canfar_workload.cli._manager_client", lambda b=None: _FakeManagerClient())
    runner = CliRunner()
    out = runner.invoke(app, ["cluster", "start"])
    assert out.exit_code == 0, out.output
    assert "started a headless ray-manager session (raymgr)" in out.stderr
    assert "waiting for Ray to start" in out.stderr
    assert "jobs:        http://10.0.0.5:8265" in out.stdout
    assert "export CANFAR_RAY_JOBS_ADDRESS=http://10.0.0.5:8265" in out.stdout
    # Stop: no manager, but a worker left behind by a dead one is still deleted.
    out = runner.invoke(app, ["cluster", "stop", "-y"])
    assert out.exit_code == 0, out.output
    assert "no ray-manager was running" in out.stdout
    assert "deleted 1 leftover worker session(s)" in out.stdout
    _StartOps.manager = {"id": "mgr-1", "name": "raymgr", "status": "Running"}
    out = runner.invoke(app, ["cluster", "stop", "-y"])
    assert "deleted the ray-manager session" in out.stdout
    assert "deleted 1 worker session(s)" in out.stdout


def test_start_stops_waiting_when_the_manager_session_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A manager that fails to start must not leave `cluster start` polling for 30 min."""
    from canfar_workload.cli import cluster_start_payload

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _StartOps()
    _StartOps.manager = None
    ops.list_sessions = lambda: [
        {"id": "m1", "name": "raymgr", "status": "Failed", "statusMessage": "ErrImagePull"}
    ]
    ops.session_logs = lambda sid: ""
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr("canfar_workload.dashboard.resolve_dashboard_url", lambda: None)
    sleeps: list[float] = []
    monkeypatch.setattr("canfar_workload.cli.time.sleep", sleeps.append)
    with pytest.raises(RuntimeError, match="ErrImagePull") as info:
        cluster_start_payload(timeout=1800)
    assert "m1" in str(info.value)
    assert sum(sleeps) <= 60, sum(sleeps)

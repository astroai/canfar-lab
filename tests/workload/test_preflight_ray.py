"""Network preflight and Ray-head helpers against fakes (no CANFAR, no Ray)."""

from __future__ import annotations

import socket
import stat
from pathlib import Path
from typing import Any

import pytest

from canfar_workload import preflight as pf
from canfar_workload import ray_cluster as rc
from canfar_workload.canfar_ops import AuthStatus, SessionLaunch
from canfar_workload.settings import ManagerSettings
from canfar_workload.state_store import StateStore

PASS_LOGS = (
    "WORKER_IP=10.0.0.5\n"
    "PROBE worker->manager:6379 PASS\n"
    "PROBE worker->manager:6380 PASS\n"
    "PROBE_RESULT PASS\n"
)
FAIL_LOGS = (
    "WORKER_IP=10.0.0.5\nPROBE worker->manager:6379 FAIL\nPROBE worker->manager:6380 FAIL\n"
    "PROBE_RESULT FAIL\n"
)


class FakeCanfar:
    def __init__(
        self,
        *,
        authenticated: bool = True,
        statuses: list[str] | None = None,
        logs: str = PASS_LOGS,
        launches: list[SessionLaunch] | Exception | None = None,
    ) -> None:
        self.authenticated = authenticated
        self.statuses = list(statuses or ["Succeeded"])
        self.logs = logs
        self.launches = launches
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []

    def auth_status(self) -> AuthStatus:
        return AuthStatus(self.authenticated, message=None if self.authenticated else "log in")

    def create_headless(self, **kwargs: Any) -> list[SessionLaunch]:
        self.created.append(kwargs)
        if isinstance(self.launches, Exception):
            raise self.launches
        if self.launches is not None:
            return self.launches
        return [SessionLaunch("probe1", kwargs["name"])]

    def wait_for_status(self, session_id: str, *, target: set[str], timeout_seconds: int) -> str:
        status = self.statuses.pop(0)
        if status == "raise":
            raise RuntimeError("CANFAR API down")
        return status

    def session_logs(self, session_id: str) -> str:
        return self.logs

    def destroy(self, session_id: str) -> bool:
        self.destroyed.append(session_id)
        return True


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ManagerSettings, StateStore]:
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
        worker_launch_timeout_seconds=30,
        preflight_timeout_seconds=60,
    )
    store = StateStore(cluster_id="cid")
    store.ensure_dir()
    monkeypatch.setattr(pf, "_wait_manager_ports", lambda *a, **k: True)
    return settings, store


def test_unauthenticated_preflight_launches_nothing(env) -> None:
    settings, store = env
    canfar = FakeCanfar(authenticated=False)
    report = pf.run_preflight(settings, canfar, store)  # type: ignore[arg-type]
    assert report.passed is False
    assert report.message == "log in"
    assert canfar.created == []


def test_passing_probe_is_persisted_and_destroyed(env) -> None:
    settings, store = env
    canfar = FakeCanfar(statuses=["Running", "Succeeded"])
    report = pf.run_preflight(settings, canfar, store)  # type: ignore[arg-type]
    assert report.passed is True
    assert report.worker_ip == "10.0.0.5"
    assert len(report.worker_to_manager) == 2
    assert canfar.destroyed == ["probe1"]
    env_sent = canfar.created[0]["env"]
    assert env_sent["PROBE_MANAGER_IP"] == "10.0.0.1"
    assert env_sent["PROBE_PORTS"] == "6379,6380,6381"
    assert canfar.created[0]["name"].startswith("ray-preflight-cid-")
    state = store.load()
    assert state is not None and state.preflight["passed"] is True
    assert state.preflight["manager_ip"] == "10.0.0.1"
    assert report.probe_logs_path and (store.dir / report.probe_logs_path).is_file()


def test_failing_probe_explains_network_isolation(env) -> None:
    settings, store = env
    canfar = FakeCanfar(logs=FAIL_LOGS, statuses=["Failed"])
    report = pf.run_preflight(settings, canfar, store)  # type: ignore[arg-type]
    assert report.passed is False
    assert "network isolation" in (report.message or "")
    assert canfar.destroyed == ["probe1"]


def test_pass_logs_with_a_failed_session_do_not_pass(env) -> None:
    settings, store = env
    report = pf.run_preflight(settings, FakeCanfar(statuses=["Error"]), store)  # type: ignore[arg-type]
    assert report.passed is False


def test_probe_is_destroyed_when_status_polling_fails(env) -> None:
    settings, store = env
    canfar = FakeCanfar(statuses=["raise"])
    with pytest.raises(RuntimeError):
        pf.run_preflight(settings, canfar, store)  # type: ignore[arg-type]
    assert canfar.destroyed == ["probe1"]


@pytest.mark.parametrize("launches", [RuntimeError("quota"), []])
def test_launch_failure_is_a_saved_report(env, launches) -> None:
    """An empty create result used to raise IndexError and save nothing."""
    settings, store = env
    report = pf.run_preflight(settings, FakeCanfar(launches=launches), store)  # type: ignore[arg-type]
    assert report.passed is False
    assert report.message
    saved = store.load()
    assert saved is not None and saved.preflight["passed"] is False


def test_unreachable_manager_ports_skip_the_probe(env, monkeypatch) -> None:
    settings, store = env
    monkeypatch.setattr(pf, "_wait_manager_ports", lambda *a, **k: False)
    canfar = FakeCanfar()
    report = pf.run_preflight(settings, canfar, store)  # type: ignore[arg-type]
    assert report.passed is False
    assert "not reachable" in (report.message or "")
    assert canfar.created == []


def test_wait_manager_ports_against_a_real_listener() -> None:
    with socket.socket() as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen()
        port = srv.getsockname()[1]
        assert pf._wait_manager_ports("127.0.0.1", f"{port}", timeout_seconds=2) is True
    assert pf._wait_manager_ports("127.0.0.1", "", timeout_seconds=1) is False
    assert pf._tcp_reachable("127.0.0.1", port, timeout=0.2) is False


# ------------------------------------------------------------------ ray_cluster


def _script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


NODES = [
    {"Alive": True, "NodeManagerAddress": "10.0.0.1", "NodeID": "head"},
    {"Alive": True, "NodeManagerAddress": "10.0.0.7:1234", "NodeID": "w7"},
    {"Alive": False, "NodeManagerAddress": "10.0.0.8", "NodeID": "dead"},
    {"Alive": True, "NodeManagerAddress": "", "NodeID": "noaddr"},
]


def test_node_helpers_ignore_dead_and_addressless_nodes() -> None:
    assert rc.live_worker_node_ips(NODES) == {"10.0.0.1", "10.0.0.7"}
    assert rc.node_ip_to_id(NODES) == {"10.0.0.1": "head", "10.0.0.7": "w7"}
    assert rc.count_live_nodes(NODES) == 3


def test_ray_address_uses_pod_ip_and_head_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAY_NODE_IP_ADDRESS", "10.1.2.3 10.9.9.9")
    monkeypatch.setenv("RAY_HEAD_PORT", "7000")
    assert rc.ray_address() == "10.1.2.3:7000"


def test_parse_worker_ip_from_logs() -> None:
    logs = "booting\nWorker 10.0.0.9 joining 10.0.0.1:6379\n"
    assert rc.parse_worker_ip_from_logs(logs) == "10.0.0.9"
    assert rc.parse_worker_ip_from_logs("nothing here") is None


class _Resp:
    def __init__(self, status: int, body: object) -> None:
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else ""

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError("boom", request=None, response=None)  # type: ignore[arg-type]

    def json(self) -> object:
        if isinstance(self._body, str):
            raise ValueError("not json")
        return self._body


def _fake_get(routes: dict[str, _Resp], seen: list[dict]):
    def get(url: str, headers=None, timeout=None):  # noqa: ANN001
        seen.append({"url": url, "headers": dict(headers or {})})
        for suffix, resp in routes.items():
            if suffix in url:
                return resp
        return _Resp(404, "nope")

    return get


def test_list_ray_nodes_uses_dashboard_state_api_with_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F8: status reads the dashboard HTTP API with the Ray token, no driver."""
    token = tmp_path / "tok"
    token.write_text("sekret\n", encoding="utf-8")
    monkeypatch.setenv("RAY_AUTH_TOKEN_PATH", str(token))
    monkeypatch.delenv("RAY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("CANFAR_TOKEN", raising=False)
    body = {
        "data": {
            "result": {
                "result": [
                    {
                        "node_id": "n1",
                        "node_ip": "10.0.0.1",
                        "state": "ALIVE",
                        "is_head_node": True,
                        "resources_total": {"memory": 1.0},
                        "labels": {"pool": "head"},
                    },
                    {
                        "node_id": "n2",
                        "node_ip": "10.0.0.2",
                        "state": "DEAD",
                        "state_message": "OOM",
                    },
                ]
            }
        }
    }
    seen: list[dict] = []
    import httpx

    monkeypatch.setattr(httpx, "get", _fake_get({"/api/v0/nodes": _Resp(200, body)}, seen))
    nodes = rc.list_ray_nodes()
    assert [n["NodeID"] for n in nodes] == ["n1", "n2"]
    assert nodes[0]["Alive"] and nodes[0]["NodeManagerAddress"] == "10.0.0.1"
    assert nodes[1]["Alive"] is False and nodes[1]["StateMessage"] == "OOM"
    assert rc.count_live_nodes(nodes=nodes) == 1
    assert seen[0]["headers"] == {"Authorization": "Bearer sekret"}
    assert seen[0]["url"].startswith("http://127.0.0.1:8265/")


@pytest.mark.parametrize("resp", [_Resp(401, "Unauthorized"), _Resp(200, {"a": 1})])
def test_list_ray_nodes_never_raises(monkeypatch: pytest.MonkeyPatch, resp: _Resp) -> None:
    import httpx

    monkeypatch.setattr(httpx, "get", _fake_get({"/api/v0/nodes": resp}, []))
    assert rc.list_ray_nodes() == []

    def boom(*_a, **_k):  # noqa: ANN002, ANN003
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "get", boom)
    assert rc.list_ray_nodes() == []


def test_ray_running(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    monkeypatch.setattr(httpx, "get", _fake_get({"gcs_healthz": _Resp(200, "success")}, []))
    assert rc.ray_running() is True
    monkeypatch.setattr(httpx, "get", _fake_get({}, []))
    assert rc.ray_running() is False


def test_wait_for_node_count(monkeypatch: pytest.MonkeyPatch) -> None:
    counts = iter([1, 1, 2, 3])
    monkeypatch.setattr(rc, "count_live_nodes", lambda nodes=None: next(counts))
    assert rc.wait_for_node_count(minimum=3, timeout_seconds=5, poll_seconds=0) == 3
    monkeypatch.setattr(rc, "count_live_nodes", lambda nodes=None: 1)
    assert rc.wait_for_node_count(minimum=3, timeout_seconds=0, poll_seconds=0) == 1

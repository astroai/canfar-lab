"""CANFAR autoscaler: PoolScaler (Skaha side) and the Ray BatchingNodeProvider."""

from __future__ import annotations

import importlib
import json
import sys
import time
import types
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from canfar_workload.canfar_ops import LaunchError, SessionLaunch
from canfar_workload.cluster_config import ClusterConfig, save_cluster_config
from canfar_workload.pools import NodePool

# --- a faithful stub of ray.autoscaler.batching_node_provider (Ray 2.60) ------


@dataclass
class _NodeData:
    kind: str
    type: str
    ip: str | None
    status: str
    replica_index: str | None = None


@dataclass
class _ScaleRequest:
    desired_num_workers: dict[str, int] = field(default_factory=dict)
    workers_to_delete: set[str] = field(default_factory=set)


class _BatchingNodeProvider:
    def __init__(self, provider_config: dict[str, Any], cluster_name: str) -> None:
        assert provider_config.get("disable_node_updaters") is True
        assert provider_config.get("disable_launch_config_check") is True
        assert provider_config.get("foreground_node_launch") is True
        self.provider_config = provider_config
        self.node_data_dict: dict[str, _NodeData] = {}
        self.scale_change_needed = False
        self.scale_request = _ScaleRequest()

    def post_process(self) -> None:
        if self.scale_change_needed:
            self.submit_scale_request(self.scale_request)
        self.scale_change_needed = False

    def non_terminated_nodes(self, tag_filters: dict[str, str]) -> list[str]:
        self.node_data_dict = self.get_node_data()
        counts: dict[str, int] = defaultdict(int)
        for nd in self.node_data_dict.values():
            if nd.kind != "head":
                counts[nd.type] += 1
        self.scale_request = _ScaleRequest(desired_num_workers=counts, workers_to_delete=set())
        return list(self.node_data_dict)

    def node_tags(self, node_id: str) -> dict[str, str]:
        nd = self.node_data_dict[node_id]
        return {
            "ray-node-type": nd.kind,
            "ray-node-status": nd.status,
            "ray-user-node-type": nd.type,
        }

    def internal_ip(self, node_id: str) -> str | None:
        return self.node_data_dict[node_id].ip

    def create_node(self, node_config, tags, count):  # noqa: ANN001
        self.scale_request.desired_num_workers[tags["ray-user-node-type"]] += count
        self.scale_change_needed = True

    def terminate_node(self, node_id: str) -> None:
        node_type = self.node_data_dict[node_id].type
        self.scale_request.desired_num_workers[node_type] -= 1
        self.scale_request.workers_to_delete.add(node_id)
        self.scale_change_needed = True


@pytest.fixture()
def autoscaler(monkeypatch: pytest.MonkeyPatch):
    mod = types.ModuleType("ray.autoscaler.batching_node_provider")
    mod.BatchingNodeProvider = _BatchingNodeProvider
    mod.NodeData = _NodeData
    for name in ("ray", "ray.autoscaler"):
        monkeypatch.setitem(sys.modules, name, sys.modules.get(name) or types.ModuleType(name))
    monkeypatch.setitem(sys.modules, "ray.autoscaler.batching_node_provider", mod)
    import canfar_workload.autoscaler as auto

    reloaded = importlib.reload(auto)
    yield reloaded
    monkeypatch.undo()
    importlib.reload(auto)


# --- fake Skaha -----------------------------------------------------------------


class FakeOps:
    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.fail_next: list[LaunchError] = []
        self.list_fails = False
        self.logs: dict[str, str] = {}
        self._n = 0

    def list_headless_sessions(self, *, name_prefix: str) -> list[dict[str, Any]]:
        if self.list_fails:
            raise RuntimeError("skaha down")
        return [dict(r) for r in self.sessions.values() if r["name"].startswith(name_prefix)]

    def create_headless(self, **kw: Any) -> list[SessionLaunch]:
        self.created.append(kw)
        if self.fail_next:
            raise self.fail_next.pop(0)
        out = []
        for i in range(kw["replicas"]):
            self._n += 1
            sid = f"s{self._n}"
            name = kw["name"] if kw["replicas"] == 1 else f"{kw['name']}-{i + 1}"
            self.sessions[sid] = {"id": sid, "name": name, "status": "Pending"}
            out.append(SessionLaunch(sid, name))
        return out

    def destroy(self, sid: str) -> bool:
        self.destroyed.append(sid)
        self.sessions.pop(sid, None)
        return True

    def session_logs(self, sid: str) -> str:
        return self.logs.get(sid, "")

    def session_status(self, sid: str) -> str:
        return self.sessions.get(sid, {}).get("status", "Unknown")


class Clock:
    def __init__(self) -> None:
        self.t = time.time()

    def __call__(self) -> float:
        return self.t


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_NODE_IP_ADDRESS", "10.0.0.1")
    monkeypatch.setenv("RAY_VERSION_EXPECTED", "2.60.1")
    monkeypatch.setenv("RAY_IMAGE_TAG", "26.12")
    monkeypatch.delenv("RAY_MANAGER_HEARTBEAT_PATH", raising=False)
    for var in ("CANFAR_REGISTRY__USERNAME", "CANFAR_REGISTRY__SECRET"):
        monkeypatch.setenv(var, "should-not-leak")
    return tmp_path


def _config(**pools: NodePool) -> ClusterConfig:
    config = ClusterConfig(
        name="c1",
        pools=pools
        or {
            "cpu-io": NodePool("cpu-io", cores=4, ram_gb=16, max_workers=4, max_pending=2),
            "mem-xl": NodePool(
                "mem-xl",
                flexible=False,
                cores=8,
                ram_gb=64,
                max_workers=2,
                max_pending=1,
                pending_minutes=15,
            ),
        },
    )
    save_cluster_config(config)
    return config


def _scaler(autoscaler_mod, config: ClusterConfig, ops: FakeOps, clock: Clock):
    return autoscaler_mod.PoolScaler(
        "c1",
        lambda: ClusterConfig.from_dict(json.loads(config.config_path.read_text())),
        ops=ops,
        clock=clock,
    )


# --- names -------------------------------------------------------------------------


def test_worker_names_round_trip(autoscaler) -> None:
    name = autoscaler.autoscaler_worker_name("c1", "cpu-io", 1, ms=1764710000000)
    assert name == "ray-as-c1-cpu-io-s1-1764710000000"
    assert autoscaler.parse_worker_name("c1", name) == ("cpu-io", 1)
    assert autoscaler.parse_worker_name("c1", name + "-3") == ("cpu-io", 1)
    assert autoscaler.parse_worker_name("c1", "ray-as-c10-cpu-s0-1764710000000") is None
    assert autoscaler.parse_worker_name("c1", "ray-as-c1-1764710000000") is None


# --- launches ------------------------------------------------------------------------


def test_launch_flexible_pool_env_contract(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    scaler.refresh()
    started = scaler.launch("cpu-io", 2)
    assert started == ["s1", "s2"]
    call = ops.created[0]
    assert call["replicas"] == 2 and call["cores"] is None and call["ram"] is None
    assert call["image"] == "images.canfar.net/astroai/ray-worker:26.12"
    # Ray starts explicitly, whatever the image's ENTRYPOINT (improc, specproc).
    assert call["cmd"] == "/opt/astroai/bin/start-ray-worker.sh" and call.get("args") is None
    env = call["env"]
    assert env["RAY_AUTH_MODE"] == "token"
    assert env["RAY_AUTH_TOKEN_PATH"] == str(home / ".ray" / "auth_token")
    assert env["RAY_NODE_TYPE_NAME"] == "cpu-io"
    assert env["RAY_WORKER_CPUS"] == "4"
    assert int(env["RAY_WORKER_MEMORY_BYTES"]) < 16 * 1024**3
    assert int(env["RAY_WORKER_OBJECT_STORE_BYTES"]) > 0
    assert "pool_cpu_io:1000" in env["RAY_WORKER_RESOURCES"]
    assert "astroai.pool:cpu-io" in env["RAY_WORKER_LABELS"]
    assert env["RAY_HEAD_IP"] == "10.0.0.1"
    assert env["RAY_NODE_REGISTRY_DIR"].endswith("/clusters/c1/nodes")
    assert not any(k.startswith("CANFAR_REGISTRY") for k in env)
    assert "should-not-leak" not in json.dumps(env)
    assert not any("$" in v or " " in v for v in env.values())


def test_launch_fixed_pool_passes_shape(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    scaler.refresh()
    scaler.launch("mem-xl", 1)
    call = ops.created[0]
    assert (call["cores"], call["ram"]) == (8, 64)
    assert call["name"].startswith("ray-as-c1-mem-xl-s0-")


def test_pending_budget_caps_launches(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    scaler.refresh()
    assert len(scaler.launch("cpu-io", 4)) == 2  # max_pending=2
    scaler.refresh()
    assert scaler.launch("cpu-io", 1) == []
    events = [e["kind"] for e in scaler.state.events]
    assert "throttled" in events
    for row in ops.sessions.values():
        row["status"] = "Running"
    scaler.refresh()
    assert len(scaler.launch("cpu-io", 5)) == 2  # max_workers=4


def test_launch_failure_records_skaha_text_and_backs_off(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    scaler.refresh()
    ops.fail_next = [LaunchError("Skaha refused 1 of 1: HTTP 400: Illegal group reference")]
    assert scaler.launch("mem-xl", 1) == []
    st = scaler.pool_state("mem-xl")
    assert "Illegal group reference" in (st.last_error or "")
    assert st.backoff_until > clock.t
    assert scaler.launch("mem-xl", 1) == []  # in backoff: no Skaha call
    clock.t += 1
    assert scaler.launch("mem-xl", 1) == []
    assert len(ops.created) == 1
    assert st.launch_errors_total == 1
    # One backoff event per backoff window, not one per autoscaler update.
    assert sum(1 for e in scaler.state.events if e["kind"] == "backoff") == 1
    status = json.loads(config.status_path.read_text())
    assert "Illegal group reference" in status["pools"]["mem-xl"]["last_error"]
    assert status["errors"][-1]["pool"] == "mem-xl"
    # A second failure moves the pool to its fallback shape (flexible).
    clock.t = st.backoff_until + 1
    ops.fail_next = [LaunchError("quota")]
    scaler.launch("mem-xl", 1)
    assert scaler.pool_state("mem-xl").level == 1
    clock.t = scaler.pool_state("mem-xl").backoff_until + 1
    scaler.launch("mem-xl", 1)
    assert ops.created[-1]["cores"] is None
    assert "-s1-" in ops.created[-1]["name"]
    assert scaler.pool_state("mem-xl").consecutive_failures == 0


def test_stale_pending_falls_back_to_flexible(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    scaler.refresh()
    [sid] = scaler.launch("mem-xl", 1)
    ops.sessions[sid]["startTime"] = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(clock.t - 16 * 60)
    )
    workers = scaler.refresh()
    assert sid not in workers and sid in ops.destroyed
    assert scaler.pool_state("mem-xl").level == 1
    assert scaler.pool_state("mem-xl").pending_timeouts == 1
    scaler.launch("mem-xl", 1)
    assert ops.created[-1]["cores"] is None  # flexible fallback
    # After the hold time the primary shape is tried again.
    clock.t += 31 * 60
    scaler.refresh()
    assert scaler.pool_state("mem-xl").level == 0


def test_flexible_pool_waits_rather_than_deleting(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)
    clock.t += 3600
    assert sid in scaler.refresh()


def test_failed_sessions_are_recorded_then_deleted(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)
    ops.sessions[sid]["status"] = "Failed"
    ops.logs[sid] = "booting\nERROR: OOMKilled by the kernel\n"
    assert sid not in scaler.refresh()
    assert sid in ops.destroyed
    st = scaler.pool_state("cpu-io")
    assert st.failed_total == 1 and st.oom_kills == 1
    assert "OOMKilled" in (st.last_error or "")


def test_crash_looping_workers_back_off_exponentially(autoscaler, home: Path) -> None:
    """Skaha accepts every launch but each worker fails (bad image or token)."""
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    st = scaler.pool_state("cpu-io")
    holds = []
    for _ in range(3):
        scaler.refresh()
        [sid] = scaler.launch("cpu-io", 1)
        ops.sessions[sid]["status"] = "Failed"
        ops.logs[sid] = "ERROR: cannot reach Ray head at 10.0.0.1:6379\n"
        scaler.refresh()
        holds.append(st.backoff_until - clock.t)
        assert scaler.launch("cpu-io", 1) == []  # held
        clock.t = st.backoff_until + 1
    assert holds == [20, 40, 80]
    assert st.failed_streak == 3 and st.consecutive_failures == 0
    # A worker that stays up for a while ends the streak.
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)
    ops.sessions[sid]["status"] = "Running"
    scaler._ips[sid] = "10.0.0.9"
    scaler.refresh()
    clock.t += 121
    scaler.refresh()
    assert st.failed_streak == 0


def _fail(ops: FakeOps, sid: str, log: str, image: str | None = None) -> None:
    ops.sessions[sid]["status"] = "Failed"
    ops.logs[sid] = log
    if image:
        ops.sessions[sid]["image"] = image


def test_science_image_pool_launches_it_with_the_worker_script(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    config = _config(sp=NodePool("sp", image="specproc", max_workers=2))
    scaler = _scaler(autoscaler, config, ops, clock)
    scaler.refresh()
    scaler.launch("sp", 1)
    call = ops.created[0]
    assert call["image"] == "images.canfar.net/astroai/specproc:26.12"
    assert call["cmd"] == "/opt/astroai/bin/start-ray-worker.sh"
    assert scaler.status_payload()["pools"]["sp"]["image_name"] == "specproc"


@pytest.mark.parametrize(
    ("log", "why"),
    [
        (
            "ERROR: Ray version mismatch: installed=2.54.0 expected=2.60.1\n",
            "it has Ray 2.54.0 and the cluster runs Ray 2.60.1",
        ),
        (
            "ERROR: Ray version mismatch: installed= expected=2.60.1\n",
            "Ray is not installed in its ASTROAI_RAY_VENV",
        ),
        (
            'exec: "/opt/astroai/bin/start-ray-worker.sh": stat: no such file or directory\n',
            "it has no /opt/astroai/bin/start-ray-worker.sh",
        ),
    ],
)
def test_a_worker_that_cannot_run_ray_blocks_its_pool(
    autoscaler, home: Path, log: str, why: str
) -> None:
    """The first worker to show its image is not Ray-ready stops the pool's retries."""
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)
    _fail(ops, sid, log)
    scaler.refresh()
    st = scaler.pool_state("cpu-io")
    assert st.blocked and why in st.blocked
    assert "images.canfar.net/astroai/ray-worker:26.12 cannot be a Ray worker" in st.blocked
    clock.t = st.backoff_until + 3600  # backoff long over: still no launch
    scaler.refresh()
    assert scaler.launch("cpu-io", 1) == []
    assert len(ops.created) == 1
    status = json.loads(config.status_path.read_text())
    assert status["pools"]["cpu-io"]["blocked"] == st.blocked
    assert [e["kind"] for e in status["events"]].count("blocked") == 1


def test_a_new_image_or_a_new_start_lifts_the_block(
    autoscaler, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)
    _fail(ops, sid, "ERROR: Ray version mismatch: installed=2.0.0 expected=2.60.1\n")
    scaler.refresh()
    assert scaler.pool_state("cpu-io").blocked
    config.pools["cpu-io"].image = "improc"
    save_cluster_config(config)
    scaler.refresh()
    assert len(scaler.launch("cpu-io", 1)) == 1
    st = scaler.pool_state("cpu-io")
    assert st.blocked is None and st.failed_streak == 0
    assert ops.created[-1]["image"] == "images.canfar.net/astroai/improc:26.12"
    # Same image, re-saved config (cluster start again after fixing the tag).
    [sid] = [s for s, row in ops.sessions.items() if row["status"] == "Pending"]
    _fail(ops, sid, "ERROR: Ray version mismatch: installed=2.0.0 expected=2.60.1\n")
    scaler.refresh()
    assert st.blocked
    # updated_at has one-second resolution: a later save, without waiting.
    import canfar_workload.cluster_config as cc

    monkeypatch.setattr(cc, "_now", lambda: "2099-01-01T00:00:00+00:00")
    save_cluster_config(config)
    scaler.refresh()
    assert len(scaler.launch("cpu-io", 1)) == 1


def test_a_worker_of_the_previous_image_does_not_block_the_new_one(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)
    config.pools["cpu-io"].image = "improc"
    save_cluster_config(config)
    _fail(
        ops,
        sid,
        "ERROR: Ray version mismatch: installed=2.0.0 expected=2.60.1\n",
        image="images.canfar.net/astroai/ray-worker:26.12",
    )
    scaler.refresh()
    assert scaler.pool_state("cpu-io").blocked is None


def test_workers_failing_without_any_log_block_after_two(autoscaler, home: Path) -> None:
    """No log at all: the container never ran (no worker script in the image)."""
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    st = scaler.pool_state("cpu-io")
    scaler.refresh()
    [first] = scaler.launch("cpu-io", 1)
    _fail(ops, first, "")
    scaler.refresh()
    assert st.blocked is None and st.silent_failures == 1
    assert "may not have /opt/astroai/bin/start-ray-worker.sh" in (st.last_error or "")
    clock.t = st.backoff_until + 1
    scaler.refresh()
    [second] = scaler.launch("cpu-io", 1)
    _fail(ops, second, "")
    scaler.refresh()
    assert st.blocked and "without a log line" in st.blocked


def test_healthy_workers_lost_without_a_log_do_not_block(autoscaler, home: Path) -> None:
    """A node drain kills workers that ran fine: no log, but no block either."""
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    st = scaler.pool_state("cpu-io")
    scaler.refresh()
    sids = [scaler.launch("cpu-io", 1)[0] for _ in range(2)]
    for i, sid in enumerate(sids):
        ops.sessions[sid]["status"] = "Running"
        (config.nodes_dir / f"{sid}.json").write_text(json.dumps({"ip": f"10.3.3.{i + 1}"}))
    scaler.refresh()
    clock.t += autoscaler._HEALTHY_AFTER_S + 1
    scaler.refresh()
    for sid in sids:
        _fail(ops, sid, "")
    scaler.refresh()
    assert st.blocked is None and st.silent_failures == 0
    assert len(scaler.launch("cpu-io", 1)) == 1


def test_a_silent_failure_block_is_retried_later(autoscaler, home: Path) -> None:
    """A no-log block may be a transient pull failure: it lifts, then doubles."""
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    st = scaler.pool_state("cpu-io")

    def _silent_fail() -> None:
        scaler.refresh()
        clock.t = max(clock.t, st.backoff_until + 1)
        [sid] = scaler.launch("cpu-io", 1)
        _fail(ops, sid, "")
        scaler.refresh()

    _silent_fail()
    _silent_fail()
    assert st.blocked and st.blocked_soft and "Retrying in 10 min" in st.blocked
    assert scaler.launch("cpu-io", 1) == []
    clock.t += autoscaler._SOFT_BLOCK_RETRY_S + 1
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)  # the block lifted: launching again
    assert st.blocked is None
    # One more silent failure blocks again, for twice as long.
    _fail(ops, sid, "")
    scaler.refresh()
    assert st.blocked and "Retrying in 20 min" in st.blocked
    clock.t += autoscaler._SOFT_BLOCK_RETRY_S + 1
    scaler.refresh()
    assert scaler.launch("cpu-io", 1) == [] and st.blocked  # not yet: 20 min this time


def test_an_explicit_worker_error_block_is_not_retried_by_time(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    st = scaler.pool_state("cpu-io")
    scaler.refresh()
    [sid] = scaler.launch("cpu-io", 1)
    _fail(ops, sid, "ERROR: Ray version mismatch: installed=2.0.0 expected=2.61.0\n")
    scaler.refresh()
    assert st.blocked and not st.blocked_soft
    clock.t += 24 * 3600
    scaler.refresh()
    assert st.blocked and scaler.launch("cpu-io", 1) == []


def test_a_log_that_cannot_be_fetched_is_not_a_silent_failure(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)

    def _down(sid: str) -> str:
        raise RuntimeError("skaha logs 503")

    ops.session_logs = _down  # type: ignore[method-assign]
    st = scaler.pool_state("cpu-io")
    for _ in range(3):
        scaler.refresh()
        [sid] = scaler.launch("cpu-io", 1)
        _fail(ops, sid, "")
        scaler.refresh()
        clock.t = st.backoff_until + 1
    assert st.blocked is None and st.silent_failures == 0


def test_unknown_pool_workers_are_drained(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    ops.sessions["x"] = {"id": "x", "name": "ray-as-c1-gone-s0-1764710000000", "status": "Running"}
    ops.sessions["y"] = {"id": "y", "name": "ray-as-c1-1764710000000", "status": "Running"}
    workers = scaler.refresh()
    assert "x" in ops.destroyed and "x" not in workers
    assert "y" not in ops.destroyed  # other naming scheme: left alone


def test_ip_from_registry_file_then_logs(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    scaler.refresh()
    a, b = scaler.launch("cpu-io", 2)
    ops.sessions[a]["status"] = ops.sessions[b]["status"] = "Running"
    (config.nodes_dir / f"{a}.json").write_text(json.dumps({"ip": "10.1.1.1"}))
    ops.logs[b] = "Worker 10.2.2.2 joining 10.0.0.1:6379 (cluster c1)\n"
    workers = scaler.refresh()
    assert workers[a].ip == "10.1.1.1" and workers[b].ip == "10.2.2.2"


def test_list_failure_keeps_last_view_and_blocks_scaling(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    scaler.refresh()
    scaler.launch("cpu-io", 1)
    ops.list_fails = True
    assert len(scaler.refresh()) == 1
    assert scaler.list_error and "skaha down" in scaler.list_error


def test_pool_edits_apply_live(autoscaler, home: Path) -> None:
    ops, clock = FakeOps(), Clock()
    config = _config()
    scaler = _scaler(autoscaler, config, ops, clock)
    config.pools["cpu-io"].max_workers = 1
    save_cluster_config(config)
    scaler.refresh()
    assert len(scaler.launch("cpu-io", 3)) == 1


# --- the Ray provider ------------------------------------------------------------------


def _provider(autoscaler_mod, config: ClusterConfig, ops: FakeOps, v2: bool = False):
    provider_cfg = {
        "type": "external",
        "module": "canfar_workload.autoscaler.CanfarNodeProvider",
        "disable_node_updaters": True,
        "disable_launch_config_check": True,
        "foreground_node_launch": True,
        "config": {
            "cluster_config_path": str(config.config_path),
            "autoscaler_version": 2 if v2 else 1,
            "_ops": ops,
        },
    }
    return autoscaler_mod.CanfarNodeProvider(provider_cfg, "c1")


def test_provider_batches_one_create_per_pool(autoscaler, home: Path) -> None:
    ops = FakeOps()
    provider = _provider(autoscaler, _config(), ops)
    nodes = provider.non_terminated_nodes({})
    assert nodes == ["ray-head"]
    assert provider.node_tags("ray-head")["ray-node-type"] == "head"
    provider.create_node({}, {"ray-user-node-type": "cpu-io"}, 1)
    provider.create_node({}, {"ray-user-node-type": "cpu-io"}, 1)
    assert ops.created == []  # nothing until post_process
    provider.post_process()
    assert len(ops.created) == 1 and ops.created[0]["replicas"] == 2


def test_provider_node_data_and_idle_delete(autoscaler, home: Path) -> None:
    ops = FakeOps()
    config = _config()
    provider = _provider(autoscaler, config, ops)
    provider.non_terminated_nodes({})
    provider.create_node({}, {"ray-user-node-type": "cpu-io"}, 1)
    provider.post_process()
    nodes = provider.non_terminated_nodes({})
    [sid] = [n for n in nodes if n != "ray-head"]
    assert provider.node_tags(sid)["ray-node-status"].startswith("skaha-pending")
    assert provider.internal_ip(sid) is None
    ops.sessions[sid]["status"] = "Running"
    (config.nodes_dir / f"{sid}.json").write_text(json.dumps({"ip": "10.3.3.3"}))
    provider.non_terminated_nodes({})
    assert provider.node_tags(sid)["ray-node-status"] == "up-to-date"
    assert provider.internal_ip(sid) == "10.3.3.3"
    provider.terminate_node(sid)
    provider.post_process()
    assert sid in ops.destroyed
    assert provider.non_terminated_nodes({}) == ["ray-head"]


def test_provider_refuses_to_scale_on_list_failure(autoscaler, home: Path) -> None:
    ops = FakeOps()
    provider = _provider(autoscaler, _config(), ops)
    provider.non_terminated_nodes({})
    assert provider.safe_to_scale() is True
    ops.list_fails = True
    provider.non_terminated_nodes({})
    assert provider.safe_to_scale() is False


def test_provider_v2_launches_immediately_with_request_tag(autoscaler, home: Path) -> None:
    ops = FakeOps()
    provider = _provider(autoscaler, _config(), ops, v2=True)
    provider.non_terminated_nodes({})
    out = provider.create_node(
        {}, {"ray-user-node-type": "cpu-io", "ray-launch-request": "req-1"}, 1
    )
    assert list(out) == ["s1"] and len(ops.created) == 1
    provider.non_terminated_nodes({})
    assert provider.node_tags("s1")["ray-launch-request"] == "req-1"
    assert provider.is_running("s1") is False
    provider.terminate_nodes(["s1"])
    assert "s1" in ops.destroyed


# --- GC and teardown -----------------------------------------------------------------------


def test_gc_deletes_only_finished_sessions(autoscaler) -> None:
    ops = FakeOps()
    ops.sessions = {
        "a": {"id": "a", "name": "ray-as-c1-cpu-s0-1764710000000", "status": "Failed"},
        "b": {"id": "b", "name": "ray-as-c1-cpu-s0-1764710000001", "status": "Running"},
        "c": {"id": "c", "name": "ray-as-c1-cpu-s0-1764710000002", "status": "Completed"},
        "d": {"id": "d", "name": "ray-as-c2-cpu-s0-1764710000002", "status": "Failed"},
    }
    assert sorted(autoscaler.gc_autoscaler_sessions(ops, "c1")) == ["a", "c"]
    assert sorted(autoscaler.destroy_autoscaler_workers(ops, cluster_name="c1")) == ["b"]
    assert "d" in ops.sessions


def test_write_autoscaling_config_legacy(autoscaler, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    out = autoscaler.write_autoscaling_config(
        path=tmp_path / "a.yaml",
        cluster_name="c1",
        worker_count=0,
        max_workers=3,
        cores=2,
        ram_gb=8,
        idle_timeout_minutes=2,
    )
    import yaml

    doc = yaml.safe_load(out.read_text())
    assert doc["idle_timeout_minutes"] == 2
    assert doc["provider"]["module"] == "canfar_workload.autoscaler.CanfarNodeProvider"
    assert doc["available_node_types"]["cpu"]["max_workers"] == 3
    inline = ClusterConfig.from_dict(doc["provider"]["config"]["cluster"])
    assert inline.pools["cpu"].cores == 2


def test_import_guard_without_ray(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "ray.autoscaler.batching_node_provider", None)
    import canfar_workload.autoscaler as auto

    reloaded = importlib.reload(auto)
    try:
        assert reloaded._BatchingBase is object
        assert reloaded._RAY_IMPORT_ERROR is not None
        with pytest.raises(RuntimeError, match="needs Ray"):
            reloaded.CanfarNodeProvider({}, "c1")
    finally:
        monkeypatch.undo()
        importlib.reload(auto)


# --- legacy ray-manager.env --------------------------------------------------------------


def test_write_and_read_manager_autoscaling_env(tmp_path: Path, monkeypatch) -> None:
    from canfar_workload.autoscaler import (
        read_manager_autoscaling_env,
        write_manager_autoscaling_env,
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ASTROAI_WORKLOAD_SRC", raising=False)
    path = write_manager_autoscaling_env(min_workers=1, max_workers=4, cores=8, ram_gb=64)
    assert path == tmp_path / ".config" / "canfar" / "lab" / "ray-manager.env"
    assert read_manager_autoscaling_env() == {
        "min_workers": 1,
        "max_workers": 4,
        "cores": 8,
        "ram_gb": 64,
        "gpus": 0,
        "idle_timeout_minutes": 5,
    }
    write_manager_autoscaling_env(enabled=False)
    assert read_manager_autoscaling_env() is None


def test_a_throttled_pool_logs_once_per_situation(autoscaler, home: Path) -> None:
    """Ray asks again every update (~5 s); the event ring (60) must not fill with it."""
    ops, clock = FakeOps(), Clock()
    scaler = _scaler(autoscaler, _config(), ops, clock)
    scaler.refresh()
    scaler.launch("cpu-io", 1)
    scaler.state.events.append({"kind": "launch_failed", "pool": "mem-xl"})
    for _ in range(100):  # 1 Pending of max_pending 2: launches one more, then waits
        clock.t += 5
        scaler.refresh()
        scaler.reconcile({"cpu-io": 4}, set())
    kinds = [e["kind"] for e in scaler.state.events]
    assert kinds.count("throttled") == 1, kinds[-5:]
    assert "launch_failed" in kinds
    for row in ops.sessions.values():
        row["status"] = "Running"
    scaler.refresh()
    assert len(scaler.launch("cpu-io", 5)) == 2  # room again: no throttle
    assert scaler.launch("cpu-io", 1) == []  # now at max_workers: a new situation
    assert [e["kind"] for e in scaler.state.events].count("throttled") == 2

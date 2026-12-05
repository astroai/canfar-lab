"""Autoscaler scenarios: Ray's real StandardAutoscaler (v1) against a Skaha stub.

The chain under test is the one a manager runs: Ray's ``StandardAutoscaler``
reads the generated cluster YAML, loads ``CanfarNodeProvider`` as an
``external`` provider, and the provider drives the real ``CanfarOps`` over a
stubbed canfar ``Session`` (:mod:`tests.skaha_stub`). Load is injected through
Ray's ``LoadMetrics`` the way the monitor does it from GCS.

Skipped where Ray is not installed (the default Pixi env); run in a Ray venv:
``bash scripts/ci-ray.sh``, or ``python -m pytest tests/workload/test_autoscaler_scenarios.py``.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest

ray = pytest.importorskip("ray")

from ray.autoscaler._private.autoscaler import StandardAutoscaler  # noqa: E402
from ray.autoscaler._private.load_metrics import LoadMetrics  # noqa: E402
from ray.autoscaler._private.providers import _clear_provider_cache  # noqa: E402

from canfar_workload import autoscaler as autoscaler_mod  # noqa: E402
from canfar_workload import canfar_ops  # noqa: E402
from canfar_workload.cluster_config import ClusterConfig, save_cluster_config  # noqa: E402
from canfar_workload.pools import NodePool, pool_resource_name  # noqa: E402
from tests.skaha_stub import OK, TIMEOUT, TIMEOUT_CREATED, FakeSkaha  # noqa: E402

HEAD_IP = "10.0.0.1"


class Clock:
    def __init__(self) -> None:
        self.t = time.time()

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeGcs:
    def __init__(self) -> None:
        self.drained: list[bytes] = []

    def drain_nodes(self, node_ids: Any, timeout: int = 5) -> list[bytes]:
        self.drained.extend(node_ids)
        return list(node_ids)


def _pools() -> dict[str, NodePool]:
    return {
        "cpu": NodePool("cpu", cores=2, ram_gb=8, max_workers=4, max_pending=2),
        "mem-xl": NodePool(
            "mem-xl",
            flexible=False,
            cores=8,
            ram_gb=64,
            max_workers=2,
            max_pending=1,
            pending_minutes=15,
        ),
    }


class Harness:
    """One manager: a StandardAutoscaler, its provider, Skaha and load metrics."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, home: Path, **config_kw: Any) -> None:
        self.clock = Clock()
        self.sk = FakeSkaha(self.clock)
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(canfar_ops.CanfarOps, "_fresh_session", lambda _self: self.sk.session())
        monkeypatch.setattr(canfar_ops, "_registry_credential", lambda _s, _i: None)
        monkeypatch.setattr(canfar_ops.time, "sleep", lambda _s: None)
        monkeypatch.setattr(autoscaler_mod.time, "sleep", lambda _s: None)
        config_kw.setdefault("pools", _pools())
        self.config = ClusterConfig(name="c1", idle_timeout_minutes=1, **config_kw)
        save_cluster_config(self.config)
        self.lm = LoadMetrics()
        self.gcs = FakeGcs()
        self.demand: list[dict[str, float]] = []
        self.idle: dict[str, float] = {}
        self.joined: dict[str, str] = {}
        self._ip = 10
        self.start()

    def start(self) -> None:
        """(Re)start the autoscaler: a manager restart reuses /arc state only."""
        _clear_provider_cache()
        self.auto = StandardAutoscaler(
            str(self.config.yaml_path),
            self.lm,
            self.gcs,
            update_interval_s=0,
            prefix_cluster_info=False,
        )
        self.provider = self.auto.provider
        assert isinstance(self.provider, autoscaler_mod.CanfarNodeProvider)
        self.scaler = self.provider.scaler
        self.scaler.clock = self.clock

    # -- what the monitor would see from GCS ---------------------------------------

    def join(self, sid: str) -> str:
        """The session is Running and its raylet registered with the head."""
        self._ip += 1
        ip = f"10.0.1.{self._ip}"
        self.sk.set_status(sid, "Running")
        nodes = self.config.nodes_dir
        nodes.mkdir(parents=True, exist_ok=True)
        (nodes / f"{sid}.json").write_text(json.dumps({"ip": ip}))
        self.joined[sid] = ip
        return ip

    def _feed_load_metrics(self) -> None:
        self.lm.update(
            HEAD_IP,
            b"head",
            {"CPU": 0},
            {"CPU": 0},
            0,
            waiting_bundles=list(self.demand),
        )
        for sid, ip in self.joined.items():
            if sid not in self.sk.sessions:
                continue
            row = self.sk.sessions[sid]
            pool = autoscaler_mod.parse_worker_name("c1", row["name"])
            assert pool is not None
            res = self.config.pools[pool[0]].ray_resources()
            # The monitor passes the cluster-wide demand on every node's update.
            self.lm.update(
                ip,
                sid.encode(),
                res,
                res,
                self.idle.get(sid, 0),
                waiting_bundles=list(self.demand),
            )

    def update(self, n: int = 1) -> None:
        for _ in range(n):
            self._feed_load_metrics()
            self.auto.update()

    # -- views -----------------------------------------------------------------------

    def live(self, pool: str | None = None) -> list[dict[str, Any]]:
        prefix = "ray-as-c1-" + (f"{pool}-s" if pool else "")
        return self.sk.live(prefix)

    def ask(self, pool: str, n: int) -> None:
        """*n* tasks that each need a whole worker of *pool*."""
        cores = self.config.pools[pool].cores
        self.demand = [{"CPU": cores, pool_resource_name(pool): 1}] * n

    def pool_state(self, pool: str) -> autoscaler_mod.PoolState:
        return self.scaler.pool_state(pool)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_NODE_IP_ADDRESS", HEAD_IP)
    monkeypatch.setenv("RAY_VERSION_EXPECTED", "2.60.1")
    monkeypatch.setenv("RAY_IMAGE_TAG", "26.12")
    monkeypatch.delenv("RAY_enable_autoscaler_v2", raising=False)
    for var in ("CANFAR_REGISTRY__USERNAME", "CANFAR_REGISTRY__SECRET"):
        monkeypatch.setenv(var, "should-not-leak")
    return tmp_path


@pytest.fixture()
def h(home: Path, monkeypatch: pytest.MonkeyPatch) -> Harness:
    return Harness(monkeypatch, home)


# --- scale up -------------------------------------------------------------------------


def test_scale_up_from_zero_one_batched_create(h: Harness) -> None:
    h.update()
    assert h.sk.creates == []
    h.ask("cpu", 2)
    h.update()
    assert len(h.sk.creates) == 1
    create = h.sk.creates[0]
    assert create["replicas"] == 2
    assert create["cores"] is None and create["ram"] is None  # flexible pool
    assert create["env"]["RAY_AUTH_MODE"] == "token"
    assert not any(k.startswith("CANFAR_REGISTRY") for k in create["env"])
    assert "should-not-leak" not in json.dumps(h.sk.creates)
    assert len(h.live("cpu")) == 2
    # Nothing more while they are Pending and the demand is covered.
    h.update(3)
    assert len(h.sk.creates) == 1
    for row in h.live("cpu"):
        h.join(row["id"])
    h.update(2)
    assert len(h.sk.creates) == 1


def test_multi_pool_request_launches_each_pool(h: Harness) -> None:
    h.demand = [{"CPU": 2, "pool_cpu": 1}, {"CPU": 8, "pool_mem_xl": 1}]
    h.update()
    by_pool = {c["name"].split("-s")[0]: c for c in h.sk.creates}
    assert set(by_pool) == {"ray-as-c1-cpu", "ray-as-c1-mem-xl"}
    mem = by_pool["ray-as-c1-mem-xl"]
    assert (mem["cores"], mem["ram"], mem["replicas"]) == (8, 64, 1)
    assert by_pool["ray-as-c1-cpu"]["cores"] is None


def test_pending_budget_caps_a_burst(h: Harness) -> None:
    h.ask("cpu", 4)
    h.update(3)
    assert len(h.live("cpu")) == 2  # max_pending
    for row in h.live("cpu"):
        h.join(row["id"])
    h.update(2)
    assert len(h.live("cpu")) == 4


def test_pending_timeout_falls_back_to_flexible(h: Harness) -> None:
    h.ask("mem-xl", 1)
    h.update()
    (row,) = h.live("mem-xl")
    assert "-s0-" in row["name"]
    h.clock.advance(16 * 60)
    h.update()
    assert row["id"] in h.sk.destroyed
    (row2,) = h.live("mem-xl")
    assert "-s1-" in row2["name"]
    assert h.sk.creates[-1]["cores"] is None
    assert h.pool_state("mem-xl").pending_timeouts == 1
    # The flexible fallback is not timed out.
    h.clock.advance(60 * 60)
    h.update()
    assert [r["id"] for r in h.live("mem-xl")] == [row2["id"]]


# --- launch failures --------------------------------------------------------------------


def test_skaha_400_is_recorded_with_its_text_and_backs_off(h: Harness) -> None:
    h.sk.plan = [(400, "image not allowed: ray-worker")]
    h.ask("cpu", 1)
    h.update()
    st = h.pool_state("cpu")
    assert h.live() == []
    assert "image not allowed" in (st.last_error or "")
    assert st.backoff_until > h.clock()
    h.update(3)
    assert len(h.sk.creates) == 1  # held during backoff
    status = json.loads(h.config.status_path.read_text())
    assert "image not allowed" in status["pools"]["cpu"]["last_error"]
    h.clock.advance(st.backoff_until - h.clock() + 1)
    h.update()
    assert len(h.sk.creates) == 2
    assert len(h.live("cpu")) == 1
    assert st.consecutive_failures == 0 and st.backoff_until == 0


def test_skaha_500_and_timeout_without_a_session_back_off(h: Harness) -> None:
    h.sk.plan = [(500, "internal error")]
    h.ask("cpu", 1)
    h.update()
    assert h.live() == []
    assert "HTTP 500: internal error" in (h.pool_state("cpu").last_error or "")
    h.clock.advance(3600)
    h.sk.plan = [TIMEOUT]
    h.update()
    assert h.live() == []
    assert h.pool_state("cpu").consecutive_failures == 2


def test_timeout_after_skaha_created_the_session_is_not_a_double_launch(h: Harness) -> None:
    h.sk.plan = [TIMEOUT_CREATED]
    h.ask("cpu", 1)
    h.update()
    live = h.live("cpu")
    assert len(live) == 1
    assert h.pool_state("cpu").consecutive_failures == 0  # recovered by name
    h.update(3)
    assert len(h.live("cpu")) == 1
    assert len(h.sk.creates) == 1


def _record_sleeps(h: Harness) -> list[float]:
    slept: list[float] = []
    h.monkeypatch.setattr(canfar_ops.time, "sleep", slept.append)
    h.monkeypatch.setattr(autoscaler_mod.time, "sleep", slept.append)
    return slept


@pytest.mark.parametrize("failure", [TIMEOUT, (502, "bad gateway")])
def test_a_launch_failure_does_not_stall_the_update_loop(h: Harness, failure: Any) -> None:
    """v1 launches inside update(): no ~40 s of name probes after a timeout or 5xx."""
    slept = _record_sleeps(h)
    h.sk.plan = [failure]
    h.ask("cpu", 1)
    listings = 0
    fetch = h.sk.session().__class__.fetch

    def counting_fetch(self: Any, *a: Any, **kw: Any) -> Any:
        nonlocal listings
        listings += 1
        return fetch(self, *a, **kw)

    h.monkeypatch.setattr("tests.skaha_stub.FakeSession.fetch", counting_fetch)
    h.update()
    assert sum(slept) <= 1, slept
    assert listings <= 2  # the update's own listing + at most one name probe
    assert h.pool_state("cpu").consecutive_failures == 1


def test_session_listed_late_after_a_timeout_is_adopted_not_doubled(h: Harness) -> None:
    """Skaha created it but lists it only after the probe: hold, then adopt it."""
    h.sk.plan = [TIMEOUT]
    h.ask("cpu", 1)
    h.update()
    assert h.live("cpu") == [] and len(h.sk.creates) == 1
    # It shows up in Skaha's listing a little later, under the requested name.
    h.sk.add(h.sk.creates[0]["name"], env=h.sk.creates[0]["env"])
    h.clock.advance(st_backoff := h.pool_state("cpu").backoff_until - h.clock() + 1)
    assert st_backoff > 0
    h.update(3)
    assert len(h.live("cpu")) == 1
    assert len(h.sk.creates) == 1


def test_unconfirmed_launch_holds_its_slot_until_listed(h: Harness) -> None:
    """While a timed-out launch is unaccounted for, it counts against the pool."""
    h.sk.plan = [TIMEOUT]
    h.ask("cpu", 1)
    h.update()
    h.clock.advance(h.pool_state("cpu").backoff_until - h.clock() + 1)
    h.update()
    assert len(h.sk.creates) == 1  # not relaunched while it may still appear
    status = json.loads(h.config.status_path.read_text())
    assert status["pools"]["cpu"]["unconfirmed"] == 1
    h.clock.advance(10 * 60)  # never appeared: Skaha did not create it
    h.update()
    assert len(h.sk.creates) == 2 and len(h.live("cpu")) == 1


def test_partial_replicas_track_what_started(h: Harness) -> None:
    h.sk.plan = [OK, (500, "quota")]
    h.ask("cpu", 2)
    h.update()
    assert len(h.live("cpu")) == 1
    assert set(h.scaler.workers) == {r["id"] for r in h.live("cpu")}
    assert h.pool_state("cpu").launch_errors_total == 1
    h.clock.advance(3600)
    h.update()
    assert len(h.live("cpu")) == 2


def test_partial_replica_timeout_that_created_is_adopted_not_duplicated(h: Harness) -> None:
    h.sk.plan = [OK, TIMEOUT_CREATED]
    h.ask("cpu", 2)
    h.update()
    assert len(h.live("cpu")) == 2
    assert set(h.scaler.workers) == {r["id"] for r in h.live("cpu")}
    assert h.pool_state("cpu").launch_errors_total == 0  # not counted as refused
    h.clock.advance(3600)
    h.update(3)
    assert len(h.live("cpu")) == 2
    assert len(h.sk.creates) == 1


# --- failed / vanished nodes ----------------------------------------------------------


def test_failed_worker_is_recorded_deleted_and_replaced(h: Harness) -> None:
    h.ask("cpu", 1)
    h.update()
    (row,) = h.live("cpu")
    h.sk.set_status(row["id"], "Failed", statusMessage="OOMKilled")
    h.update()
    st = h.pool_state("cpu")
    assert st.failed_total == 1 and st.oom_kills == 1
    assert row["id"] in h.sk.destroyed
    h.update()
    assert h.live("cpu") == []  # a short backoff first
    h.clock.advance(21)
    h.update()
    assert len(h.live("cpu")) == 1


def test_workers_that_keep_failing_back_off(h: Harness) -> None:
    """A crash-looping pool (bad image, wrong token) must not relaunch every update."""
    h.ask("cpu", 1)
    for _ in range(6):
        h.update()
        for row in h.live("cpu"):
            h.sk.set_status(row["id"], "Failed", statusMessage="InvalidAuthToken")
        h.clock.advance(10)
    assert len(h.sk.creates) <= 3, len(h.sk.creates)
    st = h.pool_state("cpu")
    assert st.backoff_until > h.clock()
    # Each failure doubles the hold.
    delays = []
    for _ in range(3):
        h.clock.t = st.backoff_until + 1
        h.update()
        (row,) = h.live("cpu")
        h.sk.set_status(row["id"], "Failed", statusMessage="InvalidAuthToken")
        h.update()
        delays.append(round(st.backoff_until - h.clock()))
    assert delays[1] == 2 * delays[0] and delays[2] == 2 * delays[1]
    # A worker that stays up ends the streak.
    h.clock.t = st.backoff_until + 1
    h.update()
    (row,) = h.live("cpu")
    h.join(row["id"])
    h.update()
    h.clock.advance(150)
    h.update()
    assert st.failed_streak == 0


def test_vanished_worker_is_dropped_and_replaced(h: Harness) -> None:
    h.ask("cpu", 1)
    h.update()
    (row,) = h.live("cpu")
    ip = h.join(row["id"])
    h.update()
    del h.sk.sessions[row["id"]]
    h.update(2)
    assert row["id"] not in h.scaler.workers
    assert ip not in h.lm.static_resources_by_ip
    assert len(h.live("cpu")) == 1


def test_a_delete_skaha_did_not_confirm_is_retried(h: Harness) -> None:
    """An idle worker whose delete got a 5xx must not keep running unseen for 10 min."""
    h.ask("cpu", 1)
    h.update()
    (row,) = h.live("cpu")
    h.join(row["id"])
    h.update()
    h.demand = []
    h.idle[row["id"]] = 10 * 60
    h.sk.destroy_fails = 1
    h.update()
    assert row["id"] in h.sk.sessions  # the first delete failed
    h.update()
    assert row["id"] not in h.sk.sessions
    assert row["id"] in h.sk.destroyed
    assert len(h.sk.creates) == 1


# --- scale down -------------------------------------------------------------------------


def test_idle_workers_are_terminated(h: Harness) -> None:
    h.ask("cpu", 2)
    h.update()
    for row in h.live("cpu"):
        h.join(row["id"])
    h.update()
    h.demand = []
    for sid in list(h.joined):
        h.idle[sid] = 10 * 60
    h.update(2)
    assert h.live("cpu") == []
    assert set(h.joined) <= set(h.sk.destroyed)
    assert h.scaler.workers == {}


def test_min_workers_are_kept_when_idle(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pools = {"cpu": NodePool("cpu", min_workers=1, max_workers=3)}
    h = Harness(monkeypatch, home, pools=pools)
    h.update()
    assert len(h.live("cpu")) == 1
    for row in h.live("cpu"):
        h.join(row["id"])
        h.idle[row["id"]] = 3600
    h.update(3)
    assert len(h.live("cpu")) == 1
    assert len(h.sk.creates) == 1


# --- restart ------------------------------------------------------------------------------


def test_manager_restart_adopts_existing_workers(h: Harness) -> None:
    h.ask("cpu", 2)
    h.update()
    for row in h.live("cpu"):
        h.join(row["id"])
    h.update()
    before = {r["id"] for r in h.live("cpu")}
    h.sk.plan = [(500, "nope")]
    h.update()
    backoff = h.pool_state("cpu").backoff_until
    h.start()  # new monitor process, same /arc state
    h.update(3)
    assert {r["id"] for r in h.live("cpu")} == before
    assert len(h.sk.creates) == 1
    assert set(h.scaler.workers) == before
    assert all(w.ip for w in h.scaler.workers.values())
    assert h.pool_state("cpu").backoff_until == backoff


def test_workers_lost_with_a_restarted_manager_do_not_hold_new_launches(h: Harness) -> None:
    """Old workers exit when their head goes away; that is not a crash loop."""
    h.ask("cpu", 3)
    for _ in range(2):
        h.update()
        for row in h.live("cpu"):
            if row["status"] == "Pending":
                h.join(row["id"])
    h.update()
    assert len(h.joined) == 3
    h.clock.advance(3600)
    old = [r["id"] for r in h.live("cpu")]
    h.start()
    h.update()
    for sid in old:
        h.sk.set_status(sid, "Failed", statusMessage="GCS unreachable")
        h.joined.pop(sid)
    h.update(2)
    st = h.pool_state("cpu")
    assert st.failed_total == 3 and st.failed_streak == 0
    assert st.backoff_until <= h.clock()
    assert len(h.live("cpu")) >= 2  # replacements launched right away


def test_restart_with_pending_workers_does_not_launch_more(h: Harness) -> None:
    h.ask("cpu", 2)
    h.update()
    h.start()
    h.update(3)
    assert len(h.live("cpu")) == 2
    assert len(h.sk.creates) == 1


def test_list_failure_blocks_scaling(h: Harness) -> None:
    h.ask("cpu", 1)
    h.update()
    h.sk.list_fails = True
    h.ask("cpu", 3)
    h.update(2)
    assert len(h.sk.creates) == 1
    assert "503" in (h.scaler.list_error or "")
    h.sk.list_fails = False
    h.update()
    assert len(h.sk.creates) == 2


# --- v2 ----------------------------------------------------------------------------------


def test_v2_adapter_launch_and_terminate(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from ray.autoscaler.v2.instance_manager.config import FileConfigReader
    from ray.autoscaler.v2.instance_manager.node_provider import NodeProviderAdapter

    h = Harness(monkeypatch, home, autoscaler_version=2)
    assert h.provider.v2
    adapter = NodeProviderAdapter(h.provider, FileConfigReader(str(h.config.yaml_path)))
    adapter.launch({"cpu": 2}, request_id="req-1")
    deadline = time.time() + 10
    while time.time() < deadline and len(h.live("cpu")) < 2:
        time.sleep(0.05)
    time.sleep(0.2)
    assert adapter.poll_errors() == []
    instances = adapter.get_non_terminated()
    workers = {k: v for k, v in instances.items() if k != autoscaler_mod.HEAD_NODE_ID}
    assert len(workers) == 2
    assert {w.request_id for w in workers.values()} == {"req-1"}
    assert {w.node_type for w in workers.values()} == {"cpu"}
    victim = next(iter(workers))
    adapter.terminate([victim], request_id="req-2")
    deadline = time.time() + 10
    while time.time() < deadline and victim not in h.sk.destroyed:
        time.sleep(0.05)
    assert victim in h.sk.destroyed
    assert victim not in adapter.get_non_terminated()


# --- pool edits on a running manager (`cluster start --pool ...` again) -------------


def _edit_pools(h: Harness, pools: dict[str, NodePool]) -> None:
    """What `cluster start` does to a running cluster: rewrite cluster.json + YAML."""
    h.config = ClusterConfig.from_dict({**h.config.to_dict(), "pools": {}})
    h.config.pools = pools
    save_cluster_config(h.config)


def test_v1_pool_edits_apply_without_a_restart(h: Harness) -> None:
    h.ask("cpu", 1)
    h.update()
    (old,) = h.live("cpu")
    h.join(old["id"])
    h.update()
    # A new pool, a lower cpu ceiling, and mem-xl removed.
    _edit_pools(
        h,
        {
            "cpu": NodePool("cpu", cores=2, ram_gb=8, max_workers=1, max_pending=2),
            "big": NodePool("big", cores=16, ram_gb=32, max_workers=2, max_pending=2),
        },
    )
    h.demand = [{"CPU": 2, "pool_cpu": 1}] * 3 + [{"CPU": 16, "pool_big": 1}]
    h.update(2)
    assert len(h.live("cpu")) == 1  # new max_workers=1
    (big,) = h.live("big")
    create = h.sk.creates[-1]
    assert create["name"].startswith("ray-as-c1-big-s0-") and create["replicas"] == 1
    assert create["env"]["RAY_WORKER_CPUS"] == "16"
    assert "big" in h.auto.available_node_types


def test_v1_removed_pool_workers_are_deleted(h: Harness) -> None:
    h.ask("mem-xl", 1)
    h.update()
    (row,) = h.live("mem-xl")
    _edit_pools(h, {"cpu": _pools()["cpu"]})
    h.demand = []
    h.update()
    assert row["id"] in h.sk.destroyed
    assert h.live("mem-xl") == []


def test_v2_pool_edits_apply_without_a_restart(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Autoscaler v2 refreshes its config reader every reconcile; launches use it."""
    from ray.autoscaler.v2.instance_manager.config import FileConfigReader
    from ray.autoscaler.v2.instance_manager.node_provider import NodeProviderAdapter

    h = Harness(monkeypatch, home, autoscaler_version=2)
    reader = FileConfigReader(str(h.config.yaml_path), skip_content_hash=True)
    adapter = NodeProviderAdapter(h.provider, reader)
    _edit_pools(
        h,
        {
            "cpu": NodePool("cpu", max_workers=4),
            "big": NodePool("big", cores=16, ram_gb=32, max_workers=2),
        },
    )
    reader.refresh_cached_autoscaling_config()  # v2 Autoscaler.update_autoscaling_state
    config = reader.get_cached_autoscaling_config()
    assert "big" in config.get_node_type_configs()
    assert config.get_node_type_configs()["big"].max_worker_nodes == 2
    adapter.launch({"big": 1}, request_id="req-big")
    deadline = time.time() + 10
    while time.time() < deadline and not h.live("big"):
        time.sleep(0.05)
    time.sleep(0.2)
    assert adapter.poll_errors() == []
    (row,) = h.live("big")
    assert h.sk.creates[-1]["env"]["RAY_WORKER_CPUS"] == "16"

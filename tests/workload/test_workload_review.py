"""Regression tests for the December review of canfar_workload."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

runner = CliRunner()

_MANIFEST = """\
name: job
image: images.canfar.net/astroai/improc:26.12
cmd: bash
args: /arc/x/run.sh {unit}
units: [u0, u1]
"""


def _manifest(tmp_path: Path) -> Path:
    path = tmp_path / "job.yaml"
    path.write_text(_MANIFEST, encoding="utf-8")
    return path


@pytest.mark.parametrize("verb", ["run", "cancel"])
def test_root_dry_run_reaches_fanout(
    verb: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`canfar lab --dry-run fanout run|cancel` launches and deletes nothing."""
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    manifest = _manifest(tmp_path)
    with (
        patch("canfar_workload.canfar_ops.CanfarOps") as ops,
        patch("canfar_workload.fanout.Fanout") as fanout,
    ):
        result = runner.invoke(app, ["--dry-run", "fanout", verb, str(manifest)])
    assert result.exit_code == 0, result.output
    ops.assert_not_called()
    fanout.assert_not_called()
    assert not (tmp_path / ".canfar/lab/fanout/job/CANCEL").exists()


def test_root_json_reaches_fanout_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["--json", "fanout", "status", str(_manifest(tmp_path))])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["meta"] == {}


@pytest.mark.parametrize("cluster_id", ["mgr-u4n3gbxq", "local", "Default_1"])
def test_legacy_write_config_loads_in_the_provider(
    cluster_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ray-head-start.sh passes RAY_CLUSTER_ID, which is mgr-<session> without a config.

    The provider validates the inline config; a name it rejects stopped Ray's
    autoscaler from starting at all.
    """
    from unittest.mock import MagicMock

    from canfar_workload.autoscaler import PoolScaler, _load_config_from, write_autoscaling_config

    monkeypatch.setenv("HOME", str(tmp_path))
    path = write_autoscaling_config(
        path=tmp_path / "autoscaling.yaml",
        cluster_name=cluster_id,
        worker_count=0,
        max_workers=4,
    )
    doc = json.loads(path.read_text(encoding="utf-8").split("\n", 1)[1])
    name = doc["cluster_name"]
    scaler = PoolScaler(name, _load_config_from(doc["provider"]["config"], name), ops=MagicMock())
    assert scaler.config.name == name
    assert set(scaler.config.pools) == {"cpu"}


class _StuckManagerOps:
    """Skaha that will not delete the running manager (a 5xx, a hiccup)."""

    def __init__(self) -> None:
        self.created: list[dict] = []
        self.destroyed: list[str] = []

    def find_manager(self):
        return {"id": "old", "name": "raymgr", "status": "Running"}

    def destroy(self, session_id: str) -> bool:
        self.destroyed.append(session_id)
        return session_id != "old"

    def session_status(self, session_id: str) -> str:
        return "Running"

    def list_headless_sessions(self, **kwargs):
        return []

    def create_headless(self, **kwargs):
        self.created.append(kwargs)
        return []

    def create_contributed(self, **kwargs):
        self.created.append(kwargs)


def test_start_launches_no_second_manager_when_the_old_one_survives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two managers would run two autoscalers over the same ray-as-* workers."""
    from canfar_workload.cli import cluster_start_payload
    from canfar_workload.cluster_config import load_cluster_config

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _StuckManagerOps()
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr("canfar_workload.cli._running_jobs", lambda address: [])
    # If it did go on, the wait for the new manager must not hang the test.
    monkeypatch.setattr(
        "canfar_workload.cli._cluster_start_wait", lambda **kw: {"created_manager": True}
    )
    with pytest.raises(RuntimeError, match="old"):
        cluster_start_payload()  # no cluster.json yet: the old manager must go
    assert ops.created == []
    assert load_cluster_config() is None  # nothing changed


def test_find_manager_needs_the_manager_image() -> None:
    """A session that only shares a manager name is someone else's work."""
    from canfar_workload.canfar_ops import CanfarOps

    rows = [
        {
            "id": "s1",
            "name": "astroai-compute",
            "status": "Running",
            "image": "images.canfar.net/astroai/studio:26.12",
        },
        {
            "id": "s2",
            "name": "ray-manager",
            "status": "Running",
            "image": "images.canfar.net/skaha/notebook:latest",
        },
    ]
    ops = CanfarOps()
    with patch.object(CanfarOps, "list_sessions", return_value=rows):
        assert ops.find_manager() is None
    rows.append(
        {
            "id": "m1",
            "name": "raymgr",
            "status": "Pending",
            "image": "images.canfar.net/astroai/ray-manager:26.12",
        }
    )
    with patch.object(CanfarOps, "list_sessions", return_value=rows):
        assert ops.find_manager()["id"] == "m1"
    # A row without an image (older Skaha) still matches by the names we use.
    with patch.object(
        CanfarOps,
        "list_sessions",
        return_value=[{"id": "m2", "name": "raymgr", "status": "Running"}],
    ):
        assert ops.find_manager()["id"] == "m2"


def _client_raising(exc: BaseException) -> type:
    class _Client:
        def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
            raise exc

    return _Client


def test_executor_keeps_why_the_cluster_could_not_be_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from canfar_workload import executor

    monkeypatch.setattr(
        executor,
        "_job_submission_client_class",
        lambda: _client_raising(RuntimeError("HTTP 502 Bad Gateway from the ingress")),
    )
    with pytest.raises(ConnectionError) as info:
        executor.RayExecutor(address="http://10.0.0.5:8265")
    assert "502 Bad Gateway" in str(info.value)


def test_executor_says_there_is_no_token_when_there_is_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ray 2.61 refuses to build a Jobs client without a token: say that, not "refused"."""
    from canfar_workload import executor
    from canfar_workload.ray_auth import RayAuthError

    class AuthenticationError(ConnectionError):
        pass

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("RAY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("RAY_AUTH_TOKEN_PATH", raising=False)
    monkeypatch.delenv("CANFAR_TOKEN", raising=False)
    monkeypatch.setattr(
        executor,
        "_job_submission_client_class",
        lambda: _client_raising(AuthenticationError("Token authentication is enabled")),
    )
    with pytest.raises(RayAuthError) as info:
        executor.RayExecutor(address="http://10.0.0.5:8265")
    text = str(info.value)
    assert "no Ray token" in text and "refused" not in text
    assert str(tmp_path / ".ray" / "auth_token") in text


@pytest.mark.parametrize("ray_token", [None, "ray-secret"])
def test_head_dashboard_never_gets_the_canfar_token(
    ray_token: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The head's dashboard is plain HTTP: only the Ray token may go there."""
    import httpx

    from canfar_workload import ray_cluster

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CANFAR_TOKEN", "platform-secret")
    monkeypatch.delenv("RAY_AUTH_TOKEN_PATH", raising=False)
    if ray_token:
        monkeypatch.setenv("RAY_AUTH_TOKEN", ray_token)
    else:
        monkeypatch.delenv("RAY_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("RAY_DASHBOARD_LOCAL_URL", "http://10.0.0.5:8265")
    sent: list[dict[str, str]] = []

    def fake_get(url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        sent.append(dict(headers))
        return httpx.Response(200, json={"ok": 1}, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", fake_get)
    ray_cluster.dashboard_get("/api/version")
    assert "platform-secret" not in json.dumps(sent)
    if ray_token:
        assert sent[0]["Authorization"] == f"Bearer {ray_token}"


def test_mcp_cluster_start_takes_every_cli_option(monkeypatch: pytest.MonkeyPatch) -> None:
    """The MCP tool and `cluster start` share cluster_start_payload: no option may drift."""
    import inspect

    from canfar_workload import mcp
    from canfar_workload.cli import cluster_start_payload

    tool = next(t for t in mcp.TOOLS if t["name"] == "cluster_start")
    params = set(inspect.signature(cluster_start_payload).parameters) - {"progress"}
    assert params <= set(tool["inputSchema"]["properties"]), params - set(
        tool["inputSchema"]["properties"]
    )
    seen: dict = {}
    monkeypatch.setattr(mcp, "cluster_start_payload", lambda **kw: seen.update(kw) or {})
    mcp._tool_cluster_start({"gcs_reconnect_timeout_s": 120})
    assert seen["gcs_reconnect_timeout_s"] == 120


def test_mcp_has_a_tool_for_every_jobs_verb() -> None:
    from canfar_workload import mcp
    from canfar_workload.cli import jobs_app

    # `jobs stop` is the MCP tool job_cancel.
    verbs = {"cancel" if c.name == "stop" else c.name for c in jobs_app.registered_commands}
    tools = {t["name"] for t in mcp.TOOLS}
    assert {f"job_{v}" for v in verbs} <= tools, {f"job_{v}" for v in verbs} - tools


@pytest.mark.parametrize("argv", [["cluster", "stop", "-y"], ["cluster", "start"]])
def test_busy_control_lock_is_a_clean_error(
    argv: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another session's start/stop holds the lock: say so, no traceback."""
    import time

    from canfar_workload import cli

    monkeypatch.setenv("HOME", str(tmp_path))
    lock = tmp_path / ".canfar/lab/ray/control.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(f"other-pod 4242 {time.time()}\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_CLUSTER_LOCK_TIMEOUT", 0)
    result = runner.invoke(cli.app, argv)
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit), result.exception
    assert "Another cluster start/stop is in progress" in result.output
    assert str(lock) in result.output
    assert lock.exists()  # someone else's fresh lock is left alone


def test_worker_sweep_deletes_only_autoscaler_worker_names() -> None:
    """`cluster stop` sweeps every ray-as-* session: only the names the provider makes."""
    from unittest.mock import MagicMock

    from canfar_workload.autoscaler import destroy_autoscaler_workers

    rows = [
        {"id": "w1", "name": "ray-as-default-cpu-s0-1764710000000", "status": "Running"},
        {"id": "w2", "name": "ray-as-default-cpu-io-s1-1764710000000-r2-3", "status": "Pending"},
        {"id": "w3", "name": "ray-as-mgr-u4n3gbxq-cpu-s0-1764710000000-2", "status": "Failed"},
        {"id": "u1", "name": "ray-as-notes", "status": "Running"},
        {"id": "u2", "name": "ray-as-default-scratchpad", "status": "Running"},
    ]
    ops = MagicMock()
    ops.list_headless_sessions.return_value = rows
    ops.destroy.return_value = True
    assert destroy_autoscaler_workers(ops) == ["w1", "w2", "w3"]
    ops.destroy.reset_mock()
    assert destroy_autoscaler_workers(ops, cluster_name="default") == ["w1", "w2"]


def test_wait_timeout_reports_the_jobs_real_status(monkeypatch: pytest.MonkeyPatch) -> None:
    """`run --timeout` ends the wait, not the job: say it is still running."""
    from canfar_workload import cli
    from canfar_workload.executor import RayExecutor
    from canfar_workload.models import RunStatus

    class _Client:
        def get_job_status(self, run_id: str) -> str:
            return "RUNNING"

        def get_job_logs(self, run_id: str) -> str:
            return "half way\n"

    ex = RayExecutor(client=_Client())
    status, logs = ex.wait("r1", timeout=0, poll_interval=0)
    assert status is RunStatus.RUNNING and logs == "half way\n"

    monkeypatch.setattr(cli, "RayExecutor", lambda address=None: ex)
    result = runner.invoke(cli.app, ["wait", "r1", "--timeout", "0"])
    assert result.exit_code == 1
    assert "status: running" in result.output
    assert "r1 keeps running" in result.output


def test_start_wait_timeout_is_seconds_not_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each poll asks Skaha (seconds each): `--timeout 60` must mean about 60 s."""
    from canfar_workload import cli
    from canfar_workload.cluster_config import ClusterConfig

    now = [1000.0]

    def slow_resolve(*_a: object, **_k: object) -> str:
        now[0] += 5.0  # canfar ps + auth check on a busy Skaha
        return ""

    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    monkeypatch.setattr("canfar_workload.dashboard.resolve_dashboard_url", slow_resolve)
    monkeypatch.setattr(cli, "_manager_gone", lambda: False)
    start = now[0]
    with pytest.raises(RuntimeError, match="did not get an address within 60s"):
        cli._cluster_start_wait(
            address=None,
            timeout=60,
            config=ClusterConfig(),
            created_manager=True,
            replaced_manager=False,
            existing_manager=False,
            live_changes=[],
            manager_changes=[],
        )
    assert now[0] - start <= 65, now[0] - start


class _InFlightCreateOps:
    """Skaha where the autoscaler sent a worker create just before its manager
    was deleted: the session shows up only seconds after the manager is gone."""

    _OTHERS = [  # the user's other headless work, which stop must never touch
        {"id": "cf-1", "name": "cfhtcast-0042", "status": "Running"},
        {"id": "x-1", "name": "ray-as-notes", "status": "Running"},
    ]

    def __init__(self, clock: Any, delay_s: float = 12.0) -> None:
        self.clock = clock
        self.delay_s = delay_s
        self.manager_alive = True
        self.workers = {"as-1": "ray-as-default-cpu-s0-1764710000000"}
        self.create_lands_at: float | None = None
        self.destroyed: list[str] = []

    def find_manager(self):
        if not self.manager_alive:
            return None
        return {"id": "mgr-1", "name": "raymgr", "status": "Running"}

    def list_headless_sessions(self, **kwargs):
        if self.create_lands_at is not None and self.clock.now >= self.create_lands_at:
            self.workers["as-late"] = "ray-as-default-cpu-s0-1764710000009"
            self.create_lands_at = None
        rows = [{"id": k, "name": v, "status": "Pending"} for k, v in self.workers.items()]
        prefix = kwargs.get("name_prefix") or ""
        return rows + [r for r in self._OTHERS if r["name"].startswith(prefix)]

    def destroy(self, session_id: str) -> bool:
        self.destroyed.append(session_id)
        if session_id == "mgr-1":
            self.manager_alive = False
            self.create_lands_at = self.clock.now + self.delay_s
            return True
        self.workers.pop(session_id, None)
        return True

    def session_failure_detail(self, session_id: str):
        return None


def test_stop_leaves_no_worker_from_a_create_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _instant_teardown_sweeps: Any
) -> None:
    """`cluster stop` deletes the manager, never calls its stop API, and sweeps
    until a create the autoscaler had in flight has landed and been deleted."""
    from canfar_workload.cli import cluster_stop_payload

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _InFlightCreateOps(_instant_teardown_sweeps)
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)

    def _no_manager_api(*args, **kwargs):
        raise AssertionError("cluster stop must not call the manager's stop API")

    monkeypatch.setattr("canfar_workload.cli._manager_client", _no_manager_api)

    result = cluster_stop_payload()
    assert result["destroyed_manager"] is True
    assert ops.destroyed[0] == "mgr-1"
    _instant_teardown_sweeps.sleep(60)  # the in-flight create has landed by now
    ops.list_headless_sessions()
    assert ops.workers == {}, ops.workers
    assert sorted(result["destroyed_autoscaler_workers"]) == ["as-1", "as-late"]
    assert "cf-1" not in ops.destroyed and "x-1" not in ops.destroyed


def test_start_replacement_leaves_no_worker_from_a_create_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _instant_teardown_sweeps: Any
) -> None:
    """Replacing a manager sweeps the old workers the same way `cluster stop` does."""
    from canfar_workload.cli import cluster_start_payload

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _InFlightCreateOps(_instant_teardown_sweeps)
    ops.create_contributed = lambda **kwargs: None  # type: ignore[attr-defined]
    ops.create_headless = lambda **kwargs: []  # type: ignore[attr-defined]
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    monkeypatch.setattr("canfar_workload.cli._running_jobs", lambda address: [])
    monkeypatch.setattr("canfar_workload.dashboard.clear_persisted_connect_urls", lambda: 0)
    monkeypatch.setattr(
        "canfar_workload.cli._cluster_start_wait", lambda **kw: {"created_manager": True}
    )
    cluster_start_payload()  # no cluster.json: the older manager is replaced
    _instant_teardown_sweeps.sleep(60)  # the in-flight create has landed by now
    ops.list_headless_sessions()
    assert ops.workers == {}, ops.workers
    assert "cf-1" not in ops.destroyed and "x-1" not in ops.destroyed


def test_stop_with_a_manager_that_lingers_is_bounded_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _instant_teardown_sweeps: Any
) -> None:
    from canfar_workload.cli import cluster_stop_payload

    monkeypatch.setenv("HOME", str(tmp_path))
    ops = _InFlightCreateOps(_instant_teardown_sweeps)
    ops.find_manager = lambda: {"id": "mgr-1", "name": "raymgr", "status": "Running"}  # type: ignore[method-assign]
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    result = cluster_stop_payload()
    assert result["destroyed_manager"] is True
    assert result["stopped_cluster"] is False
    assert "still up" in (result["error"] or "")
    assert "as-1" in ops.destroyed


def test_stop_deletes_an_older_managers_tracked_fixed_workers_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _instant_teardown_sweeps: Any
) -> None:
    """Fixed ``ray-w-*`` workers go by the exact IDs the old manager tracked."""
    from canfar_workload.cli import cluster_stop_payload
    from canfar_workload.state_store import ClusterState, StateStore, WorkerRecord

    monkeypatch.setenv("HOME", str(tmp_path))
    store = StateStore("mgr-mgr-1")  # no cluster.json: RAY_CLUSTER_ID is mgr-<session>
    store.ensure_dir()
    store.save(
        ClusterState(
            cluster_id="mgr-mgr-1",
            manager_ip="10.0.0.1",
            ray_address="10.0.0.1:6379",
            phase="Running",
            workers=[WorkerRecord(session_id="w-1", name="ray-w-mgr-mgr-1-1", phase="Running")],
        )
    )
    ops = _InFlightCreateOps(_instant_teardown_sweeps)
    ops.session_logs = lambda sid: ""  # type: ignore[attr-defined]
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    result = cluster_stop_payload()
    assert result["destroyed_fixed_workers"] == ["w-1"]
    assert "cf-1" not in ops.destroyed
    state = store.load()
    assert state is not None and state.phase == "Stopped"
    assert {w.phase for w in state.workers} == {"Stopped"}


def _cluster_json_with_newer_keys(home: Path) -> Path:
    """A cluster.json written by a newer canfar-lab: keys this one does not know."""
    from canfar_workload.cluster_config import ClusterConfig, save_cluster_config

    config = ClusterConfig(name="mine")
    save_cluster_config(config)
    data = json.loads(config.config_path.read_text(encoding="utf-8"))
    data["spot_policy"] = "cheapest"
    data["pools"]["cpu"]["preemptible"] = True
    config.config_path.write_text(json.dumps(data), encoding="utf-8")
    return config.config_path


def test_cluster_json_from_a_newer_cli_loads_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from canfar_workload import cluster_config
    from canfar_workload.cluster_config import load_cluster_config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(cluster_config, "_warned_unknown", set())
    _cluster_json_with_newer_keys(tmp_path)
    with caplog.at_level("WARNING", logger="canfar_workload.cluster_config"):
        config = load_cluster_config()
    assert config is not None and config.name == "mine"
    assert "cpu" in config.pools
    assert "spot_policy" in caplog.text and "preemptible" in caplog.text


def test_user_written_pools_and_cli_input_stay_strict(tmp_path: Path) -> None:
    from canfar_workload.cluster_config import ClusterConfig, load_pools_file
    from canfar_workload.pools import parse_pool_spec

    with pytest.raises(ValueError, match="unknown keys"):
        ClusterConfig.from_dict({"name": "x", "spot_policy": "cheapest"})
    pools = tmp_path / "pools.yaml"
    pools.write_text("pools:\n  cpu:\n    cores: 2\n    preemptible: true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="preemptible"):
        load_pools_file(pools)
    with pytest.raises(ValueError, match="preemptible"):
        parse_pool_spec("cpu:preemptible=1")


def test_manager_env_reads_a_cluster_json_with_newer_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older manager image must still boot from a newer CLI's cluster.json."""
    from canfar_workload.cli import app as workload_app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_VERSION_EXPECTED", "2.60.1")
    path = _cluster_json_with_newer_keys(tmp_path)
    result = runner.invoke(workload_app, ["autoscaler", "manager-env"])
    assert result.exit_code == 0, result.output
    assert "RAY_CLUSTER_ID=mine" in result.stdout
    assert "spot_policy" in path.read_text(encoding="utf-8")  # left for the newer CLI


def test_provider_loads_a_cluster_json_with_newer_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_workload.autoscaler import _load_config_from

    monkeypatch.setenv("HOME", str(tmp_path))
    path = _cluster_json_with_newer_keys(tmp_path)
    inline = json.loads(path.read_text(encoding="utf-8"))
    assert _load_config_from({"cluster_config_path": str(path)}, "mine")().name == "mine"
    assert _load_config_from({"cluster": inline}, "mine")().name == "mine"


class _ListingFails:
    """CANFAR ops whose `canfar ps` fails (a Skaha 5xx, a network blip)."""

    def auth_status(self):
        from types import SimpleNamespace

        return SimpleNamespace(authenticated=True)

    def find_manager(self):
        raise RuntimeError("HTTP 503 from skaha")


@pytest.mark.parametrize("mode", ["contributed", "headless"])
def test_a_failed_listing_does_not_forget_a_live_cluster(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """One failed `canfar ps` is "unknown", not "no manager": keep what is
    persisted and use it, instead of clearing it and reporting no cluster."""
    from canfar_workload import dashboard
    from canfar_workload.cluster_config import ClusterConfig, save_cluster_config

    monkeypatch.setenv("HOME", str(tmp_path))
    for var in ("CANFAR_RAY_JOBS_ADDRESS", "ASTROAI_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", _ListingFails)
    monkeypatch.setattr(dashboard, "_probe_manager_url", lambda _url: False)  # pod unreachable
    config = ClusterConfig(mode=mode)
    save_cluster_config(config)
    if mode == "contributed":
        dashboard.persist_connect_url("mgr-m1", "https://canfar.net/session/contrib/m1")
        expected = "https://canfar.net/session/contrib/m1/dashboard"
    else:
        (config.dir / "head.json").write_text(
            json.dumps({"mode": "headless", "ip": "10.4.4.4", "session_id": "m1"})
        )
        expected = "http://10.4.4.4:8265"

    assert dashboard._live_manager_lookup() == (None, None, None)
    assert dashboard._live_manager_connect() == (None, False, None)
    assert dashboard.resolve_dashboard_url() == expected
    if mode == "contributed":
        persisted = dashboard.read_persisted_connect_url() or ""
        assert persisted.rstrip("/") == "https://canfar.net/session/contrib/m1"

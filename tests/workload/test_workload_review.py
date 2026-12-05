"""Regression tests for the December review of canfar_workload."""

from __future__ import annotations

import json
from pathlib import Path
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

    verbs = {c.name for c in jobs_app.registered_commands}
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

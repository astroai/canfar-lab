"""CLI unit tests (no live Ray cluster)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

from typer.testing import CliRunner

from canfar_workload.cli import app
from canfar_workload.models import RunStatus

runner = CliRunner()


class _FakeExecutor:
    def __init__(self, *args, **kwargs) -> None:  # noqa: ANN002, ANN003
        self.kwargs = kwargs

    def submit(self, spec):
        return spec.run_id

    def status(self, run_id):
        return RunStatus.SUCCEEDED

    def logs(self, run_id):
        return f"logs:{run_id}\n"

    def cancel(self, run_id):
        return None

    def wait(self, run_id, **kwargs):
        return RunStatus.SUCCEEDED, f"logs:{run_id}\n"

    def submit_and_wait(self, spec, **kwargs):
        return RunStatus.SUCCEEDED, f"logs:{spec.run_id}\n"

    def list_jobs(self):
        return [
            {
                "submission_id": "job-1",
                "status": "succeeded",
                "entrypoint": "python job.py",
            }
        ]


def test_cli_status_and_list(monkeypatch) -> None:
    monkeypatch.setattr("canfar_workload.cli.RayExecutor", _FakeExecutor)
    result = runner.invoke(app, ["status", "job-1"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "succeeded"

    listed = runner.invoke(app, ["list"])
    assert listed.exit_code == 0
    assert "job-1" in listed.stdout


def test_cli_submit_cmd(monkeypatch) -> None:
    monkeypatch.setattr("canfar_workload.cli.RayExecutor", _FakeExecutor)
    result = runner.invoke(app, ["submit", "--cmd", "python -c 'print(1)'", "--run-id", "x1"])
    assert result.exit_code == 0
    assert result.stdout.strip() == "x1"


def test_cli_run_script(monkeypatch, tmp_path: Path) -> None:
    script = tmp_path / "job.py"
    script.write_text("print('ok')\n", encoding="utf-8")

    def _fake_run_script(path, **kwargs):
        assert Path(path) == script
        assert kwargs["cpus"] == 2
        assert kwargs["memory"] == "2GiB"
        assert kwargs["run_id"] == "run-1"
        assert kwargs["args"] == ["--epochs", "1"]
        assert kwargs["inputs"] == ["vos://in.fits"]
        assert kwargs["expected_outputs"] == ["/arc/projects/g/out"]
        return RunStatus.SUCCEEDED, "ok\n"

    monkeypatch.setattr("canfar_workload.cli.run_script", _fake_run_script)
    monkeypatch.setattr("canfar_workload.replicas_cli.ensure_cluster", lambda a, **k: a)
    result = runner.invoke(
        app,
        [
            "run",
            "--cpus",
            "2",
            "--memory",
            "2GiB",
            "--run-id",
            "run-1",
            "--input",
            "vos://in.fits",
            "--output",
            "/arc/projects/g/out",
            str(script),
            "--epochs",
            "1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "ok" in result.stdout


def _plain(text: str) -> str:
    """Error box text without colours, borders or wrapping."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", text).split())


def test_cli_run_options_go_before_the_script(tmp_path: Path) -> None:
    script = tmp_path / "train.py"
    script.write_text("print(1)\n")
    # The old order would hand --cpus to the script: refused, with the fix.
    result = runner.invoke(app, ["run", str(script), "--cpus", "2"])
    assert result.exit_code == 2
    assert "Put `canfar lab run` options first" in _plain(result.output)
    result = runner.invoke(app, ["run", "--maxfail", "0.1", str(script)])
    assert result.exit_code == 2 and "add -n N" in _plain(result.output)
    result = runner.invoke(app, ["run", "echo", "hi"])
    assert result.exit_code == 2 and "run -n 1 echo hi" in _plain(result.output)


def test_cli_run_passes_arguments_after_double_dash(monkeypatch, tmp_path: Path) -> None:
    script = tmp_path / "train.py"
    script.write_text("print(1)\n")
    seen: dict = {}

    def _fake(*_a, **kw):
        seen.update(kw)
        return RunStatus.SUCCEEDED, ""

    monkeypatch.setattr("canfar_workload.cli.run_script", _fake)
    monkeypatch.setattr("canfar_workload.replicas_cli.ensure_cluster", lambda a, **k: a)
    result = runner.invoke(app, ["run", "-m", "8", str(script), "--", "--cpus", "4"])
    assert result.exit_code == 0, result.output
    assert seen["args"] == ["--cpus", "4"] and seen["memory"] == "8GiB"


def test_cli_submit_stores_input_uris(monkeypatch) -> None:
    seen: dict[str, list[str]] = {}

    class _Capture(_FakeExecutor):
        def submit(self, spec):
            seen["inputs"] = [p.uri for p in spec.inputs]
            seen["outputs"] = [p.uri for p in spec.expected_outputs]
            return spec.run_id

    monkeypatch.setattr("canfar_workload.cli.RayExecutor", _Capture)
    result = runner.invoke(
        app,
        [
            "submit",
            "--cmd",
            "python train.py",
            "--run-id",
            "mosaic-1",
            "--input",
            "vos://in.fits",
            "--output",
            "/arc/projects/g/out",
        ],
    )
    assert result.exit_code == 0
    assert result.stdout.strip() == "mosaic-1"
    assert seen["inputs"] == ["vos://in.fits"]
    assert seen["outputs"] == ["/arc/projects/g/out"]


def test_cli_help_names_cluster_and_run() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    out = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "cluster start" in out
    assert "canfar lab run" in out


def test_cli_help_has_no_legacy_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    out = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "--autoscaling" not in out
    assert "--workers" not in out
    assert "scale" not in out
    assert "ensure" not in out


def test_cluster_help_lists_autoscaling_surface() -> None:
    result = runner.invoke(app, ["cluster", "--help"])
    assert result.exit_code == 0
    out = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
    assert "start" in out
    assert "status" in out
    assert "stop" in out


def test_cluster_start_forwards_autoscaling_options(monkeypatch, tmp_path) -> None:
    captured: dict = {}

    def _fake_payload(**kwargs):
        captured.update(kwargs)
        return {
            "manager_url": "https://m",
            "jobs_address": "https://m/dashboard",
            "cluster_phase": "Running",
            "joined_workers": 0,
            "autoscaling": True,
        }

    monkeypatch.setattr("canfar_workload.cli.cluster_start_payload", _fake_payload)
    result = runner.invoke(
        app,
        ["cluster", "start", "--json", "--min-workers", "1", "--max-workers", "4"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["autoscaling"] is True
    assert "export CANFAR_RAY_JOBS_ADDRESS" not in result.output
    assert captured["min_workers"] == 1
    assert captured["max_workers"] == 4


def test_cli_run_missing_script_is_not_invalid_value(tmp_path: Path) -> None:
    missing = tmp_path / "nope.py"
    result = runner.invoke(app, ["run", str(missing)])
    assert result.exit_code == 1
    combined = result.stdout + result.stderr
    assert "Script not found" in combined
    assert "Invalid value" not in combined


def test_cli_submit_wait_prints_status(monkeypatch) -> None:
    monkeypatch.setattr("canfar_workload.cli.RayExecutor", _FakeExecutor)
    result = runner.invoke(app, ["submit", "--cmd", "python train.py", "--run-id", "w1", "--wait"])
    assert result.exit_code == 0
    assert "w1" in result.stdout
    assert "succeeded" in result.stderr
    assert "logs:w1" in result.stdout


def test_cli_logs_cancel_wait(monkeypatch) -> None:
    monkeypatch.setattr("canfar_workload.cli.RayExecutor", _FakeExecutor)
    logs = runner.invoke(app, ["logs", "job-1"])
    assert logs.exit_code == 0
    assert logs.stdout == "logs:job-1\n"
    stop = runner.invoke(app, ["stop", "job-1"])
    assert stop.exit_code == 0
    assert "stop requested: job-1" in stop.stdout
    assert runner.invoke(app, ["cancel", "job-1"]).exit_code == 0  # the old name
    waited = runner.invoke(app, ["wait", "job-1"])
    assert waited.exit_code == 0
    assert "succeeded" in waited.stderr


def test_hello_example_runs_locally() -> None:
    script = Path(__file__).resolve().parents[2] / "examples" / "workload" / "hello" / "job.py"
    proc = subprocess.run(  # noqa: S603
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "hello from ray" in proc.stdout


def test_cluster_status_shows_pool_errors(monkeypatch) -> None:
    payload = {
        "cluster": {"phase": "Running"},
        "ray_nodes_alive": 1,
        "auth": {"authenticated": True},
        "autoscaler": {
            "pools": {
                "mem-xl": {
                    "shape": "fixed 8c/64G",
                    "running": 0,
                    "pending": 1,
                    "pending_ages_s": [900],
                    "max_workers": 2,
                    "backoff_s": 40,
                    "consecutive_failures": 2,
                    "last_error": "Skaha refused 1 of 1: HTTP 400: Illegal group reference",
                }
            },
            "errors": [],
        },
    }
    monkeypatch.setattr("canfar_workload.cli._cluster_payload_from", lambda address: payload)
    result = runner.invoke(app, ["cluster", "status"])
    assert result.exit_code == 0, result.output
    assert "pool mem-xl" in result.stdout and "oldest 15m" in result.stdout
    assert "Illegal group reference" in result.stdout
    assert "backing off 40s" in result.stdout


def test_cluster_status_falls_back_to_status_file(monkeypatch, tmp_path) -> None:
    from canfar_workload.cluster_config import ClusterConfig, save_cluster_config

    monkeypatch.setenv("HOME", str(tmp_path))
    config = ClusterConfig()
    save_cluster_config(config)
    config.status_path.write_text(json.dumps({"pools": {"cpu": {"last_error": "boom"}}}))
    monkeypatch.setattr("canfar_workload.cli._cluster_payload_from", lambda address: {})
    from canfar_workload.cli import cluster_status_payload

    assert cluster_status_payload()["autoscaler"]["pools"]["cpu"]["last_error"] == "boom"


def test_cluster_pools_command(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["cluster", "pools"])
    assert result.exit_code == 0, result.output
    assert "mem-xl" in result.stdout and "fixed 8c/64G -> flexible 8c/64G" in result.stdout


def test_manager_base_url_for_headless_pod_ip() -> None:
    from canfar_workload.cli import _jobs_url_from_base, _manager_base_url

    assert _manager_base_url("http://10.1.2.3:8265") == "http://10.1.2.3:5000"
    assert _manager_base_url("http://127.0.0.1:8265") == "http://127.0.0.1:5000"
    assert _manager_base_url("https://w/session/contrib/x/dashboard") == (
        "https://w/session/contrib/x"
    )
    assert _jobs_url_from_base("http://10.1.2.3:5000") == "http://10.1.2.3:8265"
    assert _jobs_url_from_base("https://w/session/contrib/x") == (
        "https://w/session/contrib/x/dashboard"
    )


def test_headless_manager_discovered_from_head_record(monkeypatch, tmp_path) -> None:
    from canfar_workload import dashboard
    from canfar_workload.cluster_config import ClusterConfig, save_cluster_config

    monkeypatch.setenv("HOME", str(tmp_path))
    for var in ("CANFAR_RAY_JOBS_ADDRESS", "ASTROAI_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL"):
        monkeypatch.delenv(var, raising=False)
    config = ClusterConfig(mode="headless")
    save_cluster_config(config)
    (config.dir / "head.json").write_text(
        json.dumps(
            {"mode": "headless", "ip": "10.4.4.4", "session_id": "m1", "dashboard_port": 8265}
        )
    )
    monkeypatch.setattr(dashboard, "_live_manager_lookup", lambda: (None, True, "m1"))
    assert dashboard.resolve_dashboard_url() == "http://10.4.4.4:8265"
    monkeypatch.setattr(dashboard, "_live_manager_lookup", lambda: (None, True, "other"))
    assert dashboard.resolve_dashboard_url() is None


def test_autoscaler_manager_env_from_cluster_config(monkeypatch, tmp_path) -> None:
    from canfar_workload.cluster_config import ClusterConfig, save_cluster_config

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_VERSION_EXPECTED", "2.60.1")
    assert runner.invoke(app, ["autoscaler", "manager-env"]).exit_code == 1
    save_cluster_config(ClusterConfig(name="mine"))
    result = runner.invoke(app, ["autoscaler", "manager-env"])
    assert result.exit_code == 0, result.output
    assert "RAY_CLUSTER_ID=mine" in result.stdout
    yaml_text = (tmp_path / ".canfar/lab/ray/clusters/mine/autoscaling.yaml").read_text()
    assert '"ray_version": "2.60.1"' in yaml_text


def test_autoscaler_manager_env_converts_legacy(monkeypatch, tmp_path) -> None:
    from canfar_workload.autoscaler import write_manager_autoscaling_env

    monkeypatch.setenv("HOME", str(tmp_path))
    legacy = write_manager_autoscaling_env(max_workers=2, cores=2, ram_gb=4)
    result = runner.invoke(app, ["autoscaler", "manager-env", "--legacy-env", str(legacy)])
    assert result.exit_code == 0, result.output
    assert "RAY_CLUSTER_ID=default" in result.stdout


def test_cluster_status_happy_path_output(monkeypatch, tmp_path) -> None:
    import time as _time

    from canfar_workload.cluster_config import ClusterConfig, save_cluster_config

    monkeypatch.setenv("HOME", str(tmp_path))
    save_cluster_config(ClusterConfig())
    payload = {
        "cluster": {"phase": "Idle"},
        "ray_nodes_alive": 3,
        "auth": {"authenticated": True},
        "manager_url": "http://10.0.0.5:5000",
        "dashboard_url": "http://10.0.0.5:8265",
        "autoscaler": {
            "pools": {
                "cpu": {
                    "shape": "flexible 2c/8G",
                    "running": 2,
                    "starting": 1,
                    "pending": 1,
                    "unconfirmed": 1,
                    "pending_ages_s": [120],
                    "max_workers": 8,
                    "launched_total": 4,
                    "last_error": "Skaha did not start 1 of 1: timed out",
                    "last_error_at": _time.time() - 300,
                }
            }
        },
    }
    monkeypatch.setattr("canfar_workload.cli._cluster_payload_from", lambda address: payload)
    out = runner.invoke(app, ["cluster", "status"]).stdout
    assert "cluster:      default (headless manager)" in out
    assert "dashboard:    http://10.0.0.5:8265" in out and "CANFAR sessions" in out
    assert "ray nodes:    3 alive" in out
    assert "running 2  starting 1  pending 2 (oldest 2m, 1 unconfirmed)" in out
    assert "last error (5m ago): Skaha did not start" in out
    assert "phase" not in out  # Idle: the fixed-worker phase means nothing here


def test_cluster_status_says_why_nodes_are_unknown(monkeypatch) -> None:
    payload = {
        "ray_nodes_alive": 0,
        "ray_nodes_error": "The Ray cluster at http://127.0.0.1:8265 refused your Ray token",
        "auth": {"authenticated": False, "message": "No CANFAR authentication configured."},
    }
    monkeypatch.setattr("canfar_workload.cli._cluster_payload_from", lambda address: payload)
    out = runner.invoke(app, ["cluster", "status"]).stdout
    assert "ray nodes:    unknown: The Ray cluster" in out and "0 alive" not in out
    assert "canfar login: MISSING on the manager" in out

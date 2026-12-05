import json
from enum import Enum
from types import SimpleNamespace

from canfar_workload import (
    RayExecutor,
    ResourceRequest,
    RunSpec,
    RunStatus,
    resolve_jobs_address,
    run_script,
)


class _JobState(Enum):
    RUNNING = "RUNNING"


class FakeRayClient:
    def __init__(self) -> None:
        self.submission = None
        self.stopped = None

    def submit_job(self, **kwargs):
        self.submission = kwargs
        return kwargs["submission_id"]

    def get_job_status(self, run_id):
        return _JobState.RUNNING

    def stop_job(self, run_id):
        self.stopped = run_id

    def get_job_logs(self, run_id):
        return f"logs:{run_id}"

    def list_jobs(self):
        return [
            SimpleNamespace(
                submission_id="photoz-12",
                job_id="raysubmit_1",
                status=_JobState.RUNNING,
                entrypoint="python train.py",
                start_time=1,
                end_time=None,
                metadata={"astroai_run_id": "photoz-12"},
            )
        ]


def test_resolve_jobs_address_prefers_env(monkeypatch) -> None:
    monkeypatch.delenv("CANFAR_RAY_JOBS_ADDRESS", raising=False)
    monkeypatch.delenv("RAY_DASHBOARD_URL", raising=False)
    monkeypatch.setattr(
        "canfar_workload.dashboard._live_manager_connect",
        lambda: (None, False, None),
    )
    monkeypatch.setattr(
        "canfar_workload.dashboard.read_persisted_connect_url",
        lambda: None,
    )
    assert resolve_jobs_address() == "http://127.0.0.1:8265"
    monkeypatch.setenv("CANFAR_RAY_JOBS_ADDRESS", "http://127.0.0.1:9999")
    assert resolve_jobs_address() == "http://127.0.0.1:9999"
    assert resolve_jobs_address("http://explicit:8265") == "http://explicit:8265"


def test_resolve_jobs_address_discovers_live_manager(monkeypatch) -> None:
    monkeypatch.delenv("CANFAR_RAY_JOBS_ADDRESS", raising=False)
    monkeypatch.delenv("RAY_DASHBOARD_URL", raising=False)
    monkeypatch.setattr(
        "canfar_workload.dashboard._live_manager_connect",
        lambda: ("https://canfar.net/session/contrib/live", True, "live"),
    )
    assert resolve_jobs_address() == "https://canfar.net/session/contrib/live/dashboard"


def test_ray_executor_adapts_run_spec_without_managing_cluster() -> None:
    client = FakeRayClient()
    executor = RayExecutor(client=client)
    spec = RunSpec(
        run_id="photoz-12",
        command=("python", "fit model.py", "--seed", "7"),
        resources=ResourceRequest(
            cpus=4,
            gpus=1,
            memory="8GiB",
            walltime_seconds=3600,
            custom={"node_type": 1},
        ),
        environment={"OMP_NUM_THREADS": "4"},
        working_directory="vos://code/release.zip",
        metadata={"campaign": "deep"},
    )

    assert executor.submit(spec) == spec.run_id
    assert client.submission["entrypoint"] == "python 'fit model.py' --seed 7"
    assert client.submission["entrypoint_num_cpus"] == 4
    assert client.submission["entrypoint_num_gpus"] == 1
    assert client.submission["entrypoint_memory"] == 8 * 1024**3
    assert client.submission["metadata"]["astroai_memory_bytes"] == str(8 * 1024**3)
    assert client.submission["metadata"]["astroai_walltime_seconds"] == "3600"
    assert client.submission["metadata"]["astroai_contract"] == "astroai-workload.v1"
    assert json.loads(client.submission["metadata"]["astroai_resources"])["gpus"] == 1
    assert json.loads(client.submission["metadata"]["astroai_inputs"]) == []
    assert json.loads(client.submission["metadata"]["astroai_expected_outputs"]) == []
    assert client.submission["runtime_env"]["env_vars"] == {"OMP_NUM_THREADS": "4"}
    assert executor.status(spec.run_id) is RunStatus.RUNNING
    assert executor.logs(spec.run_id) == "logs:photoz-12"
    executor.cancel(spec.run_id)
    assert client.stopped == spec.run_id
    jobs = executor.list_jobs()
    assert jobs[0]["submission_id"] == "photoz-12"
    assert jobs[0]["status"] == "running"


def test_ray_executor_omits_entrypoint_memory_when_unset() -> None:
    client = FakeRayClient()
    executor = RayExecutor(client=client)
    spec = RunSpec(run_id="lite", command=("python", "-c", "print(1)"))
    executor.submit(spec)
    assert "entrypoint_memory" not in client.submission


def test_ray_executor_normalizes_terminal_status_variants() -> None:
    client = FakeRayClient()
    executor = RayExecutor(client=client)
    for raw, expected in (("COMPLETED", RunStatus.SUCCEEDED), ("STOPPING", RunStatus.STOPPED)):
        client.get_job_status = lambda _run_id, raw=raw: SimpleNamespace(value=raw)
        assert executor.status("run") is expected


def test_run_script_records_input_output_uris(tmp_path, monkeypatch) -> None:
    script = tmp_path / "job.py"
    script.write_text("print('ok')\n", encoding="utf-8")
    client = FakeRayClient()
    client.get_job_status = lambda _run_id: SimpleNamespace(value="SUCCEEDED")
    orig = RayExecutor
    monkeypatch.setattr(
        "canfar_workload.executor.RayExecutor",
        lambda *args, **kwargs: orig(client=client),
    )
    status, logs = run_script(
        script,
        inputs=["vos://in.fits"],
        expected_outputs=["/arc/projects/g/out"],
        run_id="uri-1",
        timeout=1,
    )
    assert status is RunStatus.SUCCEEDED
    assert "logs:uri-1" in logs
    meta = client.submission["metadata"]
    assert json.loads(meta["astroai_inputs"])[0]["uri"] == "vos://in.fits"
    assert json.loads(meta["astroai_expected_outputs"])[0]["uri"] == "/arc/projects/g/out"
    assert client.submission["submission_id"] == "uri-1"


def _run_in_fake(monkeypatch, client: FakeRayClient) -> None:
    orig = RayExecutor
    monkeypatch.setattr(
        "canfar_workload.executor.RayExecutor", lambda *args, **kwargs: orig(client=client)
    )
    client.get_job_status = lambda _run_id: SimpleNamespace(value="SUCCEEDED")


def test_run_script_from_another_folder_uses_the_uploaded_path(tmp_path, monkeypatch) -> None:
    """`canfar lab run sub/train.py`: Ray uploads sub/ and runs inside it."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "train.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    client = FakeRayClient()
    _run_in_fake(monkeypatch, client)
    run_script("sub/train.py", args=["--epochs", "2"], run_id="r1")
    assert client.submission["entrypoint"] == "python train.py --epochs 2"
    assert client.submission["runtime_env"]["working_dir"] == str(tmp_path / "sub")


def test_run_script_with_cwd_runs_the_script_relative_to_it(tmp_path, monkeypatch) -> None:
    (tmp_path / "proj" / "scripts").mkdir(parents=True)
    (tmp_path / "proj" / "scripts" / "go.py").write_text("print(1)\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    client = FakeRayClient()
    _run_in_fake(monkeypatch, client)
    run_script("proj/scripts/go.py", working_directory="proj", run_id="r2")
    assert client.submission["entrypoint"] == "python scripts/go.py"
    # A script outside --cwd keeps its absolute path (e.g. a shared one on /arc).
    other = tmp_path / "elsewhere.py"
    other.write_text("print(1)\n", encoding="utf-8")
    run_script(str(other), working_directory="proj", run_id="r3")
    assert client.submission["entrypoint"] == f"python {other}"


def test_run_script_reports_progress(tmp_path, monkeypatch) -> None:
    script = tmp_path / "job.py"
    script.write_text("print(1)\n", encoding="utf-8")
    client = FakeRayClient()
    _run_in_fake(monkeypatch, client)
    states = iter(["PENDING", "PENDING", "RUNNING", "SUCCEEDED"])
    client.get_job_status = lambda _run_id: SimpleNamespace(value=next(states))
    monkeypatch.setattr("canfar_workload.executor.time.sleep", lambda _s: None)
    seen: list[str] = []
    run_script(script, run_id="r4", progress=seen.append)
    assert seen[0].startswith("submitted r4")
    assert [s.split(":")[0] for s in seen[1:]] == ["pending", "running", "succeeded"]

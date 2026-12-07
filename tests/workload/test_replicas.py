"""canfar lab run -n: ledger fold, the manifest for Ray, staging, CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canfar_workload.fanout import default_ledger_dir, default_runs_dir, load_manifest
from canfar_workload.replicas_ledger import (
    EventLedger,
    run_command,
    spec_units,
    unit_argv,
    unit_env,
    unit_log,
)
from canfar_workload.replicas_runtime import manifest_spec, replicas_spec, run_name, stage

# -- ledger ---------------------------------------------------------------------------


def _writer(root: Path, name: str) -> EventLedger:
    led = EventLedger(root).load()
    led.open_writer(name)
    return led


def test_fold_merges_writers_and_done_is_final(tmp_path: Path) -> None:
    a, b = _writer(tmp_path, "a"), _writer(tmp_path, "b")
    a.write("u1", "start", a=1)
    b.write("u1", "start", a=1)
    b.write("u1", "done", d=1.5)
    a.write("u1", "fail", x="late failure from a slower replica")
    a.write("u2", "start", a=1)
    a.write("u3", "start", a=1)
    a.write("u3", "failed", x="rc 2")
    led = EventLedger(tmp_path).load(["u1", "u2", "u3", "u4"])
    assert led.units["u1"].status == "done"
    assert led.units["u2"].status == "running"
    assert led.units["u3"].status == "failed"
    assert led.counts() == {"done": 1, "running": 1, "failed": 1, "queued": 1}
    assert led.pending(["u1", "u2", "u3", "u4"]) == ["u2", "u4"]


def test_torn_line_is_read_once_complete(tmp_path: Path) -> None:
    w = _writer(tmp_path, "d")
    w.write("u1", "done")
    path = tmp_path / "events-d.jsonl"
    with path.open("a") as fh:
        fh.write('{"t": 1, "u": "u2", "e": "do')
    led = EventLedger(tmp_path).load()
    assert "u2" not in led.units
    with path.open("a") as fh:
        fh.write('ne"}\n')
    assert led.refresh() == 1
    assert led.units["u2"].status == "done"


def test_snapshot_covers_offsets_and_resumes(tmp_path: Path) -> None:
    w = _writer(tmp_path, "driver")
    for i in range(1000):
        w.write(f"u{i}", "start", a=1, flush=False)
        w.write(f"u{i}", "done", d=0.5, flush=False)
    w.snapshot()
    size = (tmp_path / "events-driver.jsonl").stat().st_size
    snap = json.loads((tmp_path / "snapshot.json").read_text())
    assert snap["offsets"]["events-driver.jsonl"] == size
    w.write("u1000", "failed", x="boom")
    led = EventLedger(tmp_path).load()
    assert led.counts() == {"done": 1000, "failed": 1}
    assert led.requeue_failed() == 1
    again = EventLedger(tmp_path).load()
    assert again.units["u1000"].status == "queued"
    assert again.units["u1000"].attempts == 0


def test_lost_attempt_is_given_back(tmp_path: Path) -> None:
    w = _writer(tmp_path, "driver")
    w.write("u", "start", a=1)
    w.write("u", "lost", a=0, l=1, x="NodeDiedError")
    w.write("u", "start", a=1)
    led = EventLedger(tmp_path).load()
    assert (led.units["u"].attempts, led.units["u"].lost) == (1, 1)


# -- manifest -------------------------------------------------------------------------


def _manifest(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "m.yaml"
    path.write_text(body)
    return path


BASE = "name: demo\nimage: improc\ncmd: bash\nargs: /arc/x/run.sh {unit}\n"


def test_generated_units_and_units_file(tmp_path: Path) -> None:
    m = load_manifest(
        _manifest(tmp_path, BASE + 'units: {count: 3, format: "t{:03d}", start: 5}\n')
    )
    assert [u.id for u in m.units] == ["t005", "t006", "t007"]
    (tmp_path / "ids.txt").write_text("a\n\nb\n")
    m = load_manifest(_manifest(tmp_path, BASE + "units_file: ids.txt\n"), ray=True)
    assert [u.id for u in m.units] == ["a", "b"]


def test_manifest_for_ray_and_for_fanout(tmp_path: Path) -> None:
    no_cmd = "name: demo\nimage: improc\nunits: [a]\n"
    load_manifest(_manifest(tmp_path, no_cmd))  # fanout may use the image's own command
    with pytest.raises(ValueError, match="needs cmd"):
        load_manifest(_manifest(tmp_path, no_cmd), ray=True)
    with pytest.raises(ValueError, match="unknown keys in ray"):
        load_manifest(_manifest(tmp_path, BASE + "units: [a]\nray: {cpus: 2}\n"), ray=True)
    # `$` is a Skaha rule: Ray takes it, fanout (sessions) does not.
    dollar = BASE.replace("{unit}", "$HOME/{unit}") + "units: [a]\n"
    load_manifest(_manifest(tmp_path, dollar), ray=True)
    with pytest.raises(ValueError, match=r"\$"):
        load_manifest(_manifest(tmp_path, dollar))
    # A fanout manifest with a ray: block still runs as sessions.
    load_manifest(_manifest(tmp_path, BASE + "units: [a]\nray: {num_cpus: 2}\n"))


def test_spec_round_trip(tmp_path: Path) -> None:
    body = BASE + 'env: {U: "{unit}"}\nunits: [a, {id: b, args: "-c \'echo b\'"}]\n'
    m = load_manifest(_manifest(tmp_path, body), ray=True)
    spec = manifest_spec(m)
    assert spec["units"][0] == "a"
    assert unit_argv(spec, {"id": "a"}) == ["bash", "/arc/x/run.sh", "a"]
    assert unit_argv(spec, spec["units"][1]) == ["bash", "-c", "echo b"]
    runtime = stage(tmp_path / "led", m)
    assert (runtime / "canfar_workload" / "replicas_ray.py").exists()
    assert json.loads((tmp_path / "led" / "spec.json").read_text())["name"] == "demo"


def test_replicas_and_fanout_ledgers_live_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_ledger_dir("job") == tmp_path / ".canfar/lab/fanout/job"
    assert default_runs_dir("job") == tmp_path / ".canfar/lab/runs/job"


# -- CLI ------------------------------------------------------------------------------


def test_same_manifest_runs_on_fanout_and_array(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    path = _manifest(tmp_path, BASE + "units: [a, b]\n")
    runner = CliRunner()
    result = runner.invoke(app, ["fanout", "run", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "fo-demo-a-a1" in result.output
    result = runner.invoke(app, ["run", "-f", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "a: bash /arc/x/run.sh a" in result.output


def test_replicas_dry_run_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    path = _manifest(tmp_path, BASE + "units: {count: 30}\n")
    runner = CliRunner()
    result = runner.invoke(app, ["run", "--manifest", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "30 of 30 to run" in result.output and "... 25 more" in result.output
    led = _writer(default_runs_dir("demo"), "driver")
    led.write("u1", "failed", x="rc 1: nope")
    led.snapshot()
    result = runner.invoke(app, ["--json", "jobs", "status", str(path)])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["counts"]["failed"] == 1
    assert body["failed"]["u1"]["error"] == "rc 1: nope"


# -- replicas: the canfar create batch shape ----------------------------------------------


def test_replicas_spec_gives_batch_env(tmp_path: Path) -> None:
    spec = replicas_spec(["python", "fit.py", "--deep"], 3, name="fit-x", cwd="/arc/p")
    units = spec_units(spec)
    assert [u["id"] for u in units] == ["0", "1", "2"]
    assert unit_argv(spec, units[2]) == ["python", "fit.py", "--deep"]
    env = unit_env(spec, units[2])
    assert env["CANFAR_REPLICA_INDEX"] == "2" and env["CANFAR_REPLICA_COUNT"] == "3"
    assert env["REPLICA_ID"] == "3" and env["REPLICA_COUNT"] == "3"  # the older, 1-based pair
    assert spec["retries"] == 0  # as a batch replica; lost tasks still run again
    with pytest.raises(ValueError, match="at least 1"):
        replicas_spec(["x"], 0, name="x")
    # A manifest's units get no replica variables.
    assert "CANFAR_REPLICA_INDEX" not in unit_env({"units": ["a"]}, {"id": "a"})


def test_run_name_is_stable_per_command() -> None:
    a = run_name(["python", "-u", "/arc/p/fit.py", "x"], 10, "/arc/p")
    assert a.startswith("fit-") and a == run_name(
        ["python", "-u", "/arc/p/fit.py", "x"], 10, "/arc/p"
    )
    assert a != run_name(["python", "-u", "/arc/p/fit.py", "x"], 11, "/arc/p")
    assert run_name(["./reduce.sh"], 1, None).startswith("reduce-")
    assert run_name(["/opt/venv/bin/python3.13", "fit.py"], 1, None).startswith("fit-")
    assert run_name(["sh", "-c", "echo $X > out"], 1, None).startswith("sh-")
    assert run_name(["python3", "-m", "pkg.fit"], 1, None).startswith("pkg-")


def test_run_command_uses_cwd_and_keeps_a_log(tmp_path: Path) -> None:
    log = unit_log(tmp_path / "run", "7")
    out = run_command(["sh", "-c", "pwd; echo $X"], {"X": "hi"}, cwd=str(tmp_path), log=log)
    assert out["rc"] == 0
    assert log.read_text().splitlines() == [str(tmp_path), "hi"]
    # A folder this node does not have: run where we are instead of failing.
    out = run_command(["true"], {}, cwd=str(tmp_path / "missing"))
    assert out["rc"] == 0


def test_replicas_run_replicas_dry_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    result = runner.invoke(app, ["run", "-n", "8", "--dry-run", "python", "fit.py", "--deep", "-v"])
    assert result.exit_code == 0, result.output
    assert "8 of 8 to run" in result.output
    assert (
        "0: python fit.py --deep -v  CANFAR_REPLICA_INDEX=0 CANFAR_REPLICA_COUNT=8" in result.output
    )
    assert f"folder: {tmp_path}" in result.output
    result = runner.invoke(app, ["run", "-n", "2", "--dry-run"])
    assert result.exit_code == 2 and "give the command" in result.output


def test_replicas_status_lists_runs_and_logs_show_a_replica(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    root = default_runs_dir("fit-abc123")
    led = _writer(root, "driver")
    led.meta["total"] = 3
    led.write("0", "done")
    led.write("2", "failed", x="rc 1: boom")
    led.snapshot()
    unit_log(root, "2").parent.mkdir(parents=True, exist_ok=True)
    unit_log(root, "2").write_text("all of replica 2\n")
    runner = CliRunner()
    result = runner.invoke(app, ["jobs"])
    assert result.exit_code == 0, result.output
    assert "fit-abc123" in result.output and "done 1" in result.output
    result = runner.invoke(app, ["jobs", "status", "fit-abc123"])
    assert "rc 1: boom" in result.output
    result = runner.invoke(app, ["jobs", "logs", "fit-abc123", "--replica", "2"])
    assert result.output.endswith("all of replica 2\n")
    result = runner.invoke(app, ["jobs", "logs"])  # the latest run, its first failed replica
    assert "all of replica 2" in result.output


def test_load_only_leaves_out_another_runs_units(tmp_path: Path) -> None:
    led = _writer(tmp_path, "driver")
    for i in range(4):
        led.write(str(i), "start", a=1)
    led.snapshot()
    led.close()
    assert EventLedger(tmp_path).load(["0", "1"]).counts() == {"running": 4}
    assert EventLedger(tmp_path).load(["0", "1"], only=True).counts() == {"running": 2}


def test_clear_cancel_keeps_a_newer_request(tmp_path: Path) -> None:
    import time

    led = EventLedger(tmp_path)
    led.request_cancel()
    led.clear_cancel(before=time.time() - 60)  # asked after that: it stands
    assert led.cancel_requested()
    led.clear_cancel(before=time.time() + 1)
    assert not led.cancel_requested()


def test_dry_run_counts_failed_with_retry_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    led = _writer(tmp_path / "run", "driver")
    for i in range(4):
        led.write(str(i), "done" if i else "failed")
    led.close()
    runner = CliRunner()
    base = ["run", "-n", "4", "--ledger", str(tmp_path / "run"), "--dry-run"]
    assert "0 of 4 to run" in runner.invoke(app, [*base, "python", "f.py"]).output
    result = runner.invoke(app, [*base, "--retry-failed", "python", "f.py"])
    assert "1 of 4 to run" in result.output


class _FakeEx:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def submit_raw(self, **kw: object) -> None:
        self.calls.append(kw)


def test_shipped_folder_runs_in_the_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import shlex

    from canfar_lab.cli.main import app
    from canfar_workload import replicas_cli

    monkeypatch.setenv("HOME", str(tmp_path))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    ex = _FakeEx()
    monkeypatch.setattr(replicas_cli, "_executor", lambda address: ex)
    root = tmp_path / "my run"
    result = CliRunner().invoke(
        app, ["run", "-n", "3", "--ledger", str(root), "--detach", "python", "f.py"]
    )
    assert result.exit_code == 0, result.output
    (call,) = ex.calls
    assert call["runtime_env"]["working_dir"] == str(work)
    assert json.loads((root / "spec.json").read_text())["cwd"] is None
    assert shlex.split(call["entrypoint"])[3:5] == ["--ledger", str(root)]
    assert json.loads((root / "ray-job.json").read_text())["job"] == call["submission_id"]
    # Cancelled before its job started: said so, and the flag stays for the driver.
    result = CliRunner().invoke(app, ["jobs", "stop", "--ledger", str(root)])
    assert "has not started yet" in result.output
    assert EventLedger(root).cancel_requested()


def test_manifest_run_takes_the_run_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app
    from canfar_workload import replicas_cli

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "m.yaml").write_text(
        "name: m\nimage: improc\ncmd: ./reduce.sh\nunits: {count: 2}\nretries: 1\n"
    )
    seen: dict = {}
    monkeypatch.setattr(replicas_cli, "_run", lambda spec, root, **kw: seen.update(spec=spec))
    result = CliRunner().invoke(
        app,
        ["run", "-f", "m.yaml", "--cpu", "4", "--memory", "8", "--env", "A=1",
         "--retries", "0", "--name", "other"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    spec = seen["spec"]
    assert spec["ray"]["num_cpus"] == 4 and spec["ray"]["memory_gb"] == 8
    assert spec["env"]["A"] == "1" and spec["retries"] == 0
    assert spec["name"] == "other" and spec["cwd"] == str(tmp_path)

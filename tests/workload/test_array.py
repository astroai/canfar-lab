"""canfar lab array: ledger fold, the manifest for Ray, staging, CLI."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from canfar_workload.array_ledger import EventLedger, unit_argv
from canfar_workload.array_runtime import manifest_spec, stage
from canfar_workload.fanout import default_array_dir, default_ledger_dir, load_manifest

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
    assert (runtime / "canfar_workload" / "array_ray.py").exists()
    assert json.loads((tmp_path / "led" / "spec.json").read_text())["name"] == "demo"


def test_array_and_fanout_ledgers_live_apart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_ledger_dir("job") == tmp_path / ".canfar/lab/fanout/job"
    assert default_array_dir("job") == tmp_path / ".canfar/lab/array/job"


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
    result = runner.invoke(app, ["array", "run", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "a: bash /arc/x/run.sh a" in result.output


def test_array_dry_run_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    path = _manifest(tmp_path, BASE + "units: {count: 30}\n")
    runner = CliRunner()
    result = runner.invoke(app, ["array", "run", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "30 of 30 units" in result.output and "... 10 more" in result.output
    led = _writer(default_array_dir("demo"), "driver")
    led.write("u1", "failed", x="rc 1: nope")
    led.snapshot()
    result = runner.invoke(app, ["--json", "array", "status", str(path)])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["counts"]["failed"] == 1
    assert body["failed"]["u1"]["error"] == "rc 1: nope"

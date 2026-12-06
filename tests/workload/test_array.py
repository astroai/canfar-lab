"""canfar lab array: ledger fold, manifest backends, batch replicas, batch support, CLI."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from canfar_workload import array_batch
from canfar_workload.array_ledger import EventLedger, unit_argv
from canfar_workload.array_runtime import manifest_spec, stage, write_plan
from canfar_workload.array_worker import run_stripe, stripe
from canfar_workload.fanout import default_ledger_dir, load_manifest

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
    m = load_manifest(_manifest(tmp_path, BASE + "units_file: ids.txt\n"), "ray")
    assert [u.id for u in m.units] == ["a", "b"]


def test_backend_validation(tmp_path: Path) -> None:
    no_cmd = "name: demo\nimage: improc\nunits: [a]\n"
    load_manifest(_manifest(tmp_path, no_cmd))  # sessions may use the image's own command
    with pytest.raises(ValueError, match="needs cmd"):
        load_manifest(_manifest(tmp_path, no_cmd), "ray")
    with pytest.raises(ValueError, match="unknown keys in ray"):
        load_manifest(_manifest(tmp_path, BASE + "units: [a]\nray: {cpus: 2}\n"), "ray")
    with pytest.raises(ValueError, match="replicas"):
        load_manifest(_manifest(tmp_path, BASE + "units: [a]\nbatch: {replicas: 300}\n"), "batch")
    # `$` is a Skaha rule: Ray takes it, batch and sessions do not.
    dollar = BASE.replace("{unit}", "$HOME/{unit}") + "units: [a]\n"
    load_manifest(_manifest(tmp_path, dollar), "ray")
    with pytest.raises(ValueError, match=r"\$"):
        load_manifest(_manifest(tmp_path, dollar), "batch")


def test_spec_round_trip(tmp_path: Path) -> None:
    body = BASE + 'env: {U: "{unit}"}\nunits: [a, {id: b, args: "-c \'echo b\'"}]\n'
    m = load_manifest(_manifest(tmp_path, body), "ray")
    spec = manifest_spec(m)
    assert spec["units"][0] == "a"
    assert unit_argv(spec, {"id": "a"}) == ["bash", "/arc/x/run.sh", "a"]
    assert unit_argv(spec, spec["units"][1]) == ["bash", "-c", "echo b"]
    runtime = stage(tmp_path / "led", m)
    assert (runtime / "canfar_workload" / "array_worker.py").exists()
    assert json.loads((tmp_path / "led" / "spec.json").read_text())["name"] == "demo"


def test_default_ledger_keeps_old_fanout_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert default_ledger_dir("job").name == "job"
    assert default_ledger_dir("job", "ray").name == "job-ray"
    old = tmp_path / ".canfar/lab/fanout/job"
    old.mkdir(parents=True)
    (old / "ledger.json").write_text("{}")
    assert default_ledger_dir("job") == old


# -- batch replicas -------------------------------------------------------------------


def _batch_run(tmp_path: Path, n: int = 9, script: str | None = None) -> tuple[Path, list[str]]:
    out = tmp_path / "out"
    script = script or f"mkdir -p {out} && touch {out}/{{unit}}"
    body = (
        f"name: demo\nimage: improc\ncmd: bash\nargs: -c '{script}'\n"
        f"done_marker: {out}/{{unit}}\nretries: 1\nunits: {{count: {n}}}\n"
    )
    m = load_manifest(_manifest(tmp_path, body), "batch")
    root = tmp_path / "led"
    stage(root, m)
    ids = [u.id for u in m.units]
    write_plan(root, "r1", ids)
    return root, ids


def test_stripes_cover_the_plan_once() -> None:
    plan = [f"u{i}" for i in range(10)]
    parts = [stripe(plan, i, 3) for i in range(3)]
    assert sorted(sum(parts, [])) == sorted(plan)
    with pytest.raises(ValueError):
        stripe(plan, 3, 3)


def test_replicas_run_their_stripes(tmp_path: Path) -> None:
    root, ids = _batch_run(tmp_path)
    for i in range(3):
        counts = run_stripe(root, ids, index=i, count=3, parallel=2)
        assert counts["done"] == 3
    led = EventLedger(root).load(ids)
    assert led.counts() == {"done": 9}
    assert len(list(root.glob("events-r*.jsonl"))) == 3
    # A rerun of replica 0 (preemption restart) skips what is done.
    assert run_stripe(root, ids, index=0, count=3)["skipped"] == 3


def test_replica_retries_then_fails(tmp_path: Path) -> None:
    root, ids = _batch_run(tmp_path, n=2, script="exit 3")
    counts = run_stripe(root, ids, index=0, count=1)
    assert counts["failed"] == 2
    led = EventLedger(root).load(ids)
    assert all(r.attempts == 2 and r.error.startswith("rc 3") for r in led.units.values())


def test_stopped_replica_records_lost(tmp_path: Path) -> None:
    root, ids = _batch_run(tmp_path, n=1, script="sleep 30")
    stop = threading.Event()
    timer = threading.Timer(
        0.5,
        lambda: (
            stop.set(),
            __import__("canfar_workload.array_ledger", fromlist=["stop_live"]).stop_live(),
        ),
    )
    timer.start()
    counts = run_stripe(root, ids, index=0, count=1, stop=stop)
    assert counts["lost"] == 1
    rec = EventLedger(root).load(ids).units[ids[0]]
    assert (rec.status, rec.attempts, rec.lost) == ("queued", 0, 1)


# -- batch support and launch ---------------------------------------------------------


class _Resp:
    def __init__(self, status: int, text: str, ctype: str) -> None:
        self.status_code, self.text, self.headers = status, text, {"content-type": ctype}


class _HTTPError(Exception):
    def __init__(self, response: _Resp) -> None:
        super().__init__(f"HTTP {response.status_code}")
        self.response = response


class _Client:
    def __init__(self, response: _Resp) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def post(self, *, url: str, params: dict[str, str]) -> _Resp:
        self.calls.append(params)
        if self.response.status_code >= 400:
            raise _HTTPError(self.response)
        return self.response


class _Session:
    def __init__(self, response: _Resp | None = None) -> None:
        self.client = _Client(response or _Resp(200, "abc", "text/plain"))
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []

    def create(self, **kw: Any) -> list[str]:
        self.created.append(kw)
        return ["b1"]

    def destroy(self, ids: str, errors: str | None = None) -> None:
        self.destroyed.append(ids)


def test_server_probe_tells_old_from_new_skaha() -> None:
    new = _Session(
        _Resp(400, '{"kind":"Status","message":"replicas: 1 to 256"}', "application/json")
    )
    assert array_batch.server_batch_support(new, "img") is None
    assert new.client.calls[0]["replicas"] == "0"
    old = _Session(_Resp(400, "invalid session type: batch", "text/plain"))
    why = array_batch.server_batch_support(old, "img")
    assert why and "science-platform#1261" in why and "invalid session type" in why
    odd = _Session(_Resp(200, "sid9", "text/plain"))
    assert array_batch.server_batch_support(odd, "img") is None
    assert odd.destroyed == ["sid9"]


def test_client_support_names_the_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    import canfar.models.types as types

    monkeypatch.setattr(types, "Kind", __import__("typing").Literal["headless"])
    why = array_batch.client_batch_support()
    assert why and "canfar#376" in why and "feat/canfar-batch" in why


def test_launch_one_batch_over_what_is_left(tmp_path: Path) -> None:
    root, ids = _batch_run(tmp_path, n=5)
    w = _writer(root, "old")
    w.write(ids[0], "done")
    m = load_manifest(tmp_path / "m.yaml", "batch")
    m.batch["replicas"] = 16
    session = _Session()
    run = array_batch.launch(
        m, root, session=session, image="images.canfar.net/astroai/improc:26.12"
    )
    kw = session.created[0]
    assert kw["kind"] == "batch" and kw["replicas"] == 4 and kw["cmd"] == "python3"
    assert "canfar_workload.array_worker" in kw["args"]
    assert kw["env"]["PYTHONPATH"].endswith("_runtime")
    assert not any(k.startswith("CANFAR_") for k in kw["env"])
    plan = json.loads((root / f"plan-{run.run}.json").read_text())["units"]
    assert plan == ids[1:]
    assert array_batch.BatchRun.load(root).session_id == "b1"


# -- CLI ------------------------------------------------------------------------------


def test_fanout_alias_prints_notice(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    path = _manifest(tmp_path, BASE + "units: [a, b]\n")
    result = CliRunner().invoke(app, ["fanout", "run", str(path), "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "fo-demo-a-a1" in result.output
    assert "now `canfar lab array`" in result.output


def test_array_dry_run_and_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    path = _manifest(tmp_path, BASE + "units: {count: 30}\n")
    runner = CliRunner()
    result = runner.invoke(app, ["array", "run", str(path), "--on", "ray", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "30 of 30 units" in result.output and "... 10 more" in result.output
    led = _writer(default_ledger_dir("demo", "ray"), "driver")
    led.write("u1", "failed", x="rc 1: nope")
    led.snapshot()
    result = runner.invoke(app, ["--json", "array", "status", str(path)])
    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["on"] == "ray" and body["counts"]["failed"] == 1
    assert body["failed"]["u1"]["error"] == "rc 1: nope"

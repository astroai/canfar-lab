"""canfar lab run -n against a real local Ray (scripts/ci-ray.sh runs these)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

ray = pytest.importorskip("ray")
if not hasattr(ray, "__path__"):  # test_cluster's stand-in when Ray is missing
    pytest.skip("needs a real Ray (scripts/ci-ray.sh)", allow_module_level=True)

from canfar_workload.replicas_ledger import EventLedger  # noqa: E402
from canfar_workload.replicas_ray import is_lost, ray_map, results, run_spec  # noqa: E402


@pytest.fixture(scope="module", autouse=True)
def _ray() -> object:
    os.environ.pop("RAY_ADDRESS", None)
    ray.init(address="local", num_cpus=4, include_dashboard=False, log_to_driver=False)
    # Workers cannot import this test module: ship its functions by value.
    ray.cloudpickle.register_pickle_by_value(sys.modules[__name__])
    yield
    ray.shutdown()


def _square(unit: str) -> dict[str, int]:
    i = int(unit[1:])
    if i == 3:
        raise ValueError("unit 3 always fails")
    return {"sq": i * i}


def test_functions_results_retries_and_resume(tmp_path: Path) -> None:
    units = [f"u{i}" for i in range(40)]
    counts = ray_map(_square, units, ledger=tmp_path, max_in_flight=5, retries=2)
    assert counts == {"done": 39, "failed": 1}
    rec = EventLedger(tmp_path).load().units["u3"]
    assert rec.attempts == 3 and "unit 3 always fails" in rec.error
    assert results(tmp_path)["u7"] == {"sq": 49}
    # Same ledger again: nothing runs (no new start events).
    before = (tmp_path / "events-driver.jsonl").read_text().count('"e":"start"')
    ray_map(_square, units, ledger=tmp_path)
    assert (tmp_path / "events-driver.jsonl").read_text().count('"e":"start"') == before
    # The window bound: never more than 5 starts ahead of results.
    metrics = list(EventLedger(tmp_path).metrics())
    assert metrics and all(m["in_flight"] <= 5 for m in metrics)


def test_lost_worker_is_retried_apart_from_retries(tmp_path: Path) -> None:
    flag = tmp_path / "crashed-once"

    def crash_once(unit: str) -> str:
        if unit == "u1" and not flag.exists():
            flag.write_text("x")
            os._exit(1)  # the worker process dies: Ray reports WorkerCrashedError
        return unit

    counts = ray_map(crash_once, ["u0", "u1"], ledger=tmp_path / "l", retries=0, lost_retries=2)
    assert counts == {"done": 2}
    rec = EventLedger(tmp_path / "l").load().units["u1"]
    assert rec.lost == 1 and rec.attempts == 1
    kinds = [e["e"] for e in EventLedger(tmp_path / "l").events() if e.get("u") == "u1"]
    assert kinds == ["start", "lost", "start", "done"]


def test_is_lost_classifies_ray_errors() -> None:
    assert is_lost(ray.exceptions.WorkerCrashedError())
    assert is_lost(ray.exceptions.NodeDiedError("n"))
    assert not is_lost(ValueError("x"))
    assert not is_lost(ray.exceptions.RaySystemError("No module named 'mine'"))


def test_command_spec_with_done_marker(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    spec = {
        "name": "t",
        "cmd": "bash",
        "args": f"-c 'test {{unit}} = skipme || test {{unit}} = nomark || touch {out}/{{unit}}'",
        "done_marker": f"{out}/{{unit}}",
        "retries": 0,
        "units": ["a", "b", "nomark", "skipme"],
        "ray": {"max_in_flight": 2, "num_cpus": 0.5},
    }
    (out / "skipme").write_text("")
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    counts = run_spec(tmp_path)
    assert counts == {"done": 3, "failed": 1}
    led = EventLedger(tmp_path).load()
    assert "no done marker" in led.units["nomark"].error
    assert [e["e"] for e in led.events() if e.get("u") == "skipme"] == ["skip"]


def test_cancel_flag_stops_the_driver(tmp_path: Path) -> None:
    import threading
    import time

    def slow(unit: str) -> None:
        time.sleep(5)

    led = EventLedger(tmp_path)
    threading.Timer(1.0, led.request_cancel).start()
    t0 = time.time()
    counts = ray_map(slow, [f"u{i}" for i in range(8)], ledger=tmp_path, max_in_flight=4)
    assert time.time() - t0 < 4.5
    assert not counts.get("done")
    assert EventLedger(tmp_path).load().meta["cancelled"] is True


def test_replicas_run_like_a_batch_with_logs_and_cwd(tmp_path: Path) -> None:
    from canfar_workload.replicas_ledger import unit_log
    from canfar_workload.replicas_runtime import replicas_spec

    work = tmp_path / "work"
    work.mkdir()
    spec = replicas_spec(
        [
            "sh",
            "-c",
            'echo "$CANFAR_REPLICA_INDEX/$CANFAR_REPLICA_COUNT" > out-$CANFAR_REPLICA_INDEX',
        ],
        5,
        name="sh-x",
        cwd=str(work),
        ray={"num_cpus": 0.5, "max_in_flight": 3},
    )
    run = tmp_path / "run"
    run.mkdir()
    (run / "spec.json").write_text(json.dumps(spec))
    assert run_spec(run) == {"done": 5}
    assert sorted(p.name for p in work.iterdir()) == [f"out-{i}" for i in range(5)]
    assert (work / "out-4").read_text() == "4/5\n"
    assert unit_log(run, "4").exists()


def test_maxfail_stops_the_run(tmp_path: Path) -> None:
    from canfar_workload.replicas_runtime import replicas_spec

    spec = replicas_spec(
        ["sh", "-c", "exit 1"],
        40,
        name="bad",
        ray={"num_cpus": 0.5, "max_in_flight": 2, "max_fail": 0.1},
    )
    (tmp_path / "spec.json").write_text(json.dumps(spec))
    counts = run_spec(tmp_path)
    # 4 of 40 is 10%: the run stops there, the rest never start.
    assert 4 <= counts["failed"] <= 5  # a 5th may settle in the same wait
    assert counts.get("queued", 0) >= 30
    meta = EventLedger(tmp_path).load().meta
    assert meta["stopped"].startswith("maxfail 0.1: ")
    assert meta["cancelled"] is False


def _ok(unit: str) -> int:
    return 1


def test_resume_forgets_the_last_ending_and_gives_back_attempts(tmp_path: Path) -> None:
    led = EventLedger(tmp_path).load()
    led.meta.update(stopped="maxfail 0.1: 1 of 2 failed", finished_at=1.0, cancelled=False)
    led.open_writer("old")
    led.write("u0", "start", a=1)  # in flight when the last driver died
    led.snapshot()
    led.close()

    def ending_seen(unit: str) -> bool:  # what status shows while the run goes
        meta = json.loads((tmp_path / "snapshot.json").read_text())["meta"]
        return bool(meta.get("stopped") or meta.get("finished_at"))

    counts = ray_map(ending_seen, ["u0", "u1"], ledger=tmp_path, retries=0)
    assert counts == {"done": 2}
    assert results(tmp_path) == {"u0": False, "u1": False}
    after = EventLedger(tmp_path).load()
    assert after.units["u0"].attempts == 1  # the dead driver's attempt was given back
    assert after.meta["stopped"] is None and after.meta["finished_at"]


def test_cancel_sent_while_the_job_waited_stands(tmp_path: Path) -> None:
    import time

    (tmp_path / "ray-job.json").write_text(json.dumps({"job": "j1", "t": time.time() - 5}))
    EventLedger(tmp_path).request_cancel()  # after the submission, before the driver
    counts = ray_map(_ok, ["u0", "u1"], ledger=tmp_path, job_id="j1")
    assert not counts.get("done")
    assert EventLedger(tmp_path).load().meta["cancelled"] is True

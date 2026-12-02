"""canfar lab fanout: manifest, supervisor steps, retries, Pending fallback, resume."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from canfar_workload.canfar_ops import SessionLaunch
from canfar_workload.fanout import (
    Fanout,
    Ledger,
    Manifest,
    Unit,
    load_manifest,
    session_name,
)


class Ops:
    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.created: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.fail_launch = 0
        self._n = 0

    def list_headless_sessions(self, *, name_prefix: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.rows.values() if r["name"].startswith(name_prefix)]

    def create_headless(self, **kw: Any) -> list[SessionLaunch]:
        self.created.append(kw)
        if self.fail_launch:
            self.fail_launch -= 1
            raise RuntimeError("HTTP 400: bad image")
        self._n += 1
        sid = f"s{self._n}"
        self.rows[sid] = {"id": sid, "name": kw["name"], "status": "Pending"}
        return [SessionLaunch(sid, kw["name"])]

    def destroy(self, sid: str) -> bool:
        self.destroyed.append(sid)
        self.rows.pop(sid, None)
        return True

    def session_logs(self, sid: str) -> str:
        return "line1\nTraceback: boom"

    def set(self, sid: str, status: str, **extra: Any) -> None:
        self.rows[sid].update(status=status, **extra)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _fan(tmp_path: Path, **kw: Any) -> tuple[Fanout, Ops, Clock]:
    units = [Unit(f"u{i}") for i in range(kw.pop("n", 3))]
    manifest = Manifest(
        name="job",
        image="images.canfar.net/astroai/improc:26.12",
        units=units,
        cmd="bash",
        args="/arc/x/run.sh {unit}",
        env={"UNIT": "{unit}"},
        **kw,
    )
    manifest.validate()
    ops, clock = Ops(), Clock()
    fan = Fanout(manifest, Ledger(tmp_path / "ledger"), ops, clock=clock, image_resolver=str)
    return fan, ops, clock


def test_max_active_and_flexible_launch(tmp_path: Path) -> None:
    fan, ops, _ = _fan(tmp_path, n=5, max_active=2)
    counts = fan.step()
    assert counts == {"pending": 2, "queued": 3}
    first = ops.created[0]
    assert first["cores"] is None and first["ram"] is None  # flexible
    assert first["args"] == "/arc/x/run.sh u0" and first["env"] == {"UNIT": "u0"}
    assert first["name"] == "fo-job-u0-a1"
    assert len(fan.step() and ops.created) == 2  # still full: no new launch


def test_success_retry_and_failure(tmp_path: Path) -> None:
    fan, ops, _ = _fan(tmp_path, n=2, max_active=2, retries=1)
    fan.step()
    ops.set("s1", "Succeeded")
    ops.set("s2", "Failed")
    fan.step()
    led = fan.ledger.units
    assert led["u0"].status == "done" and "s1" in ops.destroyed
    # u1 failed once, was requeued and relaunched as attempt 2 in the same step.
    assert led["u1"].status == "pending" and led["u1"].attempts == 2
    assert "Traceback: boom" in (led["u1"].last_error or "")
    assert ops.created[-1]["name"] == "fo-job-u1-a2"
    ops.set(led["u1"].session_id, "Failed", statusMessage="OOMKilled")
    fan.step()
    assert led["u1"].status == "failed" and "OOMKilled" in led["u1"].last_error
    assert fan.finished()


def test_fixed_pending_falls_back_to_flexible(tmp_path: Path) -> None:
    fan, ops, clock = _fan(
        tmp_path, n=1, shape={"flexible": False, "cores": 8, "ram_gb": 64, "pending_minutes": 5}
    )
    fan.step()
    assert ops.created[0]["cores"] == 8 and ops.created[0]["ram"] == 64
    clock.t += 6 * 60
    fan.step()
    st = fan.ledger.units["u0"]
    assert "s1" in ops.destroyed and st.shape_level == 1
    assert ops.created[-1]["cores"] is None  # relaunched flexible
    assert st.attempts == 1  # the Pending timeout did not cost an attempt


def test_launch_error_recorded_and_retried(tmp_path: Path) -> None:
    fan, ops, _ = _fan(tmp_path, n=1)
    ops.fail_launch = 1
    fan.step()
    st = fan.ledger.units["u0"]
    assert st.status == "queued" and "HTTP 400" in st.last_error
    fan.step()
    assert st.status == "pending"


def test_resume_from_ledger(tmp_path: Path) -> None:
    fan, ops, _ = _fan(tmp_path, n=3, max_active=3)
    fan.step()
    ops.set("s1", "Succeeded")
    ops.set("s2", "Running")
    fan.step()
    # A new supervisor (another session) with the same ledger re-attaches.
    manifest = fan.m
    fan2 = Fanout(manifest, Ledger(tmp_path / "ledger").load(), ops, image_resolver=str)
    assert fan2.ledger.units["u0"].status == "done"
    assert fan2.ledger.units["u1"].status == "running"
    created_before = len(ops.created)
    fan2.step()
    assert len(ops.created) == created_before  # nothing relaunched
    events = (tmp_path / "ledger" / "events.jsonl").read_text().splitlines()
    assert any(json.loads(e)["event"] == "done" for e in events)


def test_done_marker_skips_and_guards(tmp_path: Path) -> None:
    out = tmp_path / "out"
    (out / "u0").mkdir(parents=True)
    (out / "u0" / "DONE").write_text("")
    fan, ops, _ = _fan(tmp_path, n=2, done_marker=str(out / "{unit}" / "DONE"))
    fan.step()
    assert fan.ledger.units["u0"].status == "done"
    assert [c["name"] for c in ops.created] == ["fo-job-u1-a1"]
    # Succeeded without the marker counts as a failed attempt.
    ops.set("s1", "Succeeded")
    fan.step()
    assert "no done marker" in (fan.ledger.units["u1"].last_error or "")


def test_cancel(tmp_path: Path) -> None:
    fan, ops, _ = _fan(tmp_path, n=2)
    fan.step()
    assert sorted(fan.cancel()) == ["s1", "s2"]
    assert all(s.status == "queued" for s in fan.ledger.units.values())


def test_load_manifest(tmp_path: Path) -> None:
    path = tmp_path / "w3.yaml"
    path.write_text(
        "name: cfht-w3\nimage: improc\nargs: /arc/run.sh {unit}\nmax_active: 8\n"
        "shape: {flexible: true, cores: 4, ram_gb: 16}\n"
        "units: [a1, {id: b2, args: /arc/special.sh b2, env: {K: v}}]\n"
    )
    m = load_manifest(path)
    assert m.name == "cfht-w3" and m.max_active == 8 and len(m.units) == 2
    assert m.unit_args(m.units[1]) == "/arc/special.sh b2"
    assert m.shapes()[0].describe() == "flexible 4c/16G"


@pytest.mark.parametrize(
    ("body", "msg"),
    [
        ("image: x\nunits: []\n", "no units"),
        ("image: x\nargs: echo $HOME\nunits: [a]\n", "Illegal group reference"),
        ("image: x\nunits: [a, a]\n", "unique"),
        ("image: x\nbogus: 1\nunits: [a]\n", "unknown keys"),
        ("name: Bad_Name\nimage: x\nunits: [a]\n", "fanout name"),
    ],
)
def test_manifest_rejects(tmp_path: Path, body: str, msg: str) -> None:
    path = tmp_path / "m.yaml"
    path.write_text(body)
    with pytest.raises(ValueError, match=msg):
        load_manifest(path)


def test_session_name_is_skaha_safe() -> None:
    assert session_name("job", "W3/Exp_001.fits", 2) == "fo-job-w3-exp-001-fits-a2"

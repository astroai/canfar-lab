"""canfar lab fanout: manifest, supervisor steps, retries, Pending fallback, resume."""

from __future__ import annotations

import contextlib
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
        "name: cfhtw3\nimage: improc\nargs: /arc/run.sh {unit}\nmax_active: 8\n"
        "shape: {flexible: true, cores: 4, ram_gb: 16}\n"
        "units: [a1, {id: b2, args: /arc/special.sh b2, env: {K: v}}]\n"
    )
    m = load_manifest(path)
    assert m.name == "cfhtw3" and m.max_active == 8 and len(m.units) == 2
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


# --- crash, resume, cancel: real CanfarOps over the Skaha stub ---------------------------


class Killed(BaseException):
    """The supervisor process dies (SIGKILL, session ended)."""


def _skaha_fan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kw: Any):  # noqa: ANN202
    from canfar_workload import canfar_ops
    from canfar_workload.canfar_ops import CanfarOps
    from tests.skaha_stub import FakeSkaha

    clock = Clock()
    sk = FakeSkaha(clock)
    monkeypatch.setattr(CanfarOps, "_fresh_session", lambda _self: sk.session())
    monkeypatch.setattr(canfar_ops, "_registry_credential", lambda _s, _i: None)
    monkeypatch.setattr(canfar_ops.time, "sleep", lambda _s: None)
    units = [Unit(f"u{i}") for i in range(kw.pop("n", 3))]
    manifest = Manifest(name="job", image="img:1", units=units, args="/arc/run.sh {unit}", **kw)
    manifest.validate()

    def new(ops: Any = None) -> Fanout:
        led = Ledger(tmp_path / "ledger").load()
        return Fanout(manifest, led, ops or CanfarOps(), clock=clock, image_resolver=str)

    return sk, clock, new


def _sessions_per_unit(sk: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in sk.live("fo-job-"):
        unit = row["name"].split("-")[2]
        out[unit] = out.get(unit, 0) + 1
    return out


def test_killed_right_after_launch_does_not_run_the_unit_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_workload.canfar_ops import CanfarOps

    sk, clock, new = _skaha_fan(tmp_path, monkeypatch, n=3, max_active=3)

    class DiesAfterSecondCreate(CanfarOps):
        n = 0

        def create_headless(self, **kw: Any):  # noqa: ANN201
            out = super().create_headless(**kw)
            DiesAfterSecondCreate.n += 1
            if DiesAfterSecondCreate.n == 2:
                raise Killed  # Skaha accepted it; the ledger never heard
            return out

    with pytest.raises(Killed):
        new(DiesAfterSecondCreate()).step()
    assert len(sk.live("fo-job-")) == 2
    fan = new()
    fan.step()
    clock.t += 300
    fan.step()
    assert _sessions_per_unit(sk) == {"u0": 1, "u1": 1, "u2": 1}
    assert all(st.session_id for st in fan.ledger.units.values())


def test_cancel_stops_a_running_supervisor_and_untracked_sessions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sk, _clock, new = _skaha_fan(tmp_path, monkeypatch, n=4, max_active=2)
    supervisor = new()
    supervisor.step()
    stray = sk.add("fo-job-u3-a1")  # launched, not yet in the saved ledger
    deleted = new().cancel()  # `canfar lab fanout cancel` from another terminal
    assert stray in deleted
    assert sk.live("fo-job-") == []
    # The running supervisor's next step must not relaunch anything.
    supervisor.step()
    assert sk.live("fo-job-") == []
    assert supervisor.cancelled()
    counts = supervisor.run(poll_s=0, sleep=lambda _s: None)
    assert counts.get("pending", 0) == 0 and sk.live("fo-job-") == []
    # Running it again on purpose resumes.
    fan = new()
    fan.ledger.clear_cancel()
    fan.step()
    assert len(sk.live("fo-job-")) == 2


def test_retry_exhaustion_over_skaha(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sk, _clock, new = _skaha_fan(tmp_path, monkeypatch, n=1, retries=2)
    fan = new()
    for attempt in range(1, 4):
        fan.step()
        (row,) = sk.live("fo-job-")
        assert row["name"] == f"fo-job-u0-a{attempt}"
        sk.set_status(row["id"], "Failed", statusMessage="exit 1")
    fan.step()
    st = fan.ledger.units["u0"]
    assert st.status == "failed" and st.attempts == 3 and fan.finished()
    assert sk.live("fo-job-") == []


def test_unit_ids_that_collide_as_session_names_are_rejected() -> None:
    manifest = Manifest(name="job", image="x", units=[Unit("W3_001"), Unit("w3-001")])
    with pytest.raises(ValueError, match="same session name"):
        manifest.validate()


def test_a_refused_image_neither_floods_skaha_nor_runs_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sk, _clock, new = _skaha_fan(tmp_path, monkeypatch, n=50, max_active=4, retries=1)
    sk.plan = [(400, "image not found")] * 1000
    fan = new()
    fan.step()
    assert len(sk.creates) == 1  # one refusal stops this step's launches
    counts = fan.run(poll_s=0, sleep=lambda _s: None)
    assert fan.finished() and counts == {"failed": 50}
    assert "image not found" in (fan.ledger.units["u7"].last_error or "")
    assert len(sk.creates) <= 50 * 2 + 1


@pytest.mark.parametrize("name", ["a-b", "cfht-2026", "-x", "X"])
def test_fanout_names_cannot_prefix_another_fanout(name: str) -> None:
    # "fo-a-" would also match fanout "a-b"'s sessions (cancel would delete them).
    with pytest.raises(ValueError, match="fanout name"):
        Manifest(name=name, image="x", units=[Unit("u")]).validate()
    Manifest(name="ab2026", image="x", units=[Unit("u")]).validate()


class OpsWithInfo(Ops):
    """Skaha whose listing has dropped some sessions that GET /session/<id> still knows."""

    def __init__(self) -> None:
        super().__init__()
        self.unlisted: set[str] = set()

    def list_headless_sessions(self, *, name_prefix: str) -> list[dict[str, Any]]:
        rows = super().list_headless_sessions(name_prefix=name_prefix)
        return [r for r in rows if r["id"] not in self.unlisted]

    def session_info(self, sid: str) -> dict[str, Any]:
        return dict(self.rows.get(sid) or {})


def _fan_with_info(tmp_path: Path, **kw: Any) -> tuple[Fanout, OpsWithInfo, Clock]:
    fan, _ops, clock = _fan(tmp_path, **kw)
    ops = OpsWithInfo()
    fan.ops = ops
    return fan, ops, clock


def test_finished_unit_missing_from_the_listing_is_not_rerun(tmp_path: Path) -> None:
    """It finished and left Skaha's listing between polls: ask Skaha by ID."""
    fan, ops, _ = _fan_with_info(tmp_path, n=1, retries=2)
    fan.step()
    ops.set("s1", "Running")
    fan.step()
    ops.set("s1", "Succeeded")
    ops.unlisted.add("s1")
    fan.step()
    st = fan.ledger.units["u0"]
    assert st.status == "done", st
    assert len(ops.created) == 1


def test_vanished_session_is_retried_only_after_a_grace(tmp_path: Path) -> None:
    """Gone from Skaha altogether (no record, no marker): not rerun on one missed listing."""
    fan, ops, clock = _fan_with_info(tmp_path, n=1, retries=2)
    fan.step()
    ops.set("s1", "Running")
    fan.step()
    del ops.rows["s1"]
    fan.step()
    st = fan.ledger.units["u0"]
    assert st.status == "running" and len(ops.created) == 1
    clock.t += 30
    fan.step()
    assert len(ops.created) == 1
    clock.t += 120
    fan.step()
    assert st.attempts == 2 and len(ops.created) == 2
    assert "disappeared" in (fan.ledger.units["u0"].last_error or "")


def test_a_session_back_in_the_listing_clears_the_grace(tmp_path: Path) -> None:
    fan, ops, clock = _fan_with_info(tmp_path, n=1)
    fan.step()
    ops.set("s1", "Running")
    ops.unlisted.add("s1")
    ops.rows["s1"]["status"] = "Running"
    fan.step()  # info says Running: a listing glitch
    assert fan.ledger.units["u0"].status == "running"
    ops.unlisted.clear()
    clock.t += 600
    fan.step()
    assert fan.ledger.units["u0"].missing_since is None
    assert len(ops.created) == 1


# --- one supervisor per ledger -----------------------------------------------------


def _manifest_file(tmp_path: Path) -> Path:
    path = tmp_path / "job.yaml"
    path.write_text(
        "name: job\nimage: images.canfar.net/astroai/improc:26.12\ncmd: bash\n"
        "args: /arc/x/run.sh {unit}\nunits: [u0, u1]\n",
        encoding="utf-8",
    )
    return path


def _cli_ops(monkeypatch: pytest.MonkeyPatch) -> Ops:
    ops = Ops()
    monkeypatch.setattr("canfar_workload.canfar_ops.CanfarOps", lambda: ops)
    return ops


def test_second_supervisor_on_a_ledger_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two `fanout run` on one ledger would each launch every queued unit."""
    from typer.testing import CliRunner

    from canfar_workload.cli import app
    from canfar_workload.fanout import SupervisorLease

    ops = _cli_ops(monkeypatch)
    ledger = tmp_path / "ledger"
    other = SupervisorLease(ledger, stale_after_s=300)
    other.acquire()  # a supervisor in another session holds it
    args = ["fanout", "run", str(_manifest_file(tmp_path)), "--ledger", str(ledger), "--once"]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 1, result.output
    assert "already supervising" in result.output
    assert ops.created == []
    other.release()
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert len(ops.created) == 2
    assert not (ledger / "supervisor.lock").exists()  # released after --once


def test_lease_is_taken_over_when_stale_or_its_process_is_gone(tmp_path: Path) -> None:
    import os
    import socket

    from canfar_workload.fanout import FanoutBusy, SupervisorLease

    root = tmp_path / "ledger"
    lease = SupervisorLease(root, stale_after_s=300)
    lease.path.parent.mkdir(parents=True)
    # Another pod, last renewed long ago: stale.
    lease.path.write_text(json.dumps({"host": "pod-b", "pid": 7, "ts": 0, "token": "x"}))
    lease.acquire()
    lease.release()
    # This host, a PID that is gone: stale at once.
    dead = json.dumps({"host": socket.gethostname(), "pid": 2**22 + 7, "ts": 9e12, "token": "y"})
    lease.path.write_text(dead)
    lease.acquire()
    # Fresh and alive: refused.
    second = SupervisorLease(root, stale_after_s=300)
    with pytest.raises(FanoutBusy, match=f"pid {os.getpid()}"):
        second.acquire()
    lease.release()


def test_a_supervisor_that_lost_its_lease_stops(tmp_path: Path) -> None:
    from canfar_workload.fanout import FanoutBusy, SupervisorLease

    fan, ops, _ = _fan(tmp_path, n=4, max_active=1)
    lease = SupervisorLease(fan.ledger.root, stale_after_s=300)
    lease.acquire()
    steps: list[int] = []

    def sleep(_s: float) -> None:
        steps.append(1)
        if len(steps) == 1:  # someone else took it over while this one slept
            lease.path.write_text(json.dumps({"host": "pod-b", "pid": 1, "ts": 9e12, "token": "z"}))

    with pytest.raises(FanoutBusy):
        fan.run(poll_s=0, sleep=sleep, lease=lease)
    assert len(ops.created) == 1


# --- the lease under contention (NFS: only rename and link are atomic) --------------

_FS_OPS = ("open", "read", "write", "fsync", "close", "rename", "link", "unlink", "stat")


class _InjectingOs:
    """``os`` for the fanout module that runs *hook* just before its *at*-th call."""

    def __init__(self, at: int, hook: Any) -> None:
        import os

        self._os, self.at, self.hook, self.calls, self.busy = os, at, hook, 0, False

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._os, name)
        if name not in _FS_OPS:
            return real

        def call(*args: Any, **kwargs: Any) -> Any:
            if not self.busy:
                self.calls += 1
                if self.calls == self.at:
                    self.busy = True
                    try:
                        self.hook()
                    finally:
                        self.busy = False
            return real(*args, **kwargs)

        return call


def _lease_holder_token(root: Path) -> str | None:
    try:
        return json.loads((root / "supervisor.lock").read_text(encoding="utf-8")).get("token")
    except (OSError, ValueError):
        return None


@pytest.mark.parametrize("forced", [True, False])
def test_renew_never_overwrites_a_lease_another_supervisor_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forced: bool
) -> None:
    """Another supervisor acquires at every filesystem step of a renew. The
    renew never writes over the other's lease: the file is the new holder's,
    and a supervisor that lost finds out at its next renew at the latest."""
    import canfar_workload.fanout as fanout_mod
    from canfar_workload.fanout import FanoutBusy, SupervisorLease

    monkeypatch.setattr(fanout_mod, "_RENEW_RETRY_S", 0.0, raising=False)
    counter = _InjectingOs(at=0, hook=lambda: None)
    root = tmp_path / "probe"
    probe = SupervisorLease(root, stale_after_s=300)
    probe.acquire()
    monkeypatch.setattr(fanout_mod, "os", counter)
    probe.renew()
    monkeypatch.setattr(fanout_mod, "os", counter._os)
    steps = counter.calls
    assert steps >= 3

    for at in range(1, steps + 1):
        root = tmp_path / f"ledger-{at}"
        a = SupervisorLease(root, stale_after_s=300)
        a.acquire()
        # forced: A looks stale to B (A was frozen); otherwise B is a second `fanout run`.
        b = SupervisorLease(root, stale_after_s=-1 if forced else 300)

        def take_over(b: SupervisorLease = b) -> None:
            with contextlib.suppress(FanoutBusy):
                b.acquire()

        monkeypatch.setattr(fanout_mod, "os", _InjectingOs(at, take_over))
        try:
            a.renew()
        except FanoutBusy:
            pass
        finally:
            monkeypatch.setattr(fanout_mod, "os", counter._os)
        assert a.held or b.held, f"step {at}: nobody holds the lease"
        if b.held:
            # A never wrote over B's lease; if A has not noticed yet (B broke
            # in after A's renew had published), its next renew tells it.
            assert _lease_holder_token(root) == b.token, f"step {at}"
            if a.held:
                assert forced, f"step {at}: a live lease was taken"
                with pytest.raises(FanoutBusy):
                    a.renew()
            assert _lease_holder_token(root) == b.token, f"step {at}"
        holder = b if b.held else a
        assert not a.held or holder is a
        assert _lease_holder_token(root) == holder.token, f"step {at}"
        holder.renew()  # the holder keeps renewing
        assert _lease_holder_token(root) == holder.token
        leftovers = sorted(p.name for p in root.iterdir() if p.name != "supervisor.lock")
        assert leftovers == [], leftovers


def test_release_leaves_a_lease_someone_else_took(tmp_path: Path) -> None:
    from canfar_workload.fanout import SupervisorLease

    root = tmp_path / "ledger"
    a = SupervisorLease(root, stale_after_s=300)
    a.acquire()
    b = SupervisorLease(root, stale_after_s=-1)
    b.acquire()  # A was judged stale
    a.release()
    assert _lease_holder_token(root) == b.token


def test_a_long_step_renews_its_lease_between_skaha_calls(tmp_path: Path) -> None:
    """A step that takes longer than the stale age must not lose the lease to
    another supervisor: it renews between Skaha calls, not only between steps."""
    from canfar_workload.fanout import FanoutBusy, SupervisorLease

    fan, ops, clock = _fan(tmp_path, n=6, max_active=6)
    lease = SupervisorLease(fan.ledger.root, stale_after_s=300, clock=clock)
    lease.acquire()
    fan.lease = lease
    renewed: list[float] = []
    real_renew = lease.renew

    def renew() -> None:
        renewed.append(clock.t)
        real_renew()

    lease.renew = renew  # type: ignore[method-assign]
    create = ops.create_headless

    def slow_create(**kw: Any) -> list[SessionLaunch]:
        clock.t += 100  # each create takes 100 s on a busy platform
        return create(**kw)

    ops.create_headless = slow_create  # type: ignore[method-assign]
    fan.step()
    assert len(ops.created) == 6
    assert len(renewed) >= 3, renewed  # 600 s of creates: renewed inside the step
    # And a takeover in the middle of a step stops it before the next launch.
    fan2, ops2, clock2 = _fan(tmp_path / "two", n=6, max_active=6)
    lease2 = SupervisorLease(fan2.ledger.root, stale_after_s=300, clock=clock2)
    lease2.acquire()
    fan2.lease = lease2
    create2 = ops2.create_headless

    def create_then_lose(**kw: Any) -> list[SessionLaunch]:
        clock2.t += 100
        out = create2(**kw)
        if len(ops2.created) == 2:
            SupervisorLease(fan2.ledger.root, stale_after_s=-1).acquire()
        return out

    ops2.create_headless = create_then_lose  # type: ignore[method-assign]
    with pytest.raises(FanoutBusy):
        fan2.step()
    assert len(ops2.created) <= 3

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from canfar_lab.desk import actions as actions_mod
from canfar_lab.desk import state as state_mod
from canfar_lab.errors import LabError
from canfar_lab.sync import bus
from canfar_lab.sync.engine import ExchangeReport, RepoAction


def _settings(tmp_path: Path, **over):
    values = {
        "sync_mailbox": None,
        "sync_publish_mode": "commit",
        "sync_exclude": [],
        "apps_terminal": "auto",
        "session_name": "astroai-studio",
        "dsh_version": "pin",
    }
    values.update(over)
    return SimpleNamespace(**values)


class FakeOps:
    def __init__(self, *, rows=None, manager=None, auth=None, error=None):
        self._rows = rows
        self._manager = manager
        self._auth = auth
        self._error = error

    def list_sessions(self):
        if self._error:
            raise self._error
        return self._rows

    def find_manager(self):
        if self._error:
            raise self._error
        return self._manager

    def auth_status(self):
        if self._error:
            raise self._error
        return self._auth


# ------------------------------------------------------------------- state.py


def test_auth_state_maps_status():
    auth = SimpleNamespace(authenticated=True, idp="CADC", server="canfar.net", message="ok")
    out = state_mod.auth_state(ops=FakeOps(auth=auth))
    assert out == {
        "authenticated": True,
        "idp": "CADC",
        "server": "canfar.net",
        "message": "ok",
    }


def test_auth_state_never_raises():
    out = state_mod.auth_state(ops=FakeOps(error=RuntimeError("no client")))
    assert out["authenticated"] is None
    assert "no client" in out["message"]


def test_studio_session_prefers_running(monkeypatch):
    monkeypatch.setenv("CANFAR_LAB_SESSION_BASE_URL", "https://workloads.example")
    rows = [
        {"id": "2", "name": "astroai-studio", "status": "Pending", "image": "x/y:z"},
        {"id": "1", "name": "astroai-studio", "status": "Running", "image": "x/y:z"},
    ]
    session = state_mod.studio_session(ops=FakeOps(rows=rows), name="astroai-studio")
    assert session is not None
    assert session["id"] == "1"
    assert session["status"] == "Running"
    assert session["url"] == "https://workloads.example/session/contrib/1"


def test_studio_session_matches_image_and_handles_empty(monkeypatch):
    monkeypatch.setenv("CANFAR_LAB_SESSION_BASE_URL", "https://workloads.example")
    rows = [{"id": "9", "name": "other", "status": "Running", "imageName": "images/x/studio:1"}]
    session = state_mod.studio_session(ops=FakeOps(rows=rows), name="astroai-studio")
    assert session is not None and session["id"] == "9"
    assert state_mod.studio_session(ops=FakeOps(rows=[])) is None
    assert state_mod.studio_session(ops=FakeOps(error=RuntimeError("nope"))) is None


def test_mailbox_state_empty(tmp_path):
    state = state_mod.mailbox_state(tmp_path / "box")
    assert state["exists"] is False
    assert state["counts"] == {"requests": 0, "processing": 0, "events": 0}


def test_mailbox_state_with_traffic(tmp_path):
    mailbox = bus.ensure(tmp_path / "box")
    bus.enqueue("requests", {"kind": "request"}, mailbox=mailbox)
    bus.write_ready(mailbox=mailbox, side="session", extra={})
    bus.write_state(mailbox=mailbox, side="desk", payload={"last_event": "e.json"})
    state = state_mod.mailbox_state(mailbox, configured=True)
    assert state["exists"] is True
    assert state["shared"] is True
    assert state["session_ready"] is True
    assert state["counts"]["requests"] == 1
    assert state["last_exchange"]["last_event"] == "e.json"


def test_collect_without_probe(tmp_path):
    state = state_mod.collect(
        root=tmp_path,
        mailbox=tmp_path / "box",
        settings=_settings(tmp_path),
        probe=False,
    )
    assert state["ok"] is True
    assert state["mode"] == "desk"
    assert state["dsh"]["spec"] == "pin"
    assert state["dsh"]["installed"] is None
    assert state["lab"]["version"]  # canfar-lab is importable in tests
    assert state["auth"]["authenticated"] is None
    assert state["session"] is None


def test_collect_probes_and_degrades(tmp_path, monkeypatch):
    monkeypatch.setattr(
        state_mod,
        "auth_state",
        lambda ops=None: {"authenticated": True, "idp": "CADC", "server": "s", "message": "ok"},
    )
    monkeypatch.setattr(state_mod, "studio_session", lambda ops=None, name="x": None)
    state = state_mod.collect(
        root=tmp_path,
        mailbox=tmp_path / "box",
        settings=_settings(tmp_path, sync_mailbox=tmp_path / "shared"),
        probe=True,
    )
    assert state["auth"]["authenticated"] is True
    assert state["mailbox"]["shared"] is True


# --------------------------------------------------------------- DeskActions


def _actions(tmp_path, **over):
    kwargs = {"root": tmp_path, "home": tmp_path, "settings": _settings(tmp_path, **over)}
    return actions_mod.DeskActions(**kwargs)


def test_dispatch_unknown_action_raises(tmp_path):
    with pytest.raises(LabError):
        _actions(tmp_path).dispatch("nope")


def test_state_is_cached_until_action(tmp_path, monkeypatch):
    calls = {"n": 0}

    def fake_collect(**kwargs):
        calls["n"] += 1
        return {"ok": True, "n": calls["n"]}

    monkeypatch.setattr(actions_mod.state_mod, "collect", fake_collect)
    acts = _actions(tmp_path)
    first = acts.state()
    second = acts.state()
    assert first == second
    assert calls["n"] == 1
    acts.dispatch("state")
    assert calls["n"] == 2


def test_state_survives_collect_crash(tmp_path, monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("collect exploded")

    monkeypatch.setattr(actions_mod.state_mod, "collect", boom)
    out = _actions(tmp_path).state()
    assert out["ok"] is False
    assert "collect exploded" in out["error"]


def test_launch_studio_opens_a_running_match(tmp_path):
    calls: list[list[str]] = []
    image = "images.canfar.net/astroai/studio:latest"

    def run(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        if args[0] == "ps":
            body = json.dumps(
                [
                    {"id": "abc", "image": image, "status": "Running"},
                    {"id": "no", "image": "other", "status": "Running"},
                ]
            )
            return 0, body, ""
        return 0, "", ""

    acts = actions_mod.DeskActions(
        root=tmp_path,
        home=tmp_path,
        settings=_settings(tmp_path, session_image=image),
        canfar_run=run,
    )
    out = acts.launch_studio({})
    assert out["ok"] is True
    assert out["id"] == "abc"
    assert out["created"] is False
    assert calls == [
        ["ps", "--kind", "contributed", "--output", "json"],
        ["open", "abc"],
    ]


def test_launch_studio_creates_when_none_match(tmp_path):
    calls: list[list[str]] = []
    image = "images.canfar.net/astroai/studio:latest"

    def run(args: list[str]) -> tuple[int, str, str]:
        calls.append(args)
        if args[0] == "ps":
            return 0, "[]", ""
        if args[0] == "create":
            return 0, '["new1"]', ""
        return 0, "", ""

    acts = actions_mod.DeskActions(
        root=tmp_path,
        home=tmp_path,
        settings=_settings(tmp_path, session_image=image, session_name="studio"),
        canfar_run=run,
    )
    out = acts.launch_studio({})
    assert out["ok"] is True
    assert out["id"] == "new1"
    assert out["created"] is True
    assert calls[1] == ["create", "--name", "studio", "--output", "json", "contributed", image]


@pytest.mark.parametrize("action", ["open_tool", "open_editor", "open_terminal", "cluster"])
def test_buttonless_actions_are_gone(tmp_path, action):
    """The dock only has Sync, Launch Studio and Login; the rest were dead API."""
    with pytest.raises(LabError, match="unknown desk action"):
        _actions(tmp_path).dispatch(action, {})


def test_login_suggests_terminal(tmp_path, monkeypatch):
    monkeypatch.setattr(actions_mod.apps, "open_terminal", lambda path, term: "open -a Terminal")
    out = _actions(tmp_path).login({})
    assert out["command"] == "canfar login"
    assert out["terminal"] == "open -a Terminal"


class FakeEngine:
    def __init__(self, report: ExchangeReport):
        self._report = report
        self.calls: list[dict] = []

    def publish(self, **kwargs):
        self.calls.append(kwargs)
        return self._report


def _report(tmp_path: Path) -> ExchangeReport:
    return ExchangeReport(
        side="desk",
        op="publish",
        root=str(tmp_path),
        repos=[
            RepoAction(slug="a/b", path="a/b", action="pushed", status="ok", head="abc"),
            RepoAction(slug="a/missing", path="a/missing", action="none", status="missing"),
        ],
    )


def test_sync_to_canfar_dry_run_touches_nothing(tmp_path):
    report = _report(tmp_path)
    engine = FakeEngine(report)
    acts = actions_mod.DeskActions(
        root=tmp_path,
        home=tmp_path,
        settings=_settings(tmp_path),
        engine_factory=lambda side: engine,
    )
    out = acts.sync_to_canfar({"dry_run": True})
    assert out["ok"] is True
    assert engine.calls[0]["dry_run"] is True
    assert out["report"]["summary"] == {"ok": 1, "missing": 1}
    assert not (tmp_path / ".canfar" / "lab").exists()


def test_sync_to_canfar_drops_request_in_mailbox(tmp_path):
    engine = FakeEngine(_report(tmp_path))
    acts = actions_mod.DeskActions(
        root=tmp_path,
        home=tmp_path,
        settings=_settings(tmp_path),
        engine_factory=lambda side: engine,
    )
    out = acts.sync_to_canfar({})
    mailbox = tmp_path / ".canfar" / "lab" / "sync"
    assert out["mailbox"] == str(mailbox)
    assert out["request"].endswith(".json")
    assert out["shared_mailbox"] is False
    assert "laptop-local" in out["hint"]
    requests = sorted((mailbox / "requests").glob("*.json"))
    assert len(requests) == 1
    payload = bus.read_json(requests[0])
    assert payload is not None
    assert payload["repos"] == [{"slug": "a/b", "head": "abc"}]  # missing skipped
    assert payload["from"]["side"] == "desk"


def test_sync_to_canfar_marks_shared_mailbox(tmp_path):
    engine = FakeEngine(_report(tmp_path))
    acts = actions_mod.DeskActions(
        root=tmp_path,
        home=tmp_path,
        settings=_settings(tmp_path, sync_mailbox=tmp_path / "shared"),
        engine_factory=lambda side: engine,
    )
    out = acts.sync_to_canfar({})
    assert out["shared_mailbox"] is True
    assert out["session_ready"] is False
    assert "picked up at session boot" in out["hint"]


def test_sync_to_canfar_notes_ready_session(tmp_path):
    mailbox = bus.ensure(tmp_path / "shared")
    bus.write_ready(mailbox=mailbox, side="session", extra={})
    engine = FakeEngine(_report(tmp_path))
    acts = actions_mod.DeskActions(
        root=tmp_path,
        home=tmp_path,
        settings=_settings(tmp_path, sync_mailbox=mailbox),
        engine_factory=lambda side: engine,
    )
    out = acts.sync_to_canfar({})
    assert out["session_ready"] is True
    assert "hint" not in out


def test_session_urls_use_the_active_server_url_not_its_name(monkeypatch):
    """canfar's ``active.server`` is a name ("canfar"); the host is in ``servers[name].url``."""
    from types import SimpleNamespace

    import canfar.models.config as canfar_config

    from canfar_lab import session_urls

    monkeypatch.delenv("CANFAR_LAB_SERVER", raising=False)
    monkeypatch.delenv("CANFAR_LAB_SESSION_BASE_URL", raising=False)
    fake = SimpleNamespace(
        active=SimpleNamespace(server="canfar"),
        servers={"canfar": SimpleNamespace(url="https://ws-uv.canfar.net/skaha")},
    )
    monkeypatch.setattr(canfar_config, "Configuration", lambda: fake)
    assert session_urls.active_server() == "https://ws-uv.canfar.net/skaha"
    assert session_urls.contrib_url("abc") == "https://workloads.canfar.net/session/contrib/abc"
    assert session_urls.workloads_host("canfar") == "workloads.canfar.net"  # a bare name
    assert session_urls.workloads_host("https://src.example.org/skaha") == "src.example.org"

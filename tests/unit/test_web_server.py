"""canfar_lab.web.server: auth, routes, jobs and SSE over a real loopback server."""

from __future__ import annotations

import http.client
import json
import os
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from canfar_lab.web import server as server_mod

TOKEN = "t0ken-for-tests-0123456789"


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[server_mod.LabServer]:
    scratch = tmp_path / "scratch"
    (scratch / "src").mkdir(parents=True)
    monkeypatch.setenv("SCRATCH", str(scratch))
    monkeypatch.setenv("CANFAR_LAB_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    srv = server_mod.make_server(port=0, token=TOKEN, capture=False)
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _req(
    srv: server_mod.LabServer,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    token: str | None = TOKEN,
    write_header: bool = True,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any] | str, http.client.HTTPResponse]:
    conn = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    if write_header:
        hdrs["X-Canfar-Lab"] = "1"
    data = None
    if body is not None:
        data = json.dumps(body)
        hdrs["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=hdrs)
    resp = conn.getresponse()
    raw = resp.read().decode()
    try:
        return resp.status, json.loads(raw), resp
    except ValueError:
        return resp.status, raw, resp


def test_health_is_open_everything_else_needs_token(lab: server_mod.LabServer) -> None:
    assert _req(lab, "GET", "/api/health", token=None)[0] == 200
    assert _req(lab, "GET", "/api/state", token=None)[0] == 401
    assert _req(lab, "GET", "/api/state", token="wrong")[0] == 401
    assert _req(lab, "GET", "/", token=None)[0] == 401


def test_writes_need_custom_header(lab: server_mod.LabServer) -> None:
    status, body, _ = _req(lab, "POST", "/api/agents/restore", write_header=False)
    assert status == 403 and "X-Canfar-Lab" in body["error"]


def test_token_login_sets_cookie(lab: server_mod.LabServer) -> None:
    status, _, resp = _req(lab, "GET", f"/?token={TOKEN}", token=None)
    assert status == 303
    cookie = resp.getheader("Set-Cookie") or ""
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    status, page, _ = _req(lab, "GET", "/", token=None, headers={"Cookie": cookie.split(";")[0]})
    assert status == 200 and "<title>CANFAR Studio Settings</title>" in page
    assert _req(lab, "GET", "/?token=nope", token=None)[0] == 401


def test_page_honours_forwarded_prefix(lab: server_mod.LabServer) -> None:
    _, page, resp = _req(lab, "GET", "/", headers={"X-Forwarded-Prefix": "/lab"})
    assert '<base href="/lab/">' in page
    assert "frame-ancestors" in (resp.getheader("Content-Security-Policy") or "")


def test_page_has_one_ai_agents_tab(lab: server_mod.LabServer) -> None:
    """Keys and Agents are one tab; saved "keys" / "agents" choices still land on it."""
    _, page, _ = _req(lab, "GET", "/")
    assert isinstance(page, str)
    tabs = re.findall(r'<button role="tab" id="tab-(\w+)" aria-controls="panel-(\w+)"', page)
    assert tabs == [("ai", "ai"), ("code", "code"), ("cluster", "cluster")]
    assert ">AI Agents<" in page
    assert 'role="tabpanel" aria-labelledby="tab-ai"' in page
    assert 'id="agents"' in page and 'id="keys"' in page  # both lists, one panel
    assert 'TAB_ALIASES = { keys: "ai", agents: "ai", save: "code" }' in page
    assert 'id="tab-keys"' not in page and 'id="tab-agents"' not in page
    cache = "Package managers and coding agent cache data (pip, uv, pixi, npm, codex, claude...)"
    assert cache in page


def test_state_has_onboarding_and_agents(lab: server_mod.LabServer) -> None:
    status, state, _ = _req(lab, "GET", "/api/state")
    assert status == 200
    ids = [a["id"] for a in state["agents"]]
    assert ids == ["claude", "codex", "agy", "cursor", "opencode", "pi", "omp", "copilot"]
    assert {a["id"]: a["label"] for a in state["agents"]}["cursor"] == "Grok Build (Cursor)"
    assert state["onboarding"]["steps"][0]["id"] == "studio"
    status, summary, _ = _req(lab, "GET", "/api/onboarding")
    assert "steps" not in summary and "pending" in summary


def test_unknown_routes_and_methods(lab: server_mod.LabServer) -> None:
    assert _req(lab, "GET", "/api/nope")[0] == 404
    assert _req(lab, "DELETE", "/api/state")[0] == 405
    status, body, _ = _req(lab, "POST", "/api/agents/goose/install")
    assert status == 400 and "not an agent Settings offers" in body["error"]
    assert _req(lab, "POST", "/api/agents/claude/explode")[0] == 400


def test_key_set_and_clear_never_echo_value(
    lab: server_mod.LabServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    secret = "sk-ant-test-0123456789"
    status, body, _ = _req(lab, "POST", "/api/keys/ANTHROPIC_API_KEY", {"value": secret})
    assert status == 200 and body["present"] and secret not in json.dumps(body)
    _, state, _ = _req(lab, "GET", "/api/state")
    assert secret not in json.dumps(state)
    assert {k["key"]: k["present"] for k in state["keys"]}["ANTHROPIC_API_KEY"]
    assert _req(lab, "DELETE", "/api/keys/ANTHROPIC_API_KEY")[1]["present"] is False


def test_job_busy_and_sse(lab: server_mod.LabServer, monkeypatch: pytest.MonkeyPatch) -> None:
    gate = threading.Event()

    def _restore() -> dict[str, Any]:
        print("reinstalling claude", flush=True)
        gate.wait(10)
        return {"ok": True, "agents": ["claude"], "results": []}

    from canfar_lab.session import agents

    monkeypatch.setattr(agents, "restore", _restore)
    status, body, _ = _req(lab, "POST", "/api/agents/restore")
    assert status == 202
    job_id = body["job"]["id"]
    status, body, _ = _req(lab, "POST", "/api/agents/restore")
    assert status == 409 and "Busy" in body["error"]
    lab.runner.log(lab.runner.get(job_id), "line one")
    gate.set()

    conn = http.client.HTTPConnection("127.0.0.1", lab.server_address[1], timeout=10)
    conn.request("GET", f"/api/jobs/{job_id}/events", headers={"Authorization": f"Bearer {TOKEN}"})
    resp = conn.getresponse()
    assert resp.getheader("Content-Type") == "text/event-stream"
    stream = resp.read().decode()
    assert "event: line" in stream and '"line one"' in stream
    assert "event: done" in stream and '"state": "ok"' in stream

    _, body, _ = _req(lab, "GET", f"/api/jobs/{job_id}")
    assert body["job"]["result"]["agents"] == ["claude"]


def test_snapshot_round_trip_over_http(lab: server_mod.LabServer, tmp_path: Path) -> None:
    import shutil

    if not (shutil.which("tar") and shutil.which("zstd")):
        pytest.skip("needs tar and zstd")
    src = tmp_path / "scratch" / "src"
    (src / "proj").mkdir()
    (src / "proj" / "a.py").write_text("x = 1\n", encoding="utf-8")
    status, body, _ = _req(lab, "POST", "/api/snapshots", {"name": "web1", "include_dsh": False})
    assert status == 202
    assert lab.runner.wait(lab.runner.get(body["job"]["id"]), timeout=30)
    _, state, _ = _req(lab, "GET", "/api/state")
    assert [s["name"] for s in state["snapshots"]] == ["web1"]
    assert state["onboarding"]["steps"][-1]["status"] == "done"

    shutil.rmtree(src / "proj")
    _, state, _ = _req(lab, "GET", "/api/state")
    first = state["onboarding"]["steps"][0]
    assert first["id"] == "resume" and first["action"] == {
        "label": "Resume",
        "op": "resume",
        "name": "web1",
    }
    assert state["snapshots"][0]["summary"]["projects"] == 1
    status, body, _ = _req(lab, "POST", "/api/snapshots/web1/restore", {})
    assert lab.runner.wait(lab.runner.get(body["job"]["id"]), timeout=30)
    assert (src / "proj" / "a.py").is_file()
    _, state, _ = _req(lab, "GET", "/api/state")
    assert state["resume"]["choice"] == "resumed"
    assert state["onboarding"]["steps"][0]["status"] == "done"
    assert _req(lab, "POST", "/api/snapshots", {"name": "../x"})[0] == 400
    assert _req(lab, "DELETE", "/api/snapshots/web1")[1]["ok"]


def _startup_mocks(monkeypatch: pytest.MonkeyPatch, *, ephemeral: bool = True) -> list[str]:
    from canfar_lab.session import agents, secrets, snapshots

    monkeypatch.setattr(agents, "pending_restore", lambda home=None: ["claude"])
    monkeypatch.setattr(agents, "restore", lambda home=None: {"ok": True, "results": []})
    monkeypatch.setattr(secrets, "lock_down", lambda home=None: {"changed": [], "errors": []})
    monkeypatch.setattr(snapshots, "list_snapshots", lambda root=None: [{"name": "last"}])
    restored: list[str] = []
    monkeypatch.setattr(
        snapshots, "restore", lambda name, **_: restored.append(name) or {"ok": True}
    )
    monkeypatch.setattr(
        server_mod,
        "code_state",
        lambda **_: {"src": "/s", "entries": [], "repos": [], "ephemeral": ephemeral},
    )
    return restored


def test_startup_job_restores_agents_and_code(monkeypatch: pytest.MonkeyPatch) -> None:
    restored = _startup_mocks(monkeypatch)
    out = server_mod.startup_job(restore_code=True)(None)  # type: ignore[arg-type]
    assert out["ok"] and restored == ["last"] and "agents" in out


def test_startup_job_respects_restore_setting_and_persistent_dirs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from canfar_lab.session import workspace

    restored = _startup_mocks(monkeypatch)
    for choice in ("ask", "never"):
        workspace.set_options(restore_at_start=choice)
        server_mod.startup_job(restore_code=True)(None)  # type: ignore[arg-type]
    assert restored == []
    workspace.set_options(restore_at_start="latest")
    restored = _startup_mocks(monkeypatch, ephemeral=False)  # code on /arc: chats and tabs
    server_mod.startup_job(restore_code=True)(None)  # type: ignore[arg-type]
    assert restored == ["last"]


def test_startup_job_leaves_a_busy_scratch_folder_and_a_made_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from canfar_lab.session import snapshot_parts

    restored = _startup_mocks(monkeypatch)
    monkeypatch.setattr(
        server_mod,
        "code_state",
        lambda **_: {"src": "/s", "entries": ["proj"], "repos": [], "ephemeral": True},
    )
    server_mod.startup_job(restore_code=True)(None)  # type: ignore[arg-type]
    assert restored == []
    restored = _startup_mocks(monkeypatch)
    snapshot_parts.mark_resume("fresh")
    server_mod.startup_job(restore_code=True)(None)  # type: ignore[arg-type]
    assert restored == []


def test_startup_job_prints_env_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from canfar_lab.session import snapshots

    _startup_mocks(monkeypatch)
    monkeypatch.setattr(
        snapshots,
        "restore",
        lambda name, **_: {
            "ok": True,
            "envs": [{"path": "proj", "command": "pixi install", "ready": False}],
        },
    )
    server_mod.startup_job(restore_code=True)(None)  # type: ignore[arg-type]
    assert "`pixi install`" in capsys.readouterr().out


def test_session_tabs_api(lab: server_mod.LabServer) -> None:
    status, body, _ = _req(lab, "GET", "/api/session/tabs")
    assert status == 200 and body["tabs"] == [] and body["source"] is None
    tabs = {
        "tabs": [{"id": "jupyter", "files": ["proj/a.ipynb"]}, {"id": "vscode", "files": []}],
        "active": "jupyter",
        "jupyter_workspace": "default",
    }
    assert _req(lab, "POST", "/api/session/tabs", tabs, write_header=False)[0] == 403
    assert _req(lab, "POST", "/api/session/tabs", tabs, token=None)[0] == 401
    status, body, _ = _req(lab, "POST", "/api/session/tabs", tabs)
    assert status == 200 and body["source"] == "live" and body["updated_at"]
    _, body, _ = _req(lab, "GET", "/api/session/tabs")
    assert body["tabs"] == tabs["tabs"] and body["active"] == "jupyter"
    assert body["jupyter_workspace"] == "default"
    status, body, _ = _req(lab, "POST", "/api/session/tabs", {"tabs": [{"id": "Bad id"}]})
    assert status == 400 and "id" in body["error"]


def test_session_resume_and_fresh(lab: server_mod.LabServer, tmp_path: Path) -> None:
    import shutil

    if not (shutil.which("tar") and shutil.which("zstd")):
        pytest.skip("needs tar and zstd")
    status, body, _ = _req(lab, "POST", "/api/session/resume", {})
    assert status == 400 and "No snapshots" in body["error"]
    assert _req(lab, "POST", "/api/session/resume", {"name": 3})[0] == 400
    src = tmp_path / "scratch" / "src"
    (src / "proj").mkdir()
    (src / "proj" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _req(lab, "POST", "/api/session/tabs", {"tabs": [{"id": "chat"}], "active": "chat"})
    _, body, _ = _req(lab, "POST", "/api/snapshots", {"name": "s1"})
    assert lab.runner.wait(lab.runner.get(body["job"]["id"]), timeout=30)
    shutil.rmtree(src / "proj")
    status, body, _ = _req(lab, "POST", "/api/session/resume", {})  # newest
    assert status == 202 and body["job"]["label"] == "Resume s1"
    job = lab.runner.get(body["job"]["id"])
    assert lab.runner.wait(job, timeout=30) and job.state == "ok"
    assert (src / "proj" / "a.py").is_file()
    assert job.to_dict()["result"]["tabs"]["source"] == "snapshot:s1"
    _, tabs, _ = _req(lab, "GET", "/api/session/tabs")
    assert tabs["source"] == "snapshot:s1" and tabs["active"] == "chat"

    status, body, _ = _req(lab, "POST", "/api/session/fresh")
    assert status == 200 and body["choice"] == "fresh"
    _, state, _ = _req(lab, "GET", "/api/state")
    assert all(s["id"] != "resume" for s in state["onboarding"]["steps"])


def test_snapshot_dir_option(lab: server_mod.LabServer, tmp_path: Path) -> None:
    target = tmp_path / "projects" / "g" / "snaps"
    status, body, _ = _req(lab, "POST", "/api/workspace/options", {"snapshot_dir": str(target)})
    assert status == 200 and body["snapshot_dir"] == str(target)
    status, body, _ = _req(lab, "POST", "/api/workspace/options", {"reset_snapshot_dir": True})
    assert status == 200 and body["snapshot_dir"] is None


def test_refuses_non_loopback_bind() -> None:
    from canfar_lab.errors import LabError

    with pytest.raises(LabError, match="loopback"):
        server_mod.make_server(host="0.0.0.0", port=0, token=TOKEN)


def test_token_file_is_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANFAR_LAB_WEB_TOKEN", TOKEN)
    path = tmp_path / "run" / "lab-web.token"
    assert server_mod.resolve_token(path) == TOKEN
    assert path.read_text().strip() == TOKEN
    assert path.stat().st_mode & 0o777 == 0o600
    import os

    assert "CANFAR_LAB_WEB_TOKEN" not in os.environ  # child jobs never see it
    assert len(server_mod.resolve_token(None)) > 30


def test_forwarded_prefix_cannot_point_base_at_another_host(lab: server_mod.LabServer) -> None:
    _, page, _ = _req(lab, "GET", "/", headers={"X-Forwarded-Prefix": "//evil.example"})
    assert "evil.example" not in page and "<base" not in page
    _, page, _ = _req(lab, "GET", "/", headers={"X-Forwarded-Prefix": "/session/contrib/a1/lab"})
    assert '<base href="/session/contrib/a1/lab/">' in page


def test_login_token_is_redacted_in_the_log(
    lab: server_mod.LabServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines: list[str] = []
    monkeypatch.setattr(
        server_mod.os, "write", lambda _fd, data: lines.append(data.decode()) or len(data)
    )
    handler = server_mod.LabHandler.__new__(server_mod.LabHandler)
    handler.client_address = ("127.0.0.1", 1)
    handler.server = lab
    handler.log_message('"%s" %s', f"GET /?token={TOKEN} HTTP/1.1", "303")
    assert TOKEN not in lines[0] and "token=<redacted>" in lines[0]


@pytest.mark.parametrize(
    "body",
    [{"include_dsh": "false"}, {"name": 5}, {"op": "cluster_start"}, {"overwrite": 1}],
)
def test_bad_snapshot_bodies_are_400(lab: server_mod.LabServer, body: dict[str, Any]) -> None:
    status, reply, _ = _req(lab, "POST", "/api/snapshots", body)
    if "op" in body:  # unknown keys are ignored, never passed through
        assert status in (202, 400) and lab.runner.latest().kind != "cluster"  # type: ignore[union-attr]
    else:
        assert status == 400, reply


def test_negative_content_length_is_rejected(lab: server_mod.LabServer) -> None:
    conn = http.client.HTTPConnection("127.0.0.1", lab.server_address[1], timeout=5)
    conn.putrequest("POST", "/api/snapshots")
    for k, v in {
        "Authorization": f"Bearer {TOKEN}",
        "X-Canfar-Lab": "1",
        "Content-Length": "-1",
    }.items():
        conn.putheader(k, v)
    conn.endheaders()
    assert conn.getresponse().status == 400


def test_workspace_routes(lab: server_mod.LabServer, tmp_path: Path) -> None:
    status, body, _ = _req(lab, "GET", "/api/workspace")
    assert status == 200 and body["code_dir"]["mode"] == "scratch" and body["ephemeral"]
    status, body, _ = _req(lab, "POST", "/api/workspace/code-dir", {"mode": "home"})
    assert status == 200 and body["changed"] and body["new"].endswith("/src")
    assert body["restart_supported"] is False
    status, body, _ = _req(
        lab, "POST", "/api/workspace/code-dir", {"mode": "custom", "path": "/etc/x"}
    )
    assert status == 400 and "/etc" in body["error"]
    status, body, _ = _req(lab, "POST", "/api/workspace/options", {"interval_min": "10"})
    assert status == 400
    status, body, _ = _req(
        lab, "POST", "/api/workspace/options", {"autosave": False, "restore_at_start": "ask"}
    )
    assert status == 200 and body["autosave"]["enabled"] is False
    _, state, _ = _req(lab, "GET", "/api/state")
    assert state["workspace"]["restore_at_start"] == "ask"
    assert state["code"]["ephemeral"] is False


def test_code_dir_change_can_copy_projects(lab: server_mod.LabServer, tmp_path: Path) -> None:
    src = tmp_path / "scratch" / "src"
    (src / "proj").mkdir()
    (src / "proj" / "a.py").write_text("x = 1\n", encoding="utf-8")
    dest = tmp_path / "elsewhere"
    status, body, _ = _req(
        lab, "POST", "/api/workspace/code-dir", {"mode": "custom", "path": str(dest), "copy": True}
    )
    assert status == 200 and body["job"]["kind"] == "copy_projects"
    assert lab.runner.wait(lab.runner.get(body["job"]["id"]), timeout=30)
    assert (dest / "proj" / "a.py").is_file()


def test_restart_needs_image_support(
    lab: server_mod.LabServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CANFAR_LAB_RESTART_FILE", raising=False)
    status, body, _ = _req(lab, "POST", "/api/workspace/restart")
    assert status == 400 and "cannot restart" in body["error"]
    flag = tmp_path / "state" / "restart"
    monkeypatch.setenv("CANFAR_LAB_RESTART_FILE", str(flag))
    status, body, _ = _req(lab, "POST", "/api/workspace/restart")
    assert status == 200 and flag.is_file()


def test_wrong_token_says_how_to_get_in(lab: server_mod.LabServer) -> None:
    status, body, _ = _req(lab, "GET", "/api/state", token="wrong")
    assert status == 401 and "?token=" in body["hint"]


def test_non_ascii_token_is_a_401_not_a_crash(lab: server_mod.LabServer) -> None:
    # hmac.compare_digest raises TypeError on non-ASCII str; that dropped the connection.
    assert _req(lab, "GET", "/?token=%C3%A9t%C3%A9", token=None)[0] == 401
    assert server_mod._same("été", TOKEN) is False
    assert server_mod._same(TOKEN, TOKEN) is True


def test_sse_bad_from_is_400(lab: server_mod.LabServer) -> None:
    job = lab.runner.start("t", "test", lambda _j: {"ok": True})
    lab.runner.wait(job, timeout=5)
    status, body, _ = _req(lab, "GET", f"/api/jobs/{job.id}/events?from=abc")
    assert status == 400 and "line numbers" in body["error"]


def test_unreadable_project_does_not_break_state(
    lab: server_mod.LabServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.session import snapshots

    def _denied(_src: Path) -> list[dict[str, Any]]:
        raise PermissionError(13, "Permission denied", "/scratch/src/theirs/.git")

    monkeypatch.setattr(snapshots, "repo_summary", _denied)
    status, body, _ = _req(lab, "GET", "/api/state")
    assert status == 200 and body["code"]["repos"] == []


def _raw_exchange(srv: server_mod.LabServer, *requests: bytes) -> bytes:
    """Send requests on one keep-alive connection; return everything read back."""
    import socket
    import time

    conn = socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=2)
    out = b""
    try:
        for request in requests:
            conn.sendall(request)
            time.sleep(0.2)
        while True:
            try:
                chunk = conn.recv(65536)
            except TimeoutError:
                break
            if not chunk:
                break
            out += chunk
    finally:
        conn.close()
    return out


def test_refused_write_does_not_leave_its_body_on_the_connection(
    lab: server_mod.LabServer, tmp_path: Path
) -> None:
    """A 403 before the body is read must not parse the body as the next request.

    The leftover bytes broke the client's next request on a keep-alive
    connection and were written to the log (for /api/keys, the key itself).
    """
    log = tmp_path / "web.log"
    fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    lab.runner.log_fd = fd
    secret = b'{"value": "sk-not-a-real-key"}'
    refused = (
        b"POST /api/keys/OPENAI_API_KEY HTTP/1.1\r\nHost: x\r\n"
        + f"Authorization: Bearer {TOKEN}\r\n".encode()
        + b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(secret)}\r\n\r\n".encode()
        + secret
    )
    follow = b"GET /api/health HTTP/1.1\r\nHost: x\r\n\r\n"
    try:
        out = _raw_exchange(lab, refused, follow)
    finally:
        os.close(fd)
    statuses = [line for line in out.split(b"\r\n") if line.startswith(b"HTTP/1.1 ")]
    assert statuses[0].startswith(b"HTTP/1.1 403")
    assert not any(s.startswith(b"HTTP/1.1 400") for s in statuses), statuses
    assert b"sk-not-a-real-key" not in log.read_bytes()


def test_oversized_body_is_not_parsed_as_requests(lab: server_mod.LabServer) -> None:
    big = b"{" + b" " * (server_mod.MAX_BODY + 10) + b"}"
    request = (
        b"POST /api/session/tabs HTTP/1.1\r\nHost: x\r\n"
        + f"Authorization: Bearer {TOKEN}\r\nX-Canfar-Lab: 1\r\n".encode()
        + f"Content-Length: {len(big)}\r\n\r\n".encode()
        + big
    )
    out = _raw_exchange(lab, request)
    statuses = [line for line in out.split(b"\r\n") if line.startswith(b"HTTP/1.1 ")]
    assert len(statuses) == 1 and statuses[0].startswith(b"HTTP/1.1 400"), statuses


def test_head_on_events_sends_no_body(lab: server_mod.LabServer) -> None:
    job = lab.runner.start("x", "x", lambda _job: {"ok": True})
    lab.runner.wait(job, 5)
    request = (
        f"HEAD /api/jobs/{job.id}/events HTTP/1.1\r\nHost: x\r\n"
        f"Authorization: Bearer {TOKEN}\r\n\r\n"
    ).encode()
    out = _raw_exchange(lab, request)
    head, _, body = out.partition(b"\r\n\r\n")
    assert head.startswith(b"HTTP/1.1 200")
    assert body == b""


def test_tabs_with_an_unhashable_active_is_a_400(lab: server_mod.LabServer) -> None:
    status, body, _ = _req(lab, "POST", "/api/session/tabs", {"tabs": [], "active": []})
    assert status == 400 and "active" in body["error"]


def test_cluster_worker_image_picker(
    lab: server_mod.LabServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Settings → Cluster: choose the pools' worker image; junk is a 400."""
    from canfar_lab.session import cluster

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_IMAGE_TAG", "26.12")
    monkeypatch.setattr(cluster, "_older_manager_running", lambda: False)
    monkeypatch.setattr(
        cluster,
        "status",
        lambda address=None: {"ok": True, "running": False, "state": "none", "message": "none"},
    )
    _, state, _ = _req(lab, "GET", "/api/cluster")
    pools = state["worker_pools"]
    assert pools["pools"][0]["image"] == "ray-worker" and not pools["configured"]
    status, body, _ = _req(lab, "POST", "/api/cluster/image", {"image": "specproc"})
    assert status == 200 and body["changed"] == ["cpu"]
    assert body["image_ref"] == "images.canfar.net/astroai/specproc:26.12"
    _, state, _ = _req(lab, "GET", "/api/cluster")
    assert state["worker_pools"]["pools"][0]["choice"] == "specproc"
    assert state["worker_pools"]["configured"]
    for bad in (
        {"image": "not an image"},
        {"image": "$(id)"},
        {"image": ""},
        {"image": 5},
        {},
        {"image": "improc", "pool": "nope"},
        {"image": "improc", "pool": 3},
    ):
        status, body, _ = _req(lab, "POST", "/api/cluster/image", bad)
        assert status == 400, bad
    _, state, _ = _req(lab, "GET", "/api/cluster")
    assert state["worker_pools"]["pools"][0]["image"] == "specproc"
    # Writes need the header like every other write.
    refused = _req(lab, "POST", "/api/cluster/image", {"image": "improc"}, write_header=False)
    assert refused[0] == 403


def test_page_has_the_worker_image_picker(lab: server_mod.LabServer) -> None:
    _, page, _ = _req(lab, "GET", "/")
    assert isinstance(page, str)
    assert 'id="cluster-workers"' in page and 'api("POST", "cluster/image"' in page
    assert "Custom image…" in page and 'aria-label="Custom worker image for pool' in page


def test_key_check_route_and_rejected_save(
    lab: server_mod.LabServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent import key_check

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CANFAR_LAB_KEY_CHECK", "1")
    answer = {"status": "invalid", "provider": "OpenAI", "message": "Incorrect API key provided"}
    monkeypatch.setattr(key_check, "check", lambda name, value, **_: dict(answer))
    status, body, _ = _req(
        lab, "POST", "/api/keys/OPENAI_API_KEY", {"value": "sk-proj-nope-0123456789"}
    )
    assert status == 400
    assert body["error"] == "OpenAI rejected this key: Incorrect API key provided"
    assert "Nothing was saved" in body["hint"]
    assert _req(lab, "POST", "/api/keys/OPENAI_API_KEY/check")[0] == 400  # nothing saved
    answer.update(status="ok", message="OpenAI accepted it.")
    assert (
        _req(lab, "POST", "/api/keys/OPENAI_API_KEY", {"value": "sk-proj-good-0123456789"})[0]
        == 200
    )
    answer.update(status="invalid", message="revoked")
    status, body, _ = _req(lab, "POST", "/api/keys/OPENAI_API_KEY/check")
    assert status == 200 and body["check"]["status"] == "invalid"
    _, state, _ = _req(lab, "GET", "/api/state")
    row = {k["key"]: k for k in state["keys"]}["OPENAI_API_KEY"]
    assert row["check"]["status"] == "invalid" and "sk-proj-good" not in json.dumps(state)
    codex = {a["id"]: a for a in state["agents"]}["codex"]
    assert codex["account"] == "a ChatGPT plan"

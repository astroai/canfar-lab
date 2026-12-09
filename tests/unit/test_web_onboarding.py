"""canfar_lab.web.onboarding: next steps for new and returning users."""

from __future__ import annotations

from typing import Any

from canfar_lab.web import onboarding


def _agent(agent_id: str, **kw: Any) -> dict[str, Any]:
    row = {
        "id": agent_id,
        "label": agent_id.title(),
        "installed": False,
        "needs_restore": False,
        "remembered": False,
        "ready": False,
        "login": agent_id,
        "keys": [{"key": "OPENROUTER_API_KEY", "present": False}],
    }
    row.update(kw)
    return row


AGENTS = ["claude", "codex", "opencode"]
NO_CODE = {"src": "/scratch/src", "entries": [], "repos": []}
SOME_CODE = {"src": "/scratch/src", "entries": ["proj"], "repos": []}
#: A Studio key, so tests about agents and code start past the Studio step.
STUDIO_KEY = {"key": "DEEPSEEK_API_KEY", "label": "DeepSeek", "present": True, "studio": True}
NO_STUDIO_KEY = {**STUDIO_KEY, "present": False}
SNAP = {"name": "friday", "created_at": "2026-11-06T17:00:00+00:00", "repos": [{"path": "proj"}]}


def _build(agents: list[dict[str, Any]] | None = None, **kw: Any) -> dict[str, Any]:
    return onboarding.build(
        agents=agents if agents is not None else [_agent(a) for a in AGENTS],
        keys=kw.pop("keys", [STUDIO_KEY]),
        snapshots=kw.pop("snapshots", []),
        code=kw.pop("code", NO_CODE),
        job=kw.pop("job", None),
        returning=kw.pop("returning", None),
    )


def _step(result: dict[str, Any], step_id: str) -> dict[str, Any]:
    return next(s for s in result["steps"] if s["id"] == step_id)


def test_new_user_is_asked_for_a_studio_key_first() -> None:
    result = _build(keys=[NO_STUDIO_KEY])
    assert result["kind"] == "new" and result["next"] == "studio"
    studio = _step(result, "studio")
    assert studio["action"] == {"label": "Add a key", "focus": "keys"}
    assert "DeepSeek" in studio["detail"]
    agents = _step(result, "agents")
    assert agents["status"] == "optional"  # Terminal agents never block
    assert agents["action"] == {
        "label": "Install Opencode",
        "op": "install_agent",
        "agent": "opencode",
    }
    assert [s["id"] for s in result["steps"]] == ["studio", "agents", "code"]  # no sign-in yet
    assert _step(result, "code")["status"] == "optional"
    assert "Welcome to CANFAR Studio" in result["headline"]


def test_returning_user_gets_the_resume_card_first() -> None:
    agents = [_agent("claude", remembered=True, needs_restore=True), _agent("codex")]
    snap = {
        **SNAP,
        "summary": {
            "repos": 2,
            "branches": ["main", "fix-io"],
            "envs": 2,
            "chats": 12,
            "tabs": 4,
        },
    }
    result = _build(agents, snapshots=[snap])
    assert result["kind"] == "returning" and "Welcome back" in result["headline"]
    first = result["steps"][0]
    assert first["id"] == "resume" and first["status"] == "todo" and result["next"] == "resume"
    assert first["title"] == "Pick up where you left off"
    assert first["detail"].startswith(
        "Saved on 6 Nov: 2 repos (main, fix-io), 2 environments, 12 chats and 4 tabs."
    )
    assert first["action"] == {"label": "Resume", "op": "resume", "name": "friday"}
    assert first["more"] == {"label": "Start fresh", "op": "start_fresh"}
    assert _step(result, "agents")["action"]["op"] == "restore_agents"
    code = _step(result, "code")  # one offer, not two
    assert code["status"] == "optional" and "action" not in code
    assert "Resume (above)" in code["detail"]
    assert result["pending"] == 2


def test_resume_card_after_the_choice() -> None:
    def build(resume: dict[str, Any] | None, **kw: Any) -> dict[str, Any]:
        return onboarding.build(
            agents=[_agent("opencode", installed=True, ready=True)],
            keys=[STUDIO_KEY],
            snapshots=[SNAP],
            code=kw.get("code", NO_CODE),
            returning=True,
            resume=resume,
        )

    fresh = build({"choice": "fresh"})
    assert fresh["steps"][0]["id"] != "resume"
    code = _step(fresh, "code")
    assert code["action"]["op"] == "restore_snapshot"  # still reachable, not pushed
    done = build({"choice": "resumed", "name": "friday"})
    assert done["steps"][0] == {
        "id": "resume",
        "title": "Pick up where you left off",
        "status": "done",
        "detail": "Resumed “friday”.",
    }
    busy = build(None, code=SOME_CODE)  # work already here: offer, do not block
    assert busy["steps"][0]["status"] == "optional" and busy["ready"]


def test_resume_contents_falls_back() -> None:
    assert onboarding.resume_contents({}) == "your saved work"
    assert onboarding.resume_contents({"summary": {"projects": 1}}) == "1 project"
    many = {"summary": {"repos": 5, "branches": ["a", "b", "c", "d"]}}
    assert onboarding.resume_contents(many) == "5 repos (a, b, c…)"


def test_not_returning_means_no_resume_card() -> None:
    result = _build(snapshots=[SNAP], returning=False)
    assert all(s["id"] != "resume" for s in result["steps"])


def test_startup_job_shows_running_steps() -> None:
    agents = [_agent("claude", remembered=True, needs_restore=True)]
    job = {"state": "running", "kind": "startup"}
    result = _build(agents, snapshots=[SNAP], job=job)
    assert _step(result, "agents")["status"] == "running"
    assert _step(result, "resume")["status"] == "running"
    assert _step(result, "code")["status"] == "optional"
    assert "action" not in _step(result, "agents")


def test_first_install_keeps_new_user_greeting() -> None:
    """kind is fixed at server start: installing an agent is not "welcome back"."""
    agents = [_agent("opencode", installed=True, remembered=True)]
    assert _build(agents, keys=[NO_STUDIO_KEY])["kind"] == "returning"  # inferred from state
    result = _build(agents, returning=False)
    assert result["kind"] == "new" and "Welcome to CANFAR Studio" in result["headline"]
    assert result["next"] == "signin"


def test_sign_in_step_names_login_command() -> None:
    agents = [_agent("claude", installed=True, remembered=True)]
    signin = _step(_build(agents), "signin")
    assert signin["status"] == "todo" and signin["command"] == "claude"
    assert "`claude`" in signin["detail"] and "OPENROUTER_API_KEY" in signin["detail"]
    assert signin["action"]["focus"] == "agents"


def test_sign_in_step_uses_provider_labels_and_skips_key_for_login_only_agent() -> None:
    keys = [
        {"key": "OPENAI_API_KEY", "label": "OpenAI", "present": False},
        {"key": "OPENROUTER_API_KEY", "label": "OpenRouter", "present": False},
    ]
    codex = [_agent("codex", installed=True, keys=keys)]
    assert "(OpenAI or OpenRouter)" in _step(_build(codex), "signin")["detail"]
    grok = [_agent("cursor", installed=True, login="agent login", keys=[])]
    signin = _step(_build(grok), "signin")
    assert "`agent login`" in signin["detail"] and "API key" not in signin["detail"]
    assert "action" not in signin


def test_ready_when_agent_ready_and_code_saved() -> None:
    agents = [_agent("claude", installed=True, remembered=True, ready=True)]
    result = _build(agents, code=SOME_CODE, snapshots=[SNAP])
    assert result["ready"] and result["next"] is None and result["pending"] == 0
    assert _step(result, "code")["action"]["op"] == "save_snapshot"


def test_unsaved_code_nudges_but_does_not_block() -> None:
    agents = [_agent("claude", installed=True, ready=True)]
    code = _step(_build(agents, code=SOME_CODE), "code")
    assert code["status"] == "optional" and "not saved yet" in code["detail"]


def test_code_counts_as_saved_only_by_a_snapshot_from_this_session() -> None:
    ready_agent = [_agent("opencode", installed=True, remembered=True, ready=True)]
    started = 1_800_000_000.0  # 2027-01-15; SNAP is from 2026-11-06
    old = onboarding.build(
        agents=ready_agent, keys=[STUDIO_KEY], snapshots=[SNAP], code=SOME_CODE, started_at=started
    )
    code = _step(old, "code")
    assert code["status"] == "optional" and code["action"]["op"] == "save_snapshot"
    assert "lost when the session ends" in code["detail"]
    assert old["ready"] and "Save your code" in old["headline"]
    fresh = {**SNAP, "created_at": "2027-01-15T08:00:00+00:00"}
    new = onboarding.build(
        agents=ready_agent,
        keys=[STUDIO_KEY],
        snapshots=[fresh],
        code=SOME_CODE,
        started_at=started,
    )
    assert _step(new, "code")["status"] == "done"
    assert "Switch to the Chat tab" in new["headline"]


def test_running_job_labels_match_the_action() -> None:
    agents = [_agent("opencode", installed=True)]
    for verb, word in (("install", "Installing"), ("update", "Updating"), ("remove", "Removing")):
        job = {"state": "running", "kind": f"agent:{verb}"}
        assert _step(_build(agents, job=job), "agents")["detail"] == f"{word}…"


def test_startup_without_restore_code_does_not_claim_a_restore() -> None:
    job = {"state": "running", "kind": "startup"}
    result = onboarding.build(
        agents=[_agent(a) for a in AGENTS],
        keys=[],
        snapshots=[SNAP],
        code=NO_CODE,
        job=job,
        restore_code=False,
    )
    assert _step(result, "resume")["status"] == "todo"


def test_code_step_names_the_projects() -> None:
    code = {"src": "/scratch/src", "entries": ["torchfits", "zensus", "pensus"], "repos": []}
    detail = _step(_build(code=code), "code")["detail"]
    assert detail.startswith("torchfits, zensus and pensus in /scratch/src")
    many = {**code, "entries": [f"p{i}" for i in range(7)]}
    assert "p0, p1, p2, p3 and 3 more" in _step(_build(code=many), "code")["detail"]


def test_returning_agents_are_got_ready_not_reinstalled() -> None:
    agents = [_agent("claude", remembered=True, needs_restore=True)]
    step = _step(_build(agents), "agents")
    assert step["action"] == {"label": "Get ready", "op": "restore_agents"}
    assert "latest version" in step["detail"] and "reinstall" not in step["detail"].lower()
    running = _step(_build(agents, job={"state": "running", "kind": "startup"}), "agents")
    assert running["detail"] == "Getting Claude ready (latest version)…"


def test_image_installed_agents_do_not_make_a_new_user_returning() -> None:
    """The Studio image ships agents on PATH: installed alone is not "welcome back"."""
    agents = [_agent("opencode", installed=True), _agent("claude", installed=True)]
    assert _build(agents, keys=[NO_STUDIO_KEY])["kind"] == "new"
    signed = [_agent("claude", installed=True, signed_in=True)]
    assert _build(signed, keys=[NO_STUDIO_KEY])["kind"] == "returning"
    copies = [_agent("claude", home_copies=[{"path": "~/.local/bin/claude"}])]
    assert _build(copies, keys=[NO_STUDIO_KEY])["kind"] == "returning"

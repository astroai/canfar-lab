"""What a person needs to do next in this session, as a short checklist.

Pure function of the Lab state, so every case is unit-testable:

0. **Pick up where you left off** — for a returning user with a snapshot,
   first: one click resumes code, environments, chats and tabs.
1. **Chat** — a model key, so the Chat tab can answer.
2. **Agents** — reinstall the ones a returning user had (automatic when the
   server starts with ``--restore``). New Terminal agents are optional.
3. **Sign in** — an installed agent with neither a login file nor a key.
4. **Your code** — restore the latest snapshot into an empty ``$SCRATCH/src``,
   start a project, or (once there is code) save it before the session ends.

Each step has ``status`` ``done`` | ``todo`` | ``running`` | ``optional`` and
at most one ``action`` the page renders as a single button. ``next`` names
the first step still to do; when it is ``None`` the session is ready.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

#: Suggested to someone with no Terminal agent: it runs free models with no key.
SUGGESTED_AGENT = "opencode"


def _names(rows: list[dict[str, Any]]) -> str:
    labels = [str(r["label"]) for r in rows]
    if len(labels) <= 2:
        return " and ".join(labels)
    return ", ".join(labels[:-1]) + f" and {labels[-1]}"


def _list(names: list[str], limit: int = 4, *, conj: str = "and") -> str:
    """``a``, ``a and b``, ``a, b and c``, ``a, b, c, d and 3 more`` (or ``or``)."""
    if len(names) > limit:
        return ", ".join(names[:limit]) + f" and {len(names) - limit} more"
    if len(names) <= 2:
        return f" {conj} ".join(names)
    return ", ".join(names[:-1]) + f" {conj} {names[-1]}"


def _job_kind(job: dict[str, Any] | None) -> str:
    if job and job.get("state") == "running":
        return str(job.get("kind") or "")
    return ""


def _studio_step(keys: list[dict[str, Any]]) -> dict[str, Any]:
    step: dict[str, Any] = {"id": "studio", "title": "Chat"}
    usable = [k for k in keys if k.get("studio")]

    def rejected(k: dict[str, Any]) -> bool:
        return (k.get("check") or {}).get("status") == "invalid"

    have = [str(k["label"]) for k in usable if k["present"] and not rejected(k)]
    bad = [str(k["label"]) for k in usable if k["present"] and rejected(k)]
    if not have and bad:
        return {
            **step,
            "status": "todo",
            "detail": f"The provider rejected your {_list(bad)} key. Paste a working key, "
            "or another provider's key.",
            "action": {"label": "Fix the key", "focus": "keys"},
        }
    if have:
        return {
            **step,
            "status": "done",
            "detail": f"Chat can use your {_list(have)} key. Pick the model at the "
            "bottom of the chat box.",
        }
    labels = _list([str(k["label"]) for k in usable], limit=6, conj="or")
    return {
        **step,
        "status": "todo",
        "detail": f"Chat needs one API key: {labels}. DeepSeek is the cheapest to start with.",
        "action": {"label": "Add a key", "focus": "keys"},
    }


def _with_local_model(
    step: dict[str, Any], local: dict[str, Any] | None, running: str
) -> dict[str, Any]:
    """Chat step plus the opt-in local model (see :mod:`canfar_lab.local_model`)."""
    if not local:
        return step
    name = local.get("model") or "the local model"
    if running == "local_model":
        return {**step, "status": "running", "detail": f"Getting {name} ready…"}
    if local.get("enabled"):
        return {
            **step,
            "status": "done",
            "detail": f"Chat uses {name} on this session's CPU: private and free, but slower "
            "and weaker than a provider model. Add a key any time for a stronger one.",
            "more": {"label": "Stop using it", "op": "local_model_off"},
        }
    if step["status"] != "todo" or not local.get("available"):
        return step
    return {
        **step,
        "detail": f"{step['detail']} No key? Use a free local model ({name}): it runs on "
        "this session's CPU, private but slower.",
        "more": {"label": "Use a free local model", "op": "local_model"},
    }


def _agents_step(agents: list[dict[str, Any]], running: str) -> dict[str, Any]:
    installed = [a for a in agents if a["installed"]]
    missing = [a for a in agents if a["needs_restore"]]
    step: dict[str, Any] = {"id": "agents", "title": "Coding agents"}
    if running in ("restore", "startup"):
        return {
            **step,
            "status": "running",
            "detail": f"Getting {_names(missing)} ready (latest version)…"
            if missing
            else "Getting your agents ready…",
        }
    if running.startswith("agent:"):
        verb = running.split(":", 1)[1]
        doing = {"update": "Updating", "remove": "Removing", "setup": "Setting up"}
        return {**step, "status": "running", "detail": f"{doing.get(verb, 'Installing')}…"}
    if missing:
        return {
            **step,
            "status": "todo",
            "detail": f"You used {_names(missing)} last time. Get them ready at the latest "
            "version; logins and settings are kept.",
            "action": {"label": "Get ready", "op": "restore_agents"},
        }
    if installed:
        return {**step, "status": "done", "detail": f"{_names(installed)} installed."}
    suggested = next((a for a in agents if a["id"] == SUGGESTED_AGENT), agents[0])
    return {
        **step,
        "status": "optional",
        "detail": "Optional: a coding agent for the Terminal tab (Claude Code, Codex, …) "
        f"with your own subscription or key. {suggested['label']} has free models.",
        "action": {
            "label": f"Install {suggested['label']}",
            "op": "install_agent",
            "agent": suggested["id"],
        },
        "more": {"label": "See all agents", "focus": "agents"},
    }


def _signin_step(agents: list[dict[str, Any]]) -> dict[str, Any] | None:
    installed = [a for a in agents if a["installed"]]
    if not installed:
        return None
    step: dict[str, Any] = {"id": "signin", "title": "Sign in"}
    # "unknown": the agent may hold a login the Lab cannot see (keyring), so
    # the checklist does not nag about it; its card says how to sign in.
    waiting = [
        a
        for a in installed
        if (a.get("connection") or ("key" if a["ready"] else "none")) in ("none", "bad-key")
    ]
    if not waiting:
        return {**step, "status": "done", "detail": "Every installed agent has a key or a sign-in."}
    first = waiting[0]
    # The provider names the key list shows (same rows), e.g. "OpenAI or OpenRouter".
    keys = list(dict.fromkeys(k.get("label") or k["key"] for k in first["keys"]))
    rejected = [k for k in first["keys"] if (k.get("check") or {}).get("status") == "invalid"]
    if rejected:
        bad = rejected[0]
        detail = (
            f"{bad.get('label') or bad['key']} rejected the saved key: "
            f"{(bad.get('check') or {}).get('message') or 'invalid key'}. Paste a new one, "
            f"or run `{first['login']}` in the Terminal tab."
        )
    else:
        detail = f"Paste an API key ({' or '.join(keys)})" if keys else ""
        detail += (
            f", or run `{first['login']}` in the Terminal tab and follow the sign-in link."
            if keys
            else f"Run `{first['login']}` in the Terminal tab and follow the sign-in link."
        )
    out = {
        **step,
        "status": "todo",
        "detail": detail,
        "agent": first["id"],
        "command": first["login"],
    }
    if keys:
        out["action"] = {"label": "Add a key", "focus": "agents", "item": first["id"]}
    return out


def _saved_since(snapshot: dict[str, Any] | None, started_at: float | None) -> bool:
    """Was *snapshot* taken during this session (at or after *started_at*)?"""
    if snapshot is None:
        return False
    if started_at is None:
        return True
    try:
        taken = datetime.fromisoformat(str(snapshot.get("created_at"))).timestamp()
    except (TypeError, ValueError):
        return False
    return taken >= int(started_at)  # created_at has whole-second precision


# --------------------------------------------------------------------------
# Resume (session snapshots). Kept in one block to ease merges.
# --------------------------------------------------------------------------


def _count(n: int, word: str) -> str:
    return f"{n} {word if n == 1 else word + 's'}"


def resume_contents(snapshot: dict[str, Any]) -> str:
    """'3 repos (main, dev, fix-io), 2 environments, 12 chats and 4 tabs'."""
    info = snapshot.get("summary") or {}
    bits: list[str] = []
    if info.get("repos"):
        branches = list(dict.fromkeys(info.get("branches") or []))
        shown = ", ".join(branches[:3]) + ("…" if len(branches) > 3 else "")
        bits.append(_count(int(info["repos"]), "repo") + (f" ({shown})" if shown else ""))
    elif info.get("projects"):
        bits.append(_count(int(info["projects"]), "project"))
    if info.get("envs"):
        bits.append(_count(int(info["envs"]), "environment"))
    if info.get("chats"):
        bits.append(_count(int(info["chats"]), "chat"))
    if info.get("tabs"):
        bits.append(_count(int(info["tabs"]), "tab"))
    return _list(bits, limit=4) if bits else "your saved work"


def _resume_step(
    snapshots: list[dict[str, Any]],
    running: str,
    resume: dict[str, Any] | None,
    *,
    startup_resumes: bool,
    urgent: bool = True,
) -> dict[str, Any] | None:
    """The first card for a returning user: one click resumes the latest snapshot."""
    latest = snapshots[0] if snapshots else None
    step: dict[str, Any] = {"id": "resume", "title": "Pick up where you left off"}
    if running == "snapshot_restore" or startup_resumes:
        return {**step, "status": "running", "detail": "Resuming your last session…"}
    if resume is not None:
        if resume.get("choice") != "resumed":
            return None
        return {**step, "status": "done", "detail": f"Resumed “{resume.get('name')}”."}
    if latest is None:
        return None
    return {
        **step,
        # Not urgent when the user chose "start empty" or already has work here.
        "status": "todo" if urgent else "optional",
        "detail": f"Saved {_when(latest.get('created_at'))}: {resume_contents(latest)}. "
        "Resume brings the code back at those branches with unpushed work, rebuilds the "
        "environments, and reopens chats and tabs. Files already in this session are kept.",
        "action": {"label": "Resume", "op": "resume", "name": latest["name"]},
        "more": {"label": "Start fresh", "op": "start_fresh"},
    }


def _code_step(
    code: dict[str, Any],
    snapshots: list[dict[str, Any]],
    running: str,
    *,
    started_at: float | None = None,
    restore_code: bool = True,
    offer_resume: bool = False,
) -> dict[str, Any]:
    step: dict[str, Any] = {"id": "code", "title": "Your code"}
    latest = snapshots[0] if snapshots else None
    if latest and offer_resume and not code["entries"]:
        # The resume card above says it all; this step only offers the other way in.
        return {
            **step,
            "status": "optional",
            "detail": "Resume (above) brings your code back. Or start from a repository: run "
            "`canfar lab clone OWNER/REPO` in the Terminal tab.",
            "command": "canfar lab clone OWNER/REPO",
        }
    startup_restores = running == "startup" and restore_code and latest and not code["entries"]
    if running == "snapshot_restore" or startup_restores:
        return {**step, "status": "running", "detail": "Restoring your saved work…"}
    if running == "snapshot_save":
        return {**step, "status": "running", "detail": "Saving to /arc…"}
    where_more = {"label": "Change where code lives", "focus": "code", "item": "where"}
    if not code.get("ephemeral", True):
        # ~/src or a custom /arc folder: nothing to save or restore.
        if code["entries"]:
            return {
                **step,
                "status": "done",
                "detail": f"{_list(code['entries'])} in {code['src']}, kept between sessions.",
                "more": where_more,
            }
        return {
            **step,
            "status": "optional",
            "detail": f"Your code lives in {code['src']} and is kept between sessions. "
            "Start from a repository: run `canfar lab clone OWNER/REPO` in the Terminal tab, "
            "or `canfar lab init NAME` for a new project.",
            "command": "canfar lab clone OWNER/REPO",
            "more": where_more,
        }
    autosave = code.get("autosave") or {}
    auto_on = bool(autosave.get("enabled"))
    every = autosave.get("interval_min") or 30
    if code["entries"]:
        where = f"{_list(code['entries'])} in {code['src']}"
        saved = _saved_since(latest, started_at)
        if auto_on:
            last = (
                f" Last saved {_when(latest.get('created_at'))}."
                if latest
                else " The first save happens soon."
            )
            return {
                **step,
                "status": "done",
                "detail": f"{where}. Saved to /arc every {every} min and, time "
                f"allowing, when the session ends.{last}",
                "action": {"label": "Save now", "op": "save_snapshot"},
                "more": where_more,
            }
        if saved and latest:
            when = _when(latest.get("created_at"))
            detail = f"{where}. Saved this session as “{latest['name']}” ({when})."
        elif latest:
            detail = (
                f"{where}. Last saved {_when(latest.get('created_at'))} as “{latest['name']}”; "
                "anything changed since is lost when the session ends."
            )
        else:
            detail = f"{where}, not saved yet. $SCRATCH is wiped when the session ends."
        return {
            **step,
            "status": "done" if saved else "optional",
            "detail": detail,
            "action": {"label": "Save now", "op": "save_snapshot"},
            "more": {"label": "Turn on automatic saves", "focus": "code", "item": "autosave"},
        }
    if latest:
        repos = [str(r.get("path")) for r in latest.get("repos") or []]
        what = f" ({', '.join(repos[:4])}{'…' if len(repos) > 4 else ''})" if repos else ""
        return {
            **step,
            # "Start empty" was a choice: offer the restore, do not nag about it.
            "status": "optional" if code.get("restore_at_start") == "never" else "todo",
            "detail": f"Pick up where you left off: “{latest['name']}”, "
            f"saved {_when(latest.get('created_at'))}{what}.",
            "action": {
                "label": "Restore my work",
                "op": "restore_snapshot",
                "name": latest["name"],
            },
            "more": {"label": "Pick another snapshot", "focus": "code"},
        }
    saves = " It is saved to /arc automatically." if auto_on else " Save it here before you leave."
    return {
        **step,
        "status": "optional",
        "detail": f"Code lives in {code['src'] or '$SCRATCH/src'} (fast; wiped when the "
        "session ends). Start from a repository: run `canfar lab clone OWNER/REPO` in the "
        f"Terminal tab, or `canfar lab init NAME` for a new project.{saves}",
        "command": "canfar lab clone OWNER/REPO",
        "more": where_more,
    }


def _when(raw: object, now: float | None = None) -> str:
    """'today at 14:05 UTC', 'yesterday at 09:30 UTC', 'on 6 Nov' — not raw ISO."""
    import time
    from datetime import datetime

    try:
        at = datetime.fromisoformat(str(raw)).astimezone(UTC)
    except ValueError:
        return str(raw or "?")
    today = datetime.fromtimestamp(now if now is not None else time.time(), UTC).date()
    days = (today - at.date()).days
    clock = at.strftime("%H:%M UTC")
    if days == 0:
        return f"today at {clock}"
    if days == 1:
        return f"yesterday at {clock}"
    return f"on {at.day} {at.strftime('%b %Y' if at.year != today.year else '%b')}"


def is_returning(
    *,
    agents: list[dict[str, Any]],
    keys: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
) -> bool:
    """Anything left by an earlier session: a snapshot, a remembered agent, a key.

    An agent that is merely installed does not count: the image ships some on
    PATH, and a brand-new user would be greeted with "Welcome back".
    """
    return bool(
        snapshots
        or any(a.get("remembered") or a.get("signed_in") or a.get("home_copies") for a in agents)
        or any(k["present"] for k in keys)
    )


def build(
    *,
    agents: list[dict[str, Any]],
    keys: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    code: dict[str, Any],
    job: dict[str, Any] | None = None,
    returning: bool | None = None,
    started_at: float | None = None,
    restore_code: bool = True,
    local_model: dict[str, Any] | None = None,
    resume: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Onboarding steps for the Lab page (see module docstring).

    *returning* is decided once, when the server starts (see
    :func:`is_returning`); otherwise a new user's first install would turn
    the greeting into "Welcome back". ``None`` infers it from the state given.
    *started_at* (epoch seconds) is when this session's Lab started: code
    counts as saved only by a snapshot taken since then. *restore_code* says
    whether the startup job brings code back. *resume* is this session's
    answer to the resume card (``{"choice": "resumed"|"fresh", ...}``).
    """
    running = _job_kind(job)
    if returning is None:
        returning = is_returning(agents=agents, keys=keys, snapshots=snapshots)
    steps: list[dict[str, Any]] = []
    resume_step = None
    if returning:
        # Mirrors server.startup_job: it resumes only into a fresh code folder.
        startup_resumes = bool(
            running == "startup"
            and restore_code
            and snapshots
            and resume is None
            and code.get("restore_at_start", "latest") == "latest"
            and not (code.get("ephemeral", True) and code["entries"])
        )
        busy_here = bool(code.get("ephemeral", True) and code["entries"])
        resume_step = _resume_step(
            snapshots,
            running,
            resume,
            startup_resumes=startup_resumes,
            urgent=code.get("restore_at_start") != "never" and not busy_here,
        )
    if resume_step is not None:
        steps.append(resume_step)
    steps += [
        _with_local_model(_studio_step(keys), local_model, running),
        _agents_step(agents, running),
    ]
    signin = _signin_step(agents)
    if signin:
        steps.append(signin)
    steps.append(
        _code_step(
            code,
            snapshots,
            running,
            started_at=started_at,
            restore_code=restore_code,
            offer_resume=bool(resume_step and resume_step["status"] != "done"),
        )
    )
    if code.get("restart_needed"):
        live = code.get("live_src") or "the old folder"
        restart: dict[str, Any] = {
            "id": "restart",
            "title": "Open your new code folder",
            "status": "todo",
            "detail": f"Open tabs still use {live}.",
        }
        if code.get("restart_supported"):
            restart["action"] = {"label": "Restart tools now", "op": "restart_tools"}
        else:
            restart["detail"] += " Start a new session to switch."
        steps.append(restart)
    pending = [s for s in steps if s["status"] in ("todo", "running")]
    ready = not pending
    unsaved = (
        steps[-1]["status"] == "optional" and bool(code["entries"]) and code.get("ephemeral", True)
    )
    if ready and unsaved:
        headline = "You're all set. Save your code here before you leave."
    elif ready:
        headline = "You're all set. Switch to the Chat tab to start."
    elif returning:
        headline = "Welcome back. A couple of things to get this session ready."
    else:
        headline = "Welcome to CANFAR Studio. A couple of steps and you're coding."
    return {
        "kind": "returning" if returning else "new",
        "headline": headline,
        "ready": ready,
        "pending": len(pending),
        "next": pending[0]["id"] if pending else None,
        "steps": steps,
    }

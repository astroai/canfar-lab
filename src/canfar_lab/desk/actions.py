"""Desk action API handlers (behind the loopback token).

The dock talks to these through ``POST /__desk/action/<name>``. Every handler
returns a JSON-able dict; failures use ``{"ok": false, "error": …}`` for
expected states (no session, no auth) and raise :class:`LabError` for bad
input.
"""

from __future__ import annotations

import json
import os
import subprocess
import time as time_mod
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any

from canfar_lab.config.settings import get_settings
from canfar_lab.desk import apps
from canfar_lab.desk import state as state_mod
from canfar_lab.errors import LabError
from canfar_lab.sync import arc_data
from canfar_lab.sync import bus as bus_mod
from canfar_lab.sync.catalog import load_catalog
from canfar_lab.sync.engine import SyncEngine

STATE_CACHE_SECONDS = 5.0


def _run_canfar(args: list[str]) -> tuple[int, str, str]:
    """Run ``canfar`` and return ``(code, stdout, stderr)``."""
    try:
        proc = subprocess.run(
            ["canfar", *args],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout or "", proc.stderr or ""


class DeskActions:
    def __init__(
        self,
        *,
        root: Path,
        home: Path | None = None,
        settings=None,  # noqa: ANN001 — LabSettings
        opener: Callable[[str], bool] = webbrowser.open,
        ops_factory=None,  # noqa: ANN001 — callable → CanfarOps
        engine_factory=None,  # noqa: ANN001 — callable(SyncEngine)
        canfar_run: Callable[[list[str]], tuple[int, str, str]] | None = None,
        dsh_bin: str | None = None,
        dsh_spec: str | None = None,
        release=None,  # noqa: ANN001 — dsh_release.Release
        say=None,  # noqa: ANN001
    ) -> None:
        self.root = Path(root)
        self.home = Path(home) if home else Path.home()
        self.settings = settings or get_settings()
        self._opener = opener
        self._ops_factory = ops_factory or state_mod.canfar_ops
        self._engine_factory = engine_factory
        self._canfar_run = canfar_run or _run_canfar
        self.dsh_bin = dsh_bin
        self.dsh_spec = dsh_spec
        self.release = release
        self._say = say or (lambda message: None)
        self._state_cache: tuple[float, dict[str, Any]] | None = None

    # ------------------------------------------------------------------ bits

    def _mailbox(self) -> Path:
        return bus_mod.mailbox_dir(
            home=self.home, override=getattr(self.settings, "sync_mailbox", None)
        )

    def _engine(self, side: str = "desk") -> SyncEngine:
        if self._engine_factory is not None:
            return self._engine_factory(side)
        return SyncEngine(
            self.root,
            load_catalog(self.root),
            side=side,
            exclude=list(getattr(self.settings, "sync_exclude", []) or []),
            say=self._say,
        )

    def _session(self) -> dict[str, Any] | None:
        return state_mod.studio_session(
            self._ops_factory(), name=str(getattr(self.settings, "session_name", "astroai-studio"))
        )

    def state(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        moment = time_mod.monotonic()
        if self._state_cache is not None and moment - self._state_cache[0] < STATE_CACHE_SECONDS:
            return self._state_cache[1]
        try:
            data = state_mod.collect(
                root=self.root,
                mailbox=self._mailbox(),
                settings=self.settings,
                dsh_bin=self.dsh_bin,
                dsh_spec=self.dsh_spec,
                release=self.release,
            )
        except Exception as exc:  # noqa: BLE001 — the dock must always render
            data = {"ok": False, "error": str(exc), "root": str(self.root)}
        self._state_cache = (moment, data)
        return data

    # -------------------------------------------------------------- dispatch

    def dispatch(self, action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        handlers = {
            "state": self.state,
            "sync_to_canfar": self.sync_to_canfar,
            "launch_studio": self.launch_studio,
            "login": self.login,
        }
        handler = handlers.get(str(action))
        if handler is None:
            raise LabError(f"unknown desk action: {action}")
        self._state_cache = None  # any action invalidates the chip cache
        return handler(payload or {})

    # --------------------------------------------------------------- actions

    def sync_to_canfar(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Publish (commit+push) then drop a request for the session watcher."""
        engine = self._engine("desk")
        report = engine.publish(
            repos=payload.get("repos"),
            mode=str(getattr(self.settings, "sync_publish_mode", "commit")),
            message=payload.get("message"),
            dry_run=bool(payload.get("dry_run")),
        )
        result: dict[str, Any] = {"ok": True, "report": report.to_dict()}
        if payload.get("dry_run"):
            return result

        mailbox = self._mailbox()
        bus_mod.ensure(mailbox)
        ready = bus_mod.read_ready(mailbox=mailbox)
        repos = [
            {"slug": rec.slug, "head": rec.head} for rec in report.repos if rec.status != "missing"
        ]
        request = bus_mod.request_payload(side=bus_mod.DESK, root=self.root, repos=repos)
        path = bus_mod.enqueue("requests", request, mailbox=mailbox)
        arc = arc_data.bridge(mailbox, direction="push")
        shared = (
            bool(getattr(self.settings, "sync_mailbox", None))
            or bool(os.environ.get(bus_mod.MAILBOX_ENV, "").strip())
            or bool(os.environ.get("SKAHA_SESSIONID") or os.environ.get("skaha_sessionid"))  # noqa: SIM112
        )
        result.update(
            {
                "request": path.name,
                "mailbox": str(mailbox),
                "session_ready": bool(ready),
                "shared_mailbox": bool(shared) or arc.get("transport") == "arc" and arc.get("ok"),
                "arc": arc,
            }
        )
        if not ready:
            result["hint"] = (
                "Session watcher not seen yet — the request keeps for 30 min and is "
                "picked up at session boot."
                if shared
                else (
                    "Mailbox is laptop-local: the session cannot read it. The push is on "
                    "GitHub, so `canfar lab sync` inside the session still pulls it; "
                    "configure sync_mailbox, or install canfar 1.5 so `canfar data` "
                    "can ring arc:/home."
                )
            )
        return result

    def launch_studio(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Open a running Studio session for this image, or create one."""
        del payload
        image = str(getattr(self.settings, "session_image", "") or "")
        name = str(getattr(self.settings, "session_name", "") or "astroai-studio")
        if not image:
            raise LabError("session_image is empty", hint="Set session_image in lab config.")
        code, stdout, stderr = self._canfar_run(["ps", "--kind", "contributed", "--output", "json"])
        if code != 0:
            return {"ok": False, "action": "launch_studio", "error": (stderr or stdout).strip()}
        try:
            sessions = json.loads(stdout or "[]")
        except json.JSONDecodeError:
            return {
                "ok": False,
                "action": "launch_studio",
                "error": "canfar ps did not return JSON",
            }
        if not isinstance(sessions, list):
            sessions = []
        for item in sessions:
            if not isinstance(item, dict):
                continue
            if str(item.get("image") or "") != image:
                continue
            if str(item.get("status") or "") not in ("Running", "Pending"):
                continue
            sid = str(item.get("id") or "")
            if not sid:
                continue
            opened, _out, err = self._canfar_run(["open", sid])
            return {
                "ok": opened == 0,
                "action": "launch_studio",
                "id": sid,
                "created": False,
                "error": "" if opened == 0 else err.strip(),
            }
        code, stdout, stderr = self._canfar_run(
            ["create", "--name", name, "--output", "json", "contributed", image]
        )
        if code != 0:
            return {"ok": False, "action": "launch_studio", "error": (stderr or stdout).strip()}
        try:
            created = json.loads(stdout or "[]")
        except json.JSONDecodeError:
            return {
                "ok": False,
                "action": "launch_studio",
                "error": "canfar create did not return JSON",
            }
        if not isinstance(created, list) or not created:
            return {
                "ok": False,
                "action": "launch_studio",
                "error": "canfar create returned no session id",
            }
        sid = str(created[0])
        opened, _out, err = self._canfar_run(["open", sid])
        return {
            "ok": opened == 0,
            "action": "launch_studio",
            "id": sid,
            "created": True,
            "error": "" if opened == 0 else err.strip(),
        }

    def login(self, payload: dict[str, Any]) -> dict[str, Any]:
        description = apps.open_terminal(
            self.root, str(getattr(self.settings, "apps_terminal", "auto"))
        )
        return {
            "ok": True,
            "command": "canfar login",
            "terminal": description,
            "hint": "Finish the device login in the terminal, then press Sync to CANFAR again.",
        }


__all__ = ["DeskActions"]

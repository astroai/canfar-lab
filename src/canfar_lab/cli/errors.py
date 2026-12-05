"""One error path for every ``canfar lab`` command.

``LabGroup`` is the root command group. It turns an escaped :class:`LabError`
into ``Error: …`` and exit 1 (instead of a traceback), and makes ``--json``
reliable: when a command fails without printing JSON, stdout still gets one
``{"ok": false, "error": …}`` object, so ``canfar lab --json … | jq`` never
sees an empty or plain-text stdout.
"""

from __future__ import annotations

import os
from typing import Any

import typer
from typer.core import TyperGroup
from typer.exceptions import TyperException

from canfar_lab import ui
from canfar_lab.errors import LabError


def _wants_json(ctx: Any, argv: list[str]) -> bool:
    params = getattr(ctx, "params", None) or {}
    return (
        "--json" in argv or bool(getattr(ctx.obj, "json", False)) or bool(params.get("json_output"))
    )


def _emit(error: str, code: int, hint: str | None = None) -> None:
    payload: dict[str, Any] = {"ok": False, "error": error, "exit_code": code}
    if hint:
        payload["hint"] = hint
    ui.print_json(payload)


def _check_cwd() -> None:
    """Many commands look at the current folder; a deleted one breaks them all."""
    try:
        os.getcwd()
    except FileNotFoundError as exc:
        raise LabError(
            "The current folder no longer exists.",
            hint="cd to a folder that exists (for example `cd ~`) and run the command again.",
        ) from exc


class LabGroup(TyperGroup):
    def invoke(self, ctx: Any) -> Any:
        argv = [*getattr(ctx, "_protected_args", []), *ctx.args]
        ui.reset_output_state()
        try:
            _check_cwd()
            return super().invoke(ctx)
        except LabError as exc:
            ui.print_error(str(exc))
            if _wants_json(ctx, argv) and not ui.json_emitted():
                _emit(exc.message, 1, exc.hint)
            raise typer.Exit(1) from exc
        except typer.Exit as exc:
            code = int(exc.exit_code or 0)
            if code and _wants_json(ctx, argv) and not ui.json_emitted():
                _emit(ui.last_error() or f"command failed (exit {code}); see stderr", code)
            raise
        except TyperException as exc:  # usage errors, bad parameters
            if _wants_json(ctx, argv) and not ui.json_emitted():
                _emit(exc.format_message(), int(getattr(exc, "exit_code", 2)))
            raise
        except (typer.Abort, KeyboardInterrupt):
            raise
        except Exception as exc:
            if _wants_json(ctx, argv) and not ui.json_emitted():
                _emit(f"{type(exc).__name__}: {exc}", 1)
            raise


__all__ = ["LabGroup"]

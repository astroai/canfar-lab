"""`canfar lab model`: the opt-in local model for Chat (Gemma 4 E2B on this CPU)."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from canfar_lab import ui
from canfar_lab.cli.context import get_opts
from canfar_lab.errors import LabError

model_app = typer.Typer(
    help=(
        "A free local model for Chat: Gemma 4 E2B on this session's CPU.\n\n"
        "Private and keyless, but slower and weaker than a provider model.\n"
        "Needs 6 GB of RAM and 2 cores. Weights are copied to $SCRATCH, never $HOME."
    ),
    invoke_without_command=True,
)


def _fail(opts: Any, exc: LabError) -> typer.Exit:
    if opts.json:
        ui.print_json({"ok": False, "error": exc.message, "hint": exc.hint})
    else:
        ui.print_error(str(exc))
    return typer.Exit(1)


def _say(opts: Any):  # noqa: ANN202
    if opts.json or opts.quiet:
        return lambda _msg: None
    return lambda msg: ui.print_hint(msg)


def _show_status(opts: Any) -> None:
    from canfar_lab import local_model as lm

    row = lm.status()
    if opts.json:
        ui.print_json(row)
        return
    state = "on" if row["enabled"] else "off"
    run = f"running on 127.0.0.1:{row['port']}" if row["running"] else "not running"
    ui.print_hint(f"Local model ({row['model']}): {state}, {run}")
    ui.print_hint(f"  llama-server   {row['server'] or 'not found'}")
    staged = row["staged_dir"] or f"none (${lm.MODEL_DIR_ENV} not set)"
    ui.print_hint(f"  staged copy    {staged}{' ✓' if row['staged'] else ''}")
    cached = row["cache"] or "no $SCRATCH"
    ui.print_hint(f"  session copy   {cached}{' ✓' if row['cached'] else ''}")
    ui.print_hint(f"  this session   {row['ram_gb']} GB RAM, {row['cores']} cores")
    if not row["enabled"]:
        ui.print_hint("Turn it on: canfar lab model use local")


@model_app.callback()
def model_root(ctx: typer.Context) -> None:
    """Show the local model's state when no subcommand is given."""
    if ctx.invoked_subcommand is None:
        _show_status(get_opts(ctx))


@model_app.command("status")
def status_cmd(ctx: typer.Context) -> None:
    """Whether the local model is on, running, staged, and copied to $SCRATCH.

    Examples:
        canfar lab model status
        canfar lab --json model status
    """
    _show_status(get_opts(ctx))


@model_app.command("use")
def use_cmd(
    ctx: typer.Context,
    which: Annotated[str, typer.Argument(help="`local` (Gemma 4 E2B) or `provider`.")],
) -> None:
    """Make Chat use the local model, or go back to your provider.

    `local` copies the weights to $SCRATCH (or downloads them), starts
    llama-server on 127.0.0.1 and makes it Chat's default model. `provider`
    stops it and restores the default you had before.

    Examples:
        canfar lab model use local
        canfar lab model use provider
    """
    from canfar_lab import local_model as lm

    opts = get_opts(ctx)
    if which not in ("local", "provider"):
        raise _fail(opts, LabError(f"Unknown choice {which!r}.", hint="Use `local` or `provider`."))
    try:
        say = _say(opts)
        result = lm.use_local(say=say) if which == "local" else lm.use_provider(say=say)
    except LabError as exc:
        raise _fail(opts, exc) from exc
    if opts.json:
        ui.print_json(result)
    elif which == "local":
        ui.print_ok("Local model on. Reload the Chat tab if it is open.")
    else:
        ui.print_ok("Local model off.")


@model_app.command("ensure")
def ensure_cmd(ctx: typer.Context) -> None:
    """Startup hook: restart the local model if this user chose it; else do nothing.

    Safe to run at every session start, in the background.

    Examples:
        canfar lab model ensure
    """
    from canfar_lab import local_model as lm

    opts = get_opts(ctx)
    try:
        result = lm.ensure(say=_say(opts))
    except LabError as exc:
        raise _fail(opts, exc) from exc
    if opts.json:
        ui.print_json(result)
    elif not opts.quiet and result["enabled"]:
        ui.print_ok(f"Local model running on 127.0.0.1:{result['port']}")


@model_app.command("stage")
def stage_cmd(
    ctx: typer.Context,
    to: Annotated[
        Path, typer.Option("--to", help="Shared directory, e.g. a /arc/projects/... path.")
    ],
    source: Annotated[
        Path | None,
        typer.Option("--from", help="Copy this local .gguf instead of downloading."),
    ] = None,
) -> None:
    """Operator: download, verify and stage the weights in a shared directory.

    Writes the .gguf and a manifest.json (file, size, sha256, license, source).
    Point sessions at it with CANFAR_LAB_MODEL_DIR.

    Examples:
        canfar lab model stage --to /arc/projects/astroai/models/gemma-4-e2b
    """
    from canfar_lab import local_model as lm

    opts = get_opts(ctx)
    try:
        result = lm.stage(to, source=source, say=_say(opts))
    except LabError as exc:
        raise _fail(opts, exc) from exc
    if opts.json:
        ui.print_json(result)
        return
    ui.print_ok(f"Staged {result['file']} in {result['dir']}")
    ui.print_hint(f"Sessions use it with: export {lm.MODEL_DIR_ENV}={result['dir']}")

"""``canfar lab desk``: old name for ``canfar lab studio`` on a laptop.

``studio`` serves the same dsh with the sync bar on a laptop. This hidden
alias keeps old scripts working: it maps the desk flags onto ``studio``.
"""

from __future__ import annotations

from typing import Annotated

import typer

from canfar_lab import ui
from canfar_lab.config.settings import get_settings
from canfar_lab.studio_tabs import CHAT_PORT

desk_app = typer.Typer(
    name="desk",
    help="Old name: use `canfar lab studio`, which adds the same sync bar on a laptop.",
    rich_markup_mode="rich",
    invoke_without_command=True,
)


@desk_app.callback(invoke_without_command=True)
def desk_main(
    ctx: typer.Context,
    repo: Annotated[str | None, typer.Argument(help="Workspace directory (default: cwd).")] = None,
    port: Annotated[
        int | None, typer.Option("--port", help="Page port (default: desk_port).")
    ] = None,
    dsh_port: Annotated[
        int, typer.Option("--dsh-port", help="Ignored: studio picks the next free port.")
    ] = CHAT_PORT,
    dsh_version: Annotated[
        str | None,
        typer.Option("--dsh-version", help="newest|next|latest|alpha|<version>."),
    ] = None,
    no_install: Annotated[
        bool, typer.Option("--no-install-dsh", help="Never npm-install dsh.")
    ] = False,
    no_open: Annotated[bool, typer.Option("--no-open", help="Do not open the browser.")] = False,
    doctor: Annotated[bool, typer.Option("--doctor", help="Pre-flight report, then exit.")] = False,
) -> None:
    """Run ``canfar lab studio --profile laptop`` (the desk installed dsh by default)."""
    from canfar_lab.cli.studio import studio_main

    del dsh_port  # studio serves dsh on the next free port above --port
    settings = get_settings()
    ui.print_hint("`canfar lab desk` is now `canfar lab studio`.")
    ctx.invoke(
        studio_main,
        ctx=ctx,
        repo=repo,
        port=port or settings.desk_port,
        profile="laptop",
        doctor=doctor,
        no_open=no_open,
        dsh_version=dsh_version or settings.dsh_version,
        install_dsh=not no_install,
    )


__all__ = ["desk_app"]

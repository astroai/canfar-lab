"""``canfar lab open``: print the Studio URL for a tab or file."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import typer

from canfar_lab import ui
from canfar_lab.cli.context import merge_opts
from canfar_lab.session_urls import contrib_url, local_base_url
from canfar_lab.studio_tabs import CHAT_PORT

#: Tab names people type, mapped to the Studio tab id.
TABS = {
    "chat": "agent",
    "agent": "agent",
    "dsh": "agent",
    "terminal": "terminal",
    "term": "terminal",
    "jupyter": "jupyter",
    "jupyterlab": "jupyter",
    "notebook": "jupyter",
    "lab": "jupyter",
    "marimo": "marimo",
    "vscode": "vscode",
    "code": "vscode",
    "settings": "settings",
}
NAMES = {
    "agent": "Chat",
    "terminal": "Terminal",
    "jupyter": "JupyterLab",
    "marimo": "marimo",
    "vscode": "VS Code",
    "settings": "Settings",
}
#: Chat port of ``canfar lab studio`` on a laptop (no Studio proxy there).
LAPTOP_CHAT_PORT = CHAT_PORT


def _session_id() -> str:
    return (
        os.environ.get("SKAHA_SESSIONID") or os.environ.get("skaha_sessionid") or ""  # noqa: SIM112
    ).strip()


def _studio_proxy_up() -> bool:
    """The Studio image's proxy (all tabs) answers on loopback :5000."""
    from canfar_lab.cli.studio import _check_port_open

    return _check_port_open("127.0.0.1", 5000)


def _tool_for(target: str | None, path: str | None) -> tuple[str, str | None]:
    """(tab id, file) for ``open [TARGET] [PATH]``."""
    if not target:
        return "agent", None
    tool = TABS.get(target.lower())
    if tool is not None:
        return tool, path
    ext = Path(target).suffix.lower()
    if ext == ".ipynb":
        return "jupyter", target
    if ext == ".py" and "marimo" in target.lower():
        return "marimo", target
    return "vscode", target


def tab_url(base_url: str, tool: str, file_path: str | None) -> str:
    """URL of *tool* under *base_url*, opening *file_path* where the tool allows it."""
    if tool == "jupyter":
        if not file_path:
            return f"{base_url}/jupyter/lab"
        # Studio's JupyterLab serves from / (root_dir=/): tree paths are absolute.
        full = Path(file_path).expanduser().resolve()
        return f"{base_url}/jupyter/lab/tree/{quote(str(full).lstrip('/'))}"
    if tool == "marimo":
        if not file_path:
            return f"{base_url}/marimo/"
        full = Path(file_path).expanduser().resolve()
        return f"{base_url}/marimo/?file={quote(str(full), safe='')}"
    prefix = {"vscode": "/vscode/", "terminal": "/terminal/", "settings": "/lab/"}
    return f"{base_url}{prefix.get(tool, '/')}"


def run_open(
    ctx: typer.Context,
    target: str | None = None,
    path: str | None = None,
) -> None:
    """Resolve the tab (and file) and print its URL."""
    opts = merge_opts(ctx)
    session_id = _session_id()
    tool, file_path = _tool_for(target, path)

    if session_id:
        base_url = contrib_url(session_id)
    elif _studio_proxy_up():
        base_url = local_base_url()
    elif tool == "agent":
        # A laptop: only Chat exists, served by `canfar lab studio`.
        base_url = f"http://127.0.0.1:{LAPTOP_CHAT_PORT}"
    else:
        message = f"The {NAMES[tool]} tab exists only in a CANFAR Studio session."
        hint = "Start one with `canfar create` or the Science Portal (image astroai/studio)."
        if opts.json:
            ui.print_json({"ok": False, "error": message, "hint": hint})
        else:
            ui.print_error(message)
            ui.print_hint(f"  {hint}")
        raise typer.Exit(1)

    url = tab_url(base_url, tool, file_path)
    if opts.json:
        ui.print_json(
            {"tool": tool, "url": url, "file": file_path, "session_id": session_id or None}
        )
        return
    ui.print_ok(f"{NAMES[tool]} tab:")
    typer.echo(f"  {url}")
    if file_path and tool in ("vscode", "terminal"):
        ui.print_hint(f"  Open {file_path} from there; this tab does not take a file in its URL.")


def register(app: typer.Typer) -> None:
    @app.command("open")
    def open_cli(
        ctx: typer.Context,
        target: Annotated[
            str | None,
            typer.Argument(
                help="Tab (chat, terminal, jupyter, marimo, vscode, settings) or a file."
            ),
        ] = None,
        path: Annotated[
            str | None,
            typer.Argument(help="File to open in that tab (jupyter, marimo)."),
        ] = None,
    ) -> None:
        """Print the Studio URL for a tab or file.

        Examples:
          canfar lab open
          canfar lab open jupyter notebooks/analysis.ipynb
          canfar lab open analysis.ipynb
          canfar lab open marimo app.py
          canfar lab open settings
        """
        run_open(ctx, target, path)

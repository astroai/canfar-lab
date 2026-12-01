"""``canfar-lab studio``: CANFAR Studio, the dsh chat in the browser (laptop + CANFAR)."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
import typer
from typer.core import TyperArgument, TyperGroup

from canfar_lab import ui
from canfar_lab.cli.context import merge_opts
from canfar_lab.config.settings import get_settings
from canfar_lab.desk import serve as serve_mod
from canfar_lab.errors import LabError

_SUBCOMMAND = "canfar_lab.studio.subcommand"


class _RepoOrSubcommand(TyperGroup):
    """``studio [REPO]`` and ``studio <subcommand>`` share the first position.

    Without this the optional REPO argument swallows ``status`` or ``review``,
    and options after a REPO (``studio . --doctor``) are rejected.
    """

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        if args and self.get_command(ctx, args[0]) is not None:
            super().parse_args(ctx, [])
            ctx._protected_args, ctx.args = args[:1], args[1:]
            ctx.meta[_SUBCOMMAND] = True
            return ctx.args
        ctx.allow_interspersed_args = True
        return super().parse_args(ctx, args)

    def get_params(self, ctx: Any) -> list[Any]:
        # A subcommand's usage line is "studio review …", not "studio [repo] review …".
        params = super().get_params(ctx)
        if ctx.meta.get(_SUBCOMMAND):
            return [p for p in params if not isinstance(p, TyperArgument)]
        return params


studio_app = typer.Typer(
    cls=_RepoOrSubcommand,
    help=(
        "CANFAR Studio: an AI assistant in the browser, with your terminal, "
        "JupyterLab, marimo and VS Code alongside. On a laptop it adds a bar to sync "
        "code with CANFAR.\n\n"
        "Examples:\n"
        "  canfar lab studio\n"
        "  canfar lab studio ~/src/myproject\n"
        "  canfar lab studio status\n"
        '  canfar lab studio review run . "C1: coverage >= 0.9 on holdout"\n'
        "  canfar lab studio --doctor"
    ),
    rich_markup_mode="rich",
    invoke_without_command=True,
)


def _dsh_key_names() -> set[str]:
    from canfar_lab.agent.support import load_support

    return set(load_support().dsh_keys)


def _on_skaha() -> bool:
    names = {key.upper() for key in os.environ}
    return "SKAHA_SESSIONID" in names or "SKAHA_HOSTNAME" in names


def _open_browser(url: str) -> None:
    """Open the Studio URL on macOS. ``dsh`` is started with ``--no-open``."""
    if sys.platform != "darwin":
        return
    subprocess.Popen(
        ["open", url],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _check_port_open(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=0.2):
            return True
    except OSError:
        return False


def studio_listen_plan(profile: str, port: int) -> dict[str, Any]:
    """Laptop pages include the sync dock. A session serves dsh on ``port`` directly."""
    if profile == "laptop":
        return {"desk": True, "url_port": port, "dsh_port": port + 1}
    return {"desk": False, "url_port": port, "dsh_port": port}


def _free_port(start: int) -> int:
    for candidate in range(start, start + 20):
        if not _check_port_open("127.0.0.1", candidate):
            return candidate
    raise LabError(f"no free port from {start} to {start + 19}")


def _desk_on_port(port: int) -> bool:
    """True when ``port`` is the desk proxy, not a bare dsh."""
    try:
        response = httpx.get(f"http://127.0.0.1:{port}/__desk/state", timeout=1.5)
    except httpx.HTTPError:
        return False
    return response.status_code == 403 and "forbidden" in response.text


@studio_app.command("status")
def studio_status_cmd(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """Show which Studio tabs are running (Chat, Terminal, JupyterLab, marimo, VS Code)."""
    opts = merge_opts(ctx)
    is_json = json_output or opts.json

    # 1. Try querying the in-container proxy status API
    status_data: dict[str, Any] | None = None
    try:
        resp = httpx.get("http://127.0.0.1:5000/api/studio/status", timeout=0.8)
        if resp.status_code == 200:
            parsed = resp.json()
            if isinstance(parsed, dict):
                status_data = parsed
    except (httpx.HTTPError, OSError, ValueError):
        pass

    if status_data is None:
        # Fallback to direct port checks
        services = {
            "agent": {
                "name": "Chat",
                "port": 3080,
                "path": "/",
                "up": _check_port_open("127.0.0.1", 3080),
            },
            "terminal": {
                "name": "Terminal",
                "port": 4793,
                "path": "/terminal/",
                "up": _check_port_open("127.0.0.1", 4793),
            },
            "jupyter": {
                "name": "JupyterLab",
                "port": 8888,
                "path": "/jupyter/",
                "up": _check_port_open("127.0.0.1", 8888),
            },
            "marimo": {
                "name": "marimo",
                "port": 2718,
                "path": "/marimo/",
                "up": _check_port_open("127.0.0.1", 2718),
            },
            "vscode": {
                "name": "VS Code",
                "port": 8080,
                "path": "/vscode/",
                "up": _check_port_open("127.0.0.1", 8080),
            },
            "hub": {
                "name": "Settings",
                "port": 4792,
                "path": "/lab/",
                "up": _check_port_open("127.0.0.1", 4792),
            },
        }
        laptop = not _on_skaha()
        for key, svc in services.items():
            if laptop and key != "agent":
                svc["session_only"] = True
        scratch_dir = os.environ.get("SCRATCH", "/scratch")
        scratch_free_gb = 0.0
        if os.path.isdir(scratch_dir):
            try:
                usage = shutil.disk_usage(scratch_dir)
                scratch_free_gb = round(usage.free / (1024**3), 1)
            except OSError:
                pass
        session_id = os.environ.get("SKAHA_SESSIONID") or os.environ.get("skaha_sessionid")  # noqa: SIM112
        prefix = f"/session/contrib/{session_id}" if session_id else None
        status_data = {
            "status": "ready" if any(s["up"] for s in services.values()) else "starting",
            "session_id": session_id,
            "prefix": prefix,
            "services": services,
            "resources": {
                "cpus": os.cpu_count() or 1,
                "scratch_free_gb": scratch_free_gb,
            },
            "laptop": laptop,
        }

    if is_json:
        ui.print_json(status_data)
        return

    session_id = str(status_data.get("session_id") or "local")
    prefix = str(status_data.get("prefix") or "")
    ui.print_ok(f"CANFAR Studio status (session {session_id})")

    services_raw = status_data.get("services")
    services_map: dict[str, Any] = services_raw if isinstance(services_raw, dict) else {}

    rows: list[dict[str, str]] = []
    for s_id, s_info_raw in services_map.items():
        s_info: dict[str, Any] = s_info_raw if isinstance(s_info_raw, dict) else {}
        is_up = bool(s_info.get("up", False))
        if s_info.get("session_only") and not is_up:
            status_badge = "[dim]session only[/dim]"
        elif is_up:
            status_badge = "[green]running[/green]"
        else:
            status_badge = "[dim]not started (starts when opened)[/dim]"
        svc_path = str(s_info.get("path", ""))
        path_str = f"{prefix}{svc_path}" if prefix else svc_path
        rows.append(
            {
                "Service": str(s_info.get("name", s_id)),
                "Port": str(s_info.get("port", "")),
                "URL Path": path_str,
                "Status": status_badge,
            }
        )

    from rich.console import Console
    from rich.table import Table

    laptop = bool(status_data.get("laptop"))
    title = "CANFAR Studio (this computer)" if laptop else "Studio services (behind :5000)"
    table = Table(title=title, show_header=True)
    table.add_column("Tab", style="bold")
    table.add_column("Port")
    table.add_column("Path")
    table.add_column("Status")

    for r in rows:
        table.add_row(r["Service"], r["Port"], r["URL Path"], r["Status"])

    Console().print(table)

    res_raw = status_data.get("resources")
    res: dict[str, Any] = res_raw if isinstance(res_raw, dict) else {}
    scratch_free = res.get("scratch_free_gb", 0)
    cpus = res.get("cpus", 1)
    if laptop:
        agent_svc = services_map.get("agent") or {}
        ui.print_hint(f"Chat: http://127.0.0.1:{agent_svc.get('port', 3080)}/")
        ui.print_hint("The other tabs exist only in a CANFAR Studio session.")
    else:
        ui.print_hint(f"Resources: {cpus} CPU cores | Scratch free: {scratch_free} GB")


@studio_app.callback(invoke_without_command=True)
def studio_main(
    ctx: typer.Context,
    repo: Annotated[
        str | None,
        typer.Argument(help="Project folder to open (default: current directory)."),
    ] = None,
    port: Annotated[int, typer.Option("--port", help="Chat (dsh) web port.")] = 3080,
    profile: Annotated[
        Literal["laptop", "canfar"] | None,
        typer.Option(
            "--profile", help="Where Studio runs: laptop or canfar (default: auto-detect)."
        ),
    ] = None,
    prepare: Annotated[
        bool,
        typer.Option(
            "--prepare",
            help="Write dsh settings, keys and the Studio profile, then exit.",
        ),
    ] = False,
    doctor: Annotated[
        bool,
        typer.Option("--doctor", help="Check dsh, profile, keys, providers and MCP, then exit."),
    ] = False,
    no_team: Annotated[
        bool,
        typer.Option(
            "--no-team",
            help="Plain dsh, without the experimental agent-team add-ons.",
        ),
    ] = False,
    no_install: Annotated[
        bool,
        typer.Option(
            "--no-install",
            help="Never install missing dsh plugins (offline or image-baked setups).",
        ),
    ] = False,
    mcp_bin: Annotated[
        str | None,
        typer.Option(
            "--mcp-bin",
            help="`canfar-lab` binary the Studio MCP row runs (default: the one on PATH).",
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", help="Rewrite the files Studio manages, even if edited."),
    ] = False,
    no_open: Annotated[
        bool,
        typer.Option("--no-open", help="Do not open a browser. dsh itself never opens one."),
    ] = False,
    skills: Annotated[
        bool,
        typer.Option("--skills", help="Print how to add agent skills, then exit."),
    ] = False,
    dsh_version: Annotated[
        str | None,
        typer.Option(
            "--dsh-version",
            help="newest (default) | next | latest | alpha | <version>; "
            "installed with --install-dsh.",
        ),
    ] = None,
    install_dsh: Annotated[
        bool,
        typer.Option("--install-dsh", help="npm-install the newest dsh when missing or older."),
    ] = False,
) -> None:
    """Launch CANFAR Studio (dsh web) or prepare/diagnose its configuration.

    On a Skaha *non-studio* session (e.g. vscode), prefer the dedicated
    ``astroai/studio`` image — ``dsh web`` behind ``/proxy/PORT`` is broken.
    """
    if ctx.invoked_subcommand is not None:
        return

    from canfar_lab import dsh_release as _dsh
    from canfar_lab import panel as _panel
    from canfar_lab import studio as _studio
    from canfar_lab import studio_profile as _sp
    from canfar_lab.utils.subprocess import run

    opts = merge_opts(ctx)
    resolved: list[_dsh.Release] = []

    def dsh_info() -> _dsh.Release:
        """Resolve the dsh release only when needed: --prepare (session boot) never waits on npm."""
        if not resolved:
            resolved.append(_dsh.resolve(dsh_version))
        return resolved[0]

    if skills:
        text = _studio.skills_onboarding_hint()
        if opts.json:
            ui.print_json({"skills": text})
        else:
            typer.echo(text)
        return

    resolved_profile = profile or _studio.detect_profile()
    with_team = not no_team
    pinned_bin: str | None = None
    if mcp_bin:
        candidate = Path(mcp_bin).expanduser()
        if not candidate.is_file():
            ui.print_error(f"--mcp-bin is not a file: {candidate}")
            raise typer.Exit(1)
        pinned_bin = str(candidate)

    if doctor:
        report = _sp.doctor(
            home=Path.home(),
            profile=resolved_profile,
            port=port,
            with_team=with_team,
        )
        dsh_now = _studio.dsh_binary()
        dsh_installed = _dsh.installed_version(dsh_now)
        report["dsh"] = {
            "spec": dsh_version or "newest",
            "release": {
                "version": dsh_info().version,
                "source": dsh_info().source,
                "note": dsh_info().note,
            },
            "binary": dsh_now,
            "installed": dsh_installed,
            "needs_install": dsh_now is None or _dsh.has_update(dsh_installed, dsh_info()),
        }
        if opts.json:
            ui.print_json(report)
        else:
            for check in report["checks"]:
                mark = "ok  " if check["ok"] else "FAIL"
                ui.print_hint(f"  [{mark}] {check['name']}: {check['detail']}")
                if not check["ok"] and check.get("hint"):
                    ui.print_hint(f"         → {check['hint']}")
            if report["ok"]:
                ui.print_ok(f"Studio doctor: all checks passed ({resolved_profile})")
            elif report["fatal"]:
                ui.print_error("Studio doctor: blocking problems above")
            else:
                ui.print_warn("Studio doctor: non-blocking problems above")
        if not report["ok"] and report["fatal"]:
            raise typer.Exit(1)
        return

    # Install dsh before prepare: the profile's plugin install runs dsh.
    if install_dsh and not (opts.dry_run or opts.json):
        try:
            if _dsh.has_update(_dsh.installed_version(_studio.dsh_binary()), dsh_info()):
                npm = _dsh.npm_binary()
                if npm is None:
                    raise LabError(
                        "npm is needed to install dsh",
                        hint="Install Node.js/npm or drop --install-dsh.",
                    )
                run([npm, *_dsh.install_command(dsh_info().version)[1:]])
        except LabError as exc:
            ui.print_error(str(exc))
            raise typer.Exit(1) from exc

    try:
        prep = _studio.prepare_studio(
            profile=resolved_profile,
            dry_run=opts.dry_run,
            force=force,
            with_team=with_team,
            install_bundles=not no_install,
            mcp_bin=pinned_bin,
        )
    except LabError as exc:
        ui.print_error(str(exc))
        raise typer.Exit(1) from exc

    if prepare:
        if opts.json or opts.dry_run:
            ui.print_json(prep)
            return
        ui.print_ok(
            f"Studio prepared (profile={prep['profile']}, dsh profile={prep['dsh_profile']})"
        )
        for action in prep.get("actions") or []:
            ui.print_hint(f"  {action}")
        if prep.get("degraded"):
            ui.print_warn("  Team layers are not active — see the actions above.")
        ui.print_hint(f"  state: {prep.get('state_root')}")
        ui.print_hint(f"  {prep.get('skills_hint', '')}".rstrip())
        return

    try:
        repo_path = _studio.resolve_repo(repo)
        dsh_bin = _studio.dsh_binary()
        if dsh_bin is None:
            raise _studio.dsh_missing_error()
    except LabError as exc:
        ui.print_error(str(exc))
        raise typer.Exit(1) from exc

    # Scaffold per-repo .dsh patch when missing (same as panel).
    patch = repo_path / ".dsh" / "cordis.patch.yml"
    if not patch.is_file():
        _panel.scaffold_repo_dsh(repo_path)

    session_kind = os.environ.get("ASTROAI_SESSION_KIND", "").lower()
    if _on_skaha() and session_kind in ("dsh", "studio"):
        ui.print_ok("Studio is already running in this session: open the Chat tab.")
        return
    if _on_skaha():
        ui.print_warn(
            "Studio does not work behind a notebook or VS Code session's /proxy/PORT/. "
            "Launch a Studio session (image images.canfar.net/astroai/studio) instead. "
            "Starting anyway, reachable only from inside this session."
        )

    listen = studio_listen_plan(resolved_profile, port)
    dsh_port = int(listen["dsh_port"])
    if listen["desk"] and not (opts.dry_run or opts.json):
        dsh_port = _free_port(dsh_port)
        listen = {**listen, "dsh_port": dsh_port}
    cmd = _studio.studio_web_cmd(
        repo_path, port=dsh_port, profile=resolved_profile, dsh_bin=dsh_bin
    )
    studio_env = _studio.studio_env(profile=resolved_profile)
    # Keys come from dsh's credentials file (synced with Settings). Inherited
    # key variables would shadow it, so dsh would ignore key edits.
    env = {k: v for k, v in os.environ.items() if k not in _dsh_key_names()}
    env.update(studio_env)
    if opts.dry_run or opts.json:
        ui.print_json(
            {
                "repo": str(repo_path),
                "profile": resolved_profile,
                "dsh_profile": _sp.STUDIO_PROFILE_NAME,
                "listen": listen,
                "cmd": cmd,
                "env": studio_env,
                "dsh": {
                    "spec": dsh_version or "newest",
                    "release": {
                        "version": dsh_info().version,
                        "source": dsh_info().source,
                        "note": dsh_info().note,
                    },
                    "installed": _dsh.installed_version(dsh_bin),
                },
                "prepare": prep,
            }
        )
        return

    url = f"http://127.0.0.1:{port}"
    if prep.get("degraded"):
        ui.print_warn("Team layers are not active — see `canfar lab studio --prepare`.")
        for action in prep.get("actions") or []:
            if "UNAVAILABLE" in action or "not installed" in action:
                ui.print_hint(f"  {action}")
    if _check_port_open("127.0.0.1", port):
        if listen["desk"] and not _desk_on_port(port):
            ui.print_warn(
                f"{url} is the previous dsh, without the sync dock. "
                "Quit that terminal, then run this command again."
            )
            raise typer.Exit(1)
        ui.print_ok(f"CANFAR Studio is already running → {url}")
        if not no_open:
            _open_browser(url)
        return
    ui.print_hint(f"CANFAR Studio ({resolved_profile}) → {url}  (repo {repo_path})")
    ui.print_hint(f"  dsh profile: {_sp.STUDIO_PROFILE_NAME} — state in {prep.get('state_root')}")
    if listen["desk"]:
        ui.print_hint("  The CANFAR bar (top right) syncs this repo or launches a session.")
    ui.print_hint("  Team review: New session → preset «CANFAR Studio Team»")
    if with_team:
        ui.print_hint("  Agent Teams: ask for a team in the chat (roster + shared task board)")
    ui.print_hint("  Skills: canfar lab studio --skills")
    if listen["desk"]:
        ui.print_ok(f"CANFAR Studio → {url}")
        code = serve_mod.serve_with_dock(
            cmd=cmd,
            cwd=repo_path,
            env=env,
            public_port=port,
            backend_port=dsh_port,
            root=repo_path,
            settings=get_settings(),
            dsh_bin=dsh_bin,
            dsh_spec=dsh_version or "newest",
            release=dsh_info(),
            opener=None if no_open else _open_browser,
        )
        if code:
            raise typer.Exit(code)
        return
    if not no_open:
        _open_browser(url)
    run(cmd, cwd=repo_path, env=env)

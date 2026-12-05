"""Repository and workspace synchronization for CANFAR and local development."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from canfar_lab import ui
from canfar_lab.cli.context import merge_opts
from canfar_lab.config.settings import get_settings
from canfar_lab.sync import arc_data
from canfar_lab.sync import bus as bus_mod
from canfar_lab.sync.catalog import (
    DEFAULT_REPOSITORIES,
    DEFAULT_SCIENCE_REPOSITORIES,  # noqa: F401 — re-exported for back-compat/tests
    detect_github_user,
    load_catalog,
)
from canfar_lab.sync.engine import SyncEngine
from canfar_lab.sync.watch import DEFAULT_INTERVAL_SECONDS, watch

console = Console()
err_console = Console(stderr=True)

sync_app = typer.Typer(
    name="sync",
    help="Synchronize science repositories between laptop and CANFAR sessions.",
    no_args_is_help=False,
    rich_markup_mode="rich",
)


def resolve_workspace_root(explicit: Path | None = None) -> Path:
    """Resolve the source workspace root: $WORK, /scratch/src, or ~/src."""
    if explicit is not None:
        return explicit.resolve()
    if "WORK" in os.environ:
        return Path(os.environ["WORK"]).resolve()
    if Path("/scratch/src").is_dir():
        return Path("/scratch/src").resolve()

    # Walk up from cwd to detect workspace root containing workspace.toml or astroai/
    cwd = Path.cwd().resolve()
    for parent in [cwd, *cwd.parents]:
        has_catalog = (parent / "workspace.toml").is_file()
        has_orgs = (parent / "astroai").is_dir() and (parent / "opencadc").is_dir()
        if has_catalog or has_orgs:
            return parent
    return (Path.home() / "src").resolve()


@dataclass
class RepoSyncStatus:
    name: str
    path: Path
    exists: bool
    branch: str = ""
    dirty: bool = False
    ahead_origin: int = 0
    behind_origin: int = 0
    ahead_upstream: int = 0
    behind_upstream: int = 0
    upstream_configured: bool = False
    error: str | None = None


def _git_run(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run git; a hung (NFS) or missing git is a failed result, not a traceback."""
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(["git", *args], 124, "", str(exc))


def discover_repos(root: Path) -> list[str]:
    """``org/name`` for every git checkout two levels below *root*."""
    try:
        found = {f"{git.parent.parent.name}/{git.parent.name}" for git in root.glob("*/*/.git")}
    except OSError:
        found = set()
    return sorted(found)


def inspect_repo(repo_slug: str, root: Path) -> RepoSyncStatus:
    org, name = repo_slug.split("/", 1)
    if (root / org / name).exists():
        target = root / org / name
    elif (root / name).exists() and root.name == org:
        target = root / name
    elif (root / org).is_dir():
        target = root / org / name
    else:
        target = root / org / name

    if not target.is_dir() or not (target / ".git").exists():
        return RepoSyncStatus(name=repo_slug, path=target, exists=False)

    status = RepoSyncStatus(name=repo_slug, path=target, exists=True)

    # Branch
    b_res = _git_run(["branch", "--show-current"], target)
    status.branch = b_res.stdout.strip() or "DETACHED"

    # Dirty
    diff_res = _git_run(["status", "--porcelain"], target)
    status.dirty = bool(diff_res.stdout.strip())

    # Remotes
    remotes_res = _git_run(["remote"], target)
    remotes = set(remotes_res.stdout.split())
    status.upstream_configured = "upstream" in remotes

    # Origin ahead/behind
    if "origin" in remotes and status.branch != "DETACHED":
        ab_res = _git_run(
            ["rev-list", "--left-right", "--count", f"origin/{status.branch}...{status.branch}"],
            target,
        )
        if ab_res.returncode == 0:
            parts = ab_res.stdout.strip().split()
            if len(parts) == 2:
                status.behind_origin = int(parts[0])
                status.ahead_origin = int(parts[1])
        else:
            # No origin/<branch>: a branch origin has never seen. Its commits
            # exist only here, so count what no origin branch has.
            new_res = _git_run(["rev-list", "--count", "HEAD", "--not", "--remotes=origin"], target)
            if new_res.returncode == 0 and new_res.stdout.strip().isdigit():
                status.ahead_origin = int(new_res.stdout.strip())

    # Upstream ahead/behind (comparing against upstream/main)
    if "upstream" in remotes:
        up_res = _git_run(["rev-list", "--left-right", "--count", "upstream/main...HEAD"], target)
        if up_res.returncode == 0:
            parts = up_res.stdout.strip().split()
            if len(parts) == 2:
                status.behind_upstream = int(parts[0])
                status.ahead_upstream = int(parts[1])

    return status


@sync_app.command("status")
def cmd_status(
    ctx: typer.Context,
    root: Annotated[
        Path | None,
        typer.Option(
            "--root", "-r", help="Workspace root (default: $WORK, /scratch/src, or ~/src)."
        ),
    ] = None,
    all_repos: Annotated[bool, typer.Option("--all", help="Scan all discovered repos.")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Machine-readable output.")] = False,
) -> None:
    """Show sync status for core science repositories."""
    opts = merge_opts(ctx, json_output=json_output)
    ws_root = resolve_workspace_root(root)
    slugs = list(DEFAULT_REPOSITORIES)
    if all_repos:
        slugs += [slug for slug in discover_repos(ws_root) if slug not in slugs]
    statuses = [inspect_repo(slug, ws_root) for slug in slugs]
    if opts.json:
        repos = [
            {
                "name": st.name,
                "exists": st.exists,
                "branch": st.branch,
                "dirty": st.dirty,
                "ahead_origin": st.ahead_origin,
                "behind_origin": st.behind_origin,
                "ahead_upstream": st.ahead_upstream,
                "behind_upstream": st.behind_upstream,
                "upstream": st.upstream_configured,
            }
            for st in statuses
        ]
        ui.print_json({"ok": True, "root": str(ws_root), "repos": repos})
        return
    console.print(f"[bold]Workspace Root:[/bold] {ws_root}")
    gh_user = detect_github_user()
    if gh_user:
        console.print(f"[bold]Active User / Fork Owner:[/bold] {gh_user}")

    table = Table(title="Repository Synchronization Status")
    table.add_column("Repository", style="cyan")
    table.add_column("Branch", style="magenta")
    table.add_column("Dirty?", justify="center")
    table.add_column("vs Origin (Forks)", justify="center")
    table.add_column("vs Upstream (Canon)", justify="center")
    table.add_column("Status", style="green")

    for st in statuses:
        if not st.exists:
            table.add_row(st.name, "-", "-", "-", "-", "[dim]Not Cloned[/dim]")
            continue

        dirty_str = "[red]Dirty[/red]" if st.dirty else "[green]Clean[/green]"
        origin_str = f"+{st.ahead_origin} / -{st.behind_origin}"
        upstream_str = (
            f"+{st.ahead_upstream} / -{st.behind_upstream}"
            if st.upstream_configured
            else "[dim]No Upstream[/dim]"
        )

        state = "In Sync"
        if st.ahead_origin > 0:
            state = "[yellow]Unpushed[/yellow]"
        if st.behind_upstream > 0:
            state = "[cyan]Update Available[/cyan]"
        if st.dirty:
            state = "[red]Uncommitted[/red]"

        table.add_row(st.name, st.branch, dirty_str, origin_str, upstream_str, state)

    console.print(table)


@sync_app.command("dirty")
def cmd_dirty(
    ctx: typer.Context,
    root: Annotated[Path | None, typer.Option("--root", "-r")] = None,
) -> None:
    """Exit with code 1 if any repository has uncommitted or unpushed changes."""
    opts = merge_opts(ctx)
    ws_root = resolve_workspace_root(root)
    dirty_repos: list[str] = []
    rows: list[dict[str, Any]] = []

    for repo_slug in DEFAULT_REPOSITORIES:
        st = inspect_repo(repo_slug, ws_root)
        if st.exists and (st.dirty or st.ahead_origin > 0):
            reason = []
            if st.dirty:
                reason.append("uncommitted changes")
            if st.ahead_origin > 0:
                reason.append(f"{st.ahead_origin} commits unpushed to origin")
            dirty_repos.append(f"{st.name}: {', '.join(reason)}")
            rows.append(
                {
                    "name": st.name,
                    "branch": st.branch,
                    "dirty": st.dirty,
                    "ahead_origin": st.ahead_origin,
                }
            )

    if opts.json:
        ui.print_json({"ok": not rows, "root": str(ws_root), "dirty": rows})
        if rows:
            raise typer.Exit(1)
        return
    if dirty_repos:
        err_console.print("[bold red]Unsaved work detected:[/bold red]")
        for item in dirty_repos:
            err_console.print(f"  - {item}")
        raise typer.Exit(1)

    console.print("[green]All repositories clean and in sync with origin.[/green]")


@sync_app.command("push")
def cmd_push(
    ctx: typer.Context,
    root: Annotated[Path | None, typer.Option("--root", "-r")] = None,
) -> None:
    """Push committed changes on current branch to origin for all repositories."""
    opts = merge_opts(ctx)
    ws_root = resolve_workspace_root(root)
    pushed: list[dict[str, Any]] = []
    failed = False
    for repo_slug in DEFAULT_REPOSITORIES:
        st = inspect_repo(repo_slug, ws_root)
        if not st.exists or st.ahead_origin == 0 or st.branch == "DETACHED":
            continue
        row: dict[str, Any] = {"name": st.name, "branch": st.branch, "ok": True}
        pushed.append(row)
        if opts.dry_run:
            row["detail"] = f"would push {st.ahead_origin} commit(s)"
            if not opts.json:
                console.print(f"{st.name} ({st.branch}): {row['detail']}", markup=False)
            continue
        if not opts.json:
            console.print(f"[bold cyan]Pushing {st.name} ({st.branch}) to origin...[/bold cyan]")
        res = _git_run(["push", "-u", "origin", st.branch], st.path)
        if res.returncode != 0:
            failed = True
            row.update(ok=False, detail=res.stderr.strip())
            if not opts.json:
                err_console.print(f"[red]Failed to push {st.name}:[/red]")
                err_console.print(res.stderr, markup=False)
        else:
            row["detail"] = "pushed"
            if not opts.json:
                console.print(f"[green]Pushed {st.name}.[/green]")
    if opts.json:
        ui.print_json({"ok": not failed, "root": str(ws_root), "pushed": pushed})
    if failed:
        raise typer.Exit(1)


@sync_app.command("bootstrap")
def cmd_bootstrap(
    ctx: typer.Context,
    root: Annotated[Path | None, typer.Option("--root", "-r")] = None,
    user: Annotated[
        str | None, typer.Option("--user", "-u", help="GitHub user for fork remotes.")
    ] = None,
) -> None:
    """Clone missing repositories and configure fork origin and canonical upstream."""
    opts = merge_opts(ctx)
    ws_root = resolve_workspace_root(root)
    gh_user = user or detect_github_user()
    # "" (not None): never fall back to detection a second time.
    engine = SyncEngine(
        ws_root, list(DEFAULT_REPOSITORIES), side="session", github_user=gh_user or ""
    )
    rows: list[dict[str, Any]] = []
    for repo_slug in DEFAULT_REPOSITORIES:
        dest = engine.repo_path(repo_slug)
        if dest.exists():
            rows.append({"slug": repo_slug, "status": "exists", "detail": str(dest)})
            continue
        if opts.dry_run:
            rows.append({"slug": repo_slug, "status": "ok", "detail": f"would clone to {dest}"})
            continue
        if not opts.json:
            console.print(f"[cyan]Cloning {repo_slug} -> {dest}...[/cyan]")
        # One clone path for both commands: fork-first, timeouts, no prompts.
        ok, detail = engine._clone(repo_slug)
        rows.append({"slug": repo_slug, "status": "ok" if ok else "error", "detail": detail})
        if not opts.json:
            if ok:
                console.print(f"[green]{detail}[/green]")
            else:
                err_console.print(f"{repo_slug}: {detail}", markup=False, style="red")
    failed = any(row["status"] == "error" for row in rows)
    if opts.json:
        ui.print_json({"ok": not failed, "root": str(ws_root), "repos": rows})
    if failed:
        raise typer.Exit(1)


@sync_app.callback(invoke_without_command=True)
def default_sync(
    ctx: typer.Context,
    root: Annotated[Path | None, typer.Option("--root", "-r")] = None,
) -> None:
    """Default: Fetch and sync all repositories against upstream and origin."""
    if ctx.invoked_subcommand is not None:
        return

    opts = merge_opts(ctx)
    ws_root = resolve_workspace_root(root)

    def say(text: str) -> None:
        if not opts.json:
            console.print(text)

    say(f"[bold]Syncing repositories in:[/bold] {ws_root}")

    seen = 0
    skipped_dirty: list[str] = []
    rows: list[dict[str, Any]] = []
    for repo_slug in DEFAULT_REPOSITORIES:
        st = inspect_repo(repo_slug, ws_root)
        if not st.exists:
            continue
        seen += 1

        say(f"… fetching {st.name}")
        fetch = _git_run(["fetch", "--all", "--prune"], st.path)
        row: dict[str, Any] = {
            "name": st.name,
            "branch": st.branch,
            "fetched": not fetch.returncode,
        }
        rows.append(row)

        # Fast-forward main if clean
        if st.branch == "main" and not st.dirty:
            target_remote = "upstream" if st.upstream_configured else "origin"
            ff_res = _git_run(["merge", "--ff-only", f"{target_remote}/main"], st.path)
            if ff_res.returncode == 0:
                row["status"] = "fast-forwarded"
                say(f"  [green]Fast-forwarded {st.name} to {target_remote}/main[/green]")
            else:
                row["status"] = "diverged"
                say(f"  [yellow]Cannot fast-forward {st.name}; divergence detected[/yellow]")
        elif st.dirty:
            row["status"] = "skipped-dirty"
            skipped_dirty.append(st.name)
            say(f"  [dim]Skipped merge for dirty repo {st.name}[/dim]")
        else:
            row["status"] = "fetched"
    if opts.json:
        ui.print_json({"ok": True, "root": str(ws_root), "repos": rows})
        return
    if seen == 0:
        console.print("[yellow]No clones under this root.[/yellow] Next: canfar lab sync bootstrap")
    elif skipped_dirty:
        console.print(
            "Dirty repos were left as-is. Next on this computer: canfar lab sync push. "
            "Next in the session: canfar lab sync"
        )


# --- Desk ↔ session exchange (docs/desk-sync.md §6) ---------------------------


def _on_session() -> bool:
    names = {key.upper() for key in os.environ}
    return "SKAHA_SESSIONID" in names or "SKAHA_HOSTNAME" in names


def _mailbox_path(settings: Any, override: Path | None) -> Path:
    return bus_mod.mailbox_dir(override=override if override is not None else settings.sync_mailbox)


def _mailbox_shared(settings: Any, override: Path | None) -> bool:
    return bool(
        override
        or settings.sync_mailbox
        or os.environ.get(bus_mod.MAILBOX_ENV, "").strip()
        or _on_session()
    )


@sync_app.command("exchange")
def cmd_exchange(
    ctx: typer.Context,
    to: Annotated[
        str,
        typer.Option(
            "--to",
            help="Direction: `canfar` (desk → session) or `desktop` (session → desk).",
        ),
    ],
    root: Annotated[Path | None, typer.Option("--root", "-r")] = None,
    repos: Annotated[
        list[str] | None,
        typer.Option("--repos", help="Limit to repos (short names ok; repeatable)."),
    ] = None,
    repos_file: Annotated[
        Path | None, typer.Option("--repos-file", help="workspace.toml-style catalog.")
    ] = None,
    mailbox: Annotated[
        Path | None, typer.Option("--mailbox", help="Sync mailbox override.")
    ] = None,
    mode: Annotated[
        str | None, typer.Option("--publish-mode", help="commit|report (default from config).")
    ] = None,
    message: Annotated[str | None, typer.Option("--message", help="Auto-commit message.")] = None,
    bootstrap: Annotated[
        bool,
        typer.Option("--bootstrap/--no-bootstrap", help="Let the session clone missing repos."),
    ] = True,
) -> None:
    """Publish local commits, then ring the other side through the shared mailbox.

    `--to canfar` (desk): commit + push, then drop a request the session
    watcher answers with bootstrap + fast-forward. `--to desktop` (session):
    commit + push, then drop the event the desk absorbs (rebase).
    """
    if to not in ("canfar", "desktop"):
        raise typer.BadParameter("--to must be `canfar` or `desktop`")
    opts = merge_opts(ctx)
    settings = get_settings()
    ws_root = resolve_workspace_root(root)
    catalog = load_catalog(ws_root, repos_file=repos_file)
    side = "desk" if to == "canfar" else "session"
    engine = SyncEngine(ws_root, catalog, side=side, exclude=settings.sync_exclude)
    report = engine.publish(
        repos=repos,
        mode=mode or settings.sync_publish_mode,
        message=message,
        dry_run=opts.dry_run,
    )
    box = _mailbox_path(settings, mailbox)
    result: dict[str, Any] = {
        "to": to,
        "root": str(ws_root),
        "mailbox": str(box),
        "shared_mailbox": _mailbox_shared(settings, mailbox),
        "published": report.to_dict(),
    }
    if not opts.dry_run:
        bus_mod.ensure(box)
        payload_repos = [
            {"slug": rec.slug, "head": rec.head} for rec in report.repos if rec.status != "missing"
        ]
        if to == "canfar":
            ready = bus_mod.read_ready(mailbox=box)
            request = bus_mod.request_payload(
                side=bus_mod.DESK, root=ws_root, repos=payload_repos, bootstrap=bootstrap
            )
            path = bus_mod.enqueue("requests", request, mailbox=box)
            result.update({"request": path.name, "session_ready": bool(ready)})
            if not _on_session():
                arc = arc_data.bridge(box, direction="push")
                result["arc"] = arc
                if arc.get("transport") == "arc" and arc.get("ok"):
                    result["shared_mailbox"] = True
        else:
            event = bus_mod.event_payload(
                side=bus_mod.SESSION, root=ws_root, report=report.to_dict()
            )
            path = bus_mod.enqueue("events", event, mailbox=box)
            result.update({"event": path.name})

    if opts.json:
        ui.print_json(result)
        return

    for rec in report.repos:
        console.print(f"  {rec.slug:<28} {rec.status:<14} {rec.detail}")
    if opts.dry_run:
        ui.print_hint("dry-run: nothing pushed, no mailbox message sent")
        return
    if to == "canfar":
        if result.get("session_ready"):
            ui.print_ok(f"Request {result['request']} queued; the session watcher will pull.")
        elif result.get("shared_mailbox"):
            ui.print_warn(
                f"No session watcher seen; request {result['request']} keeps 30 min and "
                "is picked up at session boot."
            )
        else:
            ui.print_warn(
                "Mailbox is laptop-local: the session cannot read it. The push is on "
                "GitHub, so `canfar lab sync` inside the session still pulls it; set "
                "sync_mailbox, or `canfar data` (client v1.5) for the arc:/home doorbell."
            )
    else:
        ui.print_ok(f"Event {result['event']} queued; the desk absorbs it on its next pass.")


@sync_app.command("watch")
def cmd_watch(
    ctx: typer.Context,
    session: Annotated[
        bool, typer.Option("--session", help="Session side: requests → pull.")
    ] = False,
    desk: Annotated[bool, typer.Option("--desk", help="Desk side: events → absorb.")] = False,
    root: Annotated[Path | None, typer.Option("--root", "-r")] = None,
    mailbox: Annotated[
        Path | None, typer.Option("--mailbox", help="Sync mailbox override.")
    ] = None,
    repos_file: Annotated[Path | None, typer.Option("--repos-file")] = None,
    interval: Annotated[
        float, typer.Option("--interval", help="Seconds between passes.")
    ] = DEFAULT_INTERVAL_SECONDS,
    once: Annotated[bool, typer.Option("--once", help="Single pass, then exit.")] = False,
) -> None:
    """Run the mailbox watcher loop (no inotify on /arc: polling by design)."""
    if session and desk:
        raise typer.BadParameter("--session and --desk are mutually exclusive")
    opts = merge_opts(ctx)
    settings = get_settings()
    side = "session" if session else "desk" if desk else ("session" if _on_session() else "desk")
    ws_root = resolve_workspace_root(root)
    catalog = load_catalog(ws_root, repos_file=repos_file)
    engine = SyncEngine(ws_root, catalog, side=side, exclude=settings.sync_exclude)
    box = _mailbox_path(settings, mailbox)

    def say(line: str) -> None:
        if not opts.json:
            console.print(f"[dim]{line}[/dim]")

    if not opts.json:
        console.print(f"[bold]sync watch ({side})[/bold]  root={ws_root}  mailbox={box}")
    processed = watch(
        side=side, engine=engine, mailbox=box, root=ws_root, interval=interval, once=once, say=say
    )
    if opts.json:
        ui.print_json({"side": side, "processed": processed, "mailbox": str(box)})
    elif once:
        ui.print_ok(f"{processed} item(s) processed")

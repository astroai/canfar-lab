"""``canfar lab save`` / ``canfar lab resume``: session snapshots from the shell.

Same code path as the Settings page (:mod:`canfar_lab.session.snapshots`).
The older lockfile-only saves stay reachable: ``save --env-only`` writes one,
and ``resume NAME`` falls back to ``~/.canfar/lab/saves/NAME``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from canfar_lab import ui
from canfar_lab.cli.context import GlobalOpts, merge_opts
from canfar_lab.core.paths import resolve_paths
from canfar_lab.errors import LabError


def _when(raw: object) -> str:
    from canfar_lab.web.onboarding import _when as when

    return when(raw)


def _rows(root: Path | None, env_root: Path) -> list[dict[str, Any]]:
    from canfar_lab.core.project import save_rows
    from canfar_lab.session import snapshots

    rows: list[dict[str, Any]] = []
    for row in snapshots.list_snapshots(root):
        rows.append(
            {
                "type": "snapshot",
                "name": row.get("name"),
                "created_at": row.get("created_at"),
                "auto": bool(row.get("auto")),
                "path": row.get("path"),
                "summary": snapshots.summary(row),
            }
        )
    rows += [{"type": "env", **r} for r in save_rows(env_root)]
    return rows


def _print_list(rows: list[dict[str, Any]], *, json_output: bool) -> None:
    from canfar_lab.web.onboarding import resume_contents

    if json_output:
        ui.print_json(rows)
        return
    if not rows:
        ui.print_hint("No snapshots yet. `canfar lab save` takes one.")
        return
    for row in rows:
        if row["type"] == "snapshot":
            tag = " (automatic)" if row["auto"] else ""
            what = resume_contents(row)
            ui.print_ok(f"{row['name']}{tag} — saved {_when(row['created_at'])}: {what}")
        else:
            ui.print_ok(f"{row['name']} — environment only ({row['kind']}), {row['saved_at']}")
        ui.print_hint(f"  {row['path']}")


def _env_only_save(opts: GlobalOpts, name: str | None, to: Path | None, full: bool) -> None:
    from canfar_lab.core.project import format_dir_size, require_project, save_env

    paths = resolve_paths()
    cwd = Path.cwd()
    save_name = name or cwd.name
    save_dir = to or paths.save_dir / save_name
    kind = require_project(cwd)
    if opts.dry_run:
        payload = {"dry_run": True, "name": save_name, "path": str(save_dir), "kind": kind.value}
        if opts.json:
            ui.print_json({**payload, "full": full})
        else:
            ui.print_ok(f"dry-run: would save '{save_name}' -> {save_dir} ({kind.value})")
        return
    save_env(save_name, save_dir, cwd, full=full)
    if opts.json:
        ui.print_json({"name": save_name, "path": str(save_dir), "kind": kind.value, "full": full})
    else:
        ui.print_ok(f"Saved '{save_name}' -> {save_dir} ({format_dir_size(save_dir)})")


def _print_saved(result: dict[str, Any]) -> None:
    from canfar_lab.session import snapshots
    from canfar_lab.web.onboarding import resume_contents

    what = resume_contents({"summary": snapshots.summary(result)})
    ui.print_ok(f"Saved “{result['name']}”: {what}.")
    ui.print_hint(f"  {result['path']}")
    if result.get("code_mode") == "refs":
        ui.print_hint("  Code: branches and unpushed work (the folder itself stays on /arc).")
    for chat in result.get("chats") or []:
        if chat.get("skipped"):
            ui.print_warn(f"Left out {chat['rel']}: {chat['skipped']}")
    for repo in result.get("repos") or []:
        if repo.get("note"):
            ui.print_warn(f"{repo['path']}: {repo['note']}")
    for warning in result.get("warnings") or []:
        ui.print_warn(warning)
    ui.print_hint("  Next session: `canfar lab resume`")


def _print_resumed(result: dict[str, Any]) -> None:
    ui.print_ok(f"Resumed “{result['name']}” into {result['src']}.")
    if result["restored"]:
        ui.print_hint(f"  code: {', '.join(result['restored'])}")
    if result["skipped"]:
        # --yes replaces folders from a code tarball; a re-cloned repo is never replaced.
        how = "" if result.get("repo_results") else " (--yes replaces)"
        ui.print_hint(f"  kept as it was: {', '.join(result['skipped'])}{how}")
    for repo in result.get("repo_results") or []:
        if repo.get("status") == "failed":
            ui.print_warn(f"{repo['path']}: {repo.get('error')}")
        elif repo.get("note"):
            ui.print_warn(f"{repo['path']}: {repo['note']}")
    chats = [c for c in result.get("chats") or [] if c.get("ok")]
    if chats or (result.get("dsh") or {}).get("restored"):
        agents = sorted({str(c["agent"]) for c in chats})
        label = ", ".join(agents + (["Chat"] if result["dsh"].get("restored") else []))
        ui.print_hint(f"  chats: {label}")
    if result.get("tabs"):
        ui.print_hint(f"  tabs: {len(result['tabs'].get('tabs') or [])}, reopened by Studio")
    for env in result.get("envs") or []:
        if env.get("install") and not env["install"].get("ok"):
            ui.print_warn(
                f"{env['path']}: `{env['command']}` failed: {env['install'].get('error')}"
            )
        elif not env.get("ready"):
            ui.print_hint(f"  to rebuild {env['path']}: `cd {env['path']} && {env['command']}`")


def _resume_env_save(opts: GlobalOpts, name: str, to: Path | None, from_path: Path | None) -> None:
    """The lockfile-only saves of canfar-lab 0.8 and older (``save --env-only``)."""
    from canfar_lab.core.project import resolve_save_dir, restore_env, restore_env_replacing

    paths = resolve_paths()
    dest = to or paths.work_dir / name
    nonempty = dest.is_dir() and any(dest.iterdir())
    # A save holds env files only, never source. In a git checkout, restore
    # those files in place and keep the code.
    checkout = (dest / ".git").exists()
    if dest.exists() and dest.is_file():
        raise LabError(f"Target exists and is a file: {dest}")
    if nonempty:
        if checkout:
            ui.print_warn(f"{dest} is a git checkout: code kept, env files replaced.")
        else:
            ui.print_warn(f"Target exists and is not empty: {dest}")
        if not opts.yes and not opts.dry_run:
            ui.print_hint("  Use --yes to continue, or pass a different --to.")
            raise typer.Exit(1)
    save_dir = resolve_save_dir(name, paths.save_dir, from_path)
    if opts.dry_run:
        if opts.json:
            ui.print_json(
                {
                    "dry_run": True,
                    "name": name,
                    "from": str(save_dir),
                    "path": str(dest),
                    "replace": nonempty and not checkout,
                    "in_place": nonempty and checkout,
                }
            )
        else:
            ui.print_ok(f"dry-run: would restore '{name}' -> {dest}")
        return
    with ui.progress_task("Restoring environment...", quiet=opts.quiet):
        if nonempty and not checkout:
            restore_env_replacing(save_dir, dest)
        else:
            restore_env(save_dir, dest)
    if opts.json:
        ui.print_json({"name": name, "from": str(save_dir), "path": str(dest)})
    else:
        ui.print_ok(f"Restored in {dest}")
        ui.print_hint(f"  `cd {dest}`")


def register(app: typer.Typer) -> None:
    @app.command()
    def save(
        ctx: typer.Context,
        name: Annotated[
            str | None, typer.Argument(help="Snapshot name (default: the date and time).")
        ] = None,
        to: Annotated[
            Path | None,
            typer.Option("--to", help="Folder for snapshots, e.g. /arc/projects/GROUP/snapshots."),
        ] = None,
        from_path: Annotated[
            Path | None,
            typer.Option("--from", help="With --list, the folder to list."),
        ] = None,
        full: Annotated[
            bool, typer.Option("--full", help="Also pack .pixi / .venv (much larger).")
        ] = False,
        env_only: Annotated[
            bool,
            typer.Option(
                "--env-only", help="Only the lockfiles of the project in this folder (old save)."
            ),
        ] = False,
        no_chats: Annotated[
            bool, typer.Option("--no-chats", help="Leave Chat and agent chats out.")
        ] = False,
        code: Annotated[
            str,
            typer.Option(
                "--code",
                help="auto: copy code on $SCRATCH, branches + unpushed work for code on /arc; "
                "tar: always copy; refs: never copy.",
            ),
        ] = "auto",
        list_flag: Annotated[
            bool, typer.Option("--list", "-l", help="List snapshots and saves.")
        ] = False,
        json_output: Annotated[
            bool, typer.Option("--json", help="Machine-readable output.")
        ] = False,
    ) -> None:
        """Save this session: code and branches, environments, agent chats, open tabs.

        `canfar lab resume` brings it all back in a new session.

        Examples:
            canfar lab save
            canfar lab save before-refactor
            canfar lab save --to /arc/projects/GROUP/snapshots
            canfar lab save --list
            canfar lab save mylab --env-only        # lockfiles of this project only
        """
        from canfar_lab.session import snapshots

        opts = merge_opts(ctx, json_output=json_output)
        paths = resolve_paths()
        if list_flag:
            if name or to or full or env_only:
                ui.print_error("--list cannot be combined with NAME, --to, --full or --env-only")
                raise typer.Exit(1)
            _print_list(_rows(from_path, from_path or paths.save_dir), json_output=opts.json)
            return
        if from_path is not None:
            ui.print_error("--from is only valid with --list (use --to to choose where to write)")
            raise typer.Exit(1)
        try:
            if env_only:
                _env_only_save(opts, name, to, full)
                return
            if opts.dry_run:
                root = to or snapshots.snapshot_root()
                payload = {"dry_run": True, "name": name or "(date and time)", "root": str(root)}
                if opts.json:
                    ui.print_json(payload)
                else:
                    ui.print_ok(f"dry-run: would save a snapshot to {root}")
                return
            log = (lambda _l: None) if (opts.json or opts.quiet) else ui.print_hint
            result = snapshots.save(
                name,
                root=to,
                include_envs=full,
                include_dsh=not no_chats,
                include_chats=not no_chats,
                code=code,
                log=log,
            )
        except (LabError, OSError) as exc:
            ui.print_error(str(exc))
            raise typer.Exit(1) from exc
        if opts.json:
            ui.print_json(result)
        else:
            _print_saved(result)

    @app.command()
    def resume(
        ctx: typer.Context,
        name: Annotated[
            str | None, typer.Argument(help="Snapshot name (default: the newest).")
        ] = None,
        last: Annotated[bool, typer.Option("--last", help="The newest snapshot.")] = False,
        list_flag: Annotated[
            bool, typer.Option("--list", "-l", help="List snapshots and saves.")
        ] = False,
        to: Annotated[
            Path | None,
            typer.Option("--to", help="Code folder to restore into (default: your code folder)."),
        ] = None,
        from_path: Annotated[
            Path | None,
            typer.Option("--from", help="Snapshot folder, or a folder of snapshots or saves."),
        ] = None,
        install: Annotated[
            bool,
            typer.Option(
                "--install", help="Rebuild pixi / uv environments now (can take minutes)."
            ),
        ] = False,
        no_chats: Annotated[
            bool, typer.Option("--no-chats", help="Leave Chat and agent chats out.")
        ] = False,
        yes: Annotated[
            bool,
            typer.Option(
                "--yes",
                "-y",
                help="Replace projects that exist (the current copy is moved aside, not deleted).",
            ),
        ] = False,
        json_output: Annotated[
            bool, typer.Option("--json", help="Machine-readable output.")
        ] = False,
    ) -> None:
        """Pick up where you left off: code at its branches, environments, chats, tabs.

        Without NAME, resumes the newest snapshot. Projects that already exist
        are kept unless --yes. An older environment-only save (`save --env-only`)
        is restored the old way.

        Examples:
            canfar lab resume
            canfar lab resume --list
            canfar lab resume before-refactor --install
            canfar lab resume --from /arc/projects/GROUP/snapshots
        """
        from canfar_lab.session import snapshots

        opts = merge_opts(ctx, yes=yes, json_output=json_output)
        paths = resolve_paths()
        root = from_path
        if from_path is not None and snapshots.is_snapshot(from_path):
            root, name = from_path.parent, name or from_path.name
        if list_flag:
            _print_list(_rows(root, from_path or paths.save_dir), json_output=opts.json)
            return
        try:
            if name and last:
                raise LabError("Pass a NAME or --last, not both.")
            if name and not snapshots.is_snapshot((root or snapshots.snapshot_root()) / name):
                _resume_env_save(opts, name, to, from_path)
                return
            if not name:
                rows = snapshots.list_snapshots(root)
                if not rows:
                    raise LabError("No snapshots yet.", hint="canfar lab save")
                name = str(rows[0]["name"])
            if opts.dry_run:
                row = snapshots.get_snapshot(name, root)
                if opts.json:
                    ui.print_json({"dry_run": True, "name": name, "path": row["path"]})
                else:
                    ui.print_ok(f"dry-run: would resume “{name}” from {row['path']}")
                return
            log = (lambda _l: None) if (opts.json or opts.quiet) else ui.print_hint
            result = snapshots.restore(
                name,
                root=root,
                target=to,
                overwrite=opts.yes,
                install_envs=install,
                include_dsh=not no_chats,
                include_chats=not no_chats,
                log=log,
            )
        except (LabError, OSError) as exc:
            ui.print_error(str(exc))
            raise typer.Exit(1) from exc
        if opts.json:
            ui.print_json(result)
        else:
            _print_resumed(result)

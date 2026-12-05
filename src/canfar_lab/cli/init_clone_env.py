from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Annotated

import typer

from canfar_lab import ui
from canfar_lab.cli.context import get_opts
from canfar_lab.config.settings import get_settings
from canfar_lab.core.git import git_init_and_commit
from canfar_lab.core.paths import resolve_paths
from canfar_lab.core.session_common import ensure_writable_dir
from canfar_lab.errors import LabError
from canfar_lab.utils.subprocess import run_capture

_DEFAULT_CLONE_ORG = "astroai"


def _gh_login() -> str | None:
    try:
        login = run_capture(["gh", "api", "user", "-q", ".login"])
    except LabError:
        return None
    return login or None


def _gh_repo_exists(spec: str) -> bool:
    result = subprocess.run(
        ["gh", "repo", "view", spec, "--json", "name"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def resolve_clone_spec(spec: str) -> str:
    """Pass through owner/name. A bare name tries $gh-user then astroai."""
    if "/" in spec:
        return spec
    owners: list[str] = []
    login = _gh_login()
    if login:
        owners.append(login)
    if _DEFAULT_CLONE_ORG not in owners:
        owners.append(_DEFAULT_CLONE_ORG)
    tried = [f"{owner}/{spec}" for owner in owners]
    for candidate in tried:
        if _gh_repo_exists(candidate):
            return candidate
    raise LabError(
        f"No GitHub repo {spec!r} under {' or '.join(tried)}",
        hint="Pass owner/name, or `gh auth login` so your user is tried first.",
    )


def _src_dir(path: Path) -> Path:
    """Expand ``~``, mkdir, and refuse a non-writable source directory."""
    path = path.expanduser()
    if not ensure_writable_dir(path):
        raise LabError(
            f"Source directory is not writable: {path}",
            hint="On CANFAR use $SCRATCH/src ($WORK). Else $HOME/src or /arc/projects/<group>.",
        )
    return path.resolve()


def _init_impl(
    ctx: typer.Context,
    name: str,
    uv_project: bool,
    no_git: bool,
    no_gh: bool,
    src_dir: Path | None,
    with_dsh: bool = False,
) -> None:
    from canfar_lab.core.project import init_project

    opts = get_opts(ctx)
    settings = get_settings()
    if not uv_project and settings.default_pm == "uv":
        uv_project = True
    paths = resolve_paths()
    if opts.dry_run:
        # Nothing is created, not even the parent folder.
        parent = src_dir.expanduser().resolve() if src_dir is not None else paths.work_dir
    else:
        try:
            parent = _src_dir(src_dir) if src_dir is not None else paths.work_dir
        except LabError as exc:
            ui.print_error(str(exc))
            raise typer.Exit(1) from exc
    target = parent / name
    if target.exists() and any(target.iterdir()):
        ui.print_error(f"Directory exists and is not empty: {target}")
        raise typer.Exit(1)
    if opts.dry_run:
        planned = "uv" if uv_project else "pixi"
        if opts.json:
            ui.print_json({"ok": True, "dry_run": True, "path": str(target), "kind": planned})
        else:
            ui.print_ok(f"dry-run: would create a {planned} project at {target}")
        return
    try:
        with ui.progress_task("Initializing project...", quiet=opts.quiet):
            kind = init_project(target, use_uv=uv_project)
            if not no_git:
                git_init_and_commit(target)
    except LabError as exc:
        ui.print_error(str(exc))
        raise typer.Exit(1) from exc
    ui.print_ok(f"Project ready: {target}")
    if with_dsh:
        from canfar_lab.panel import scaffold_repo_dsh

        for path in scaffold_repo_dsh(target):
            ui.print_ok(f"dsh scaffold: {path}")
    if opts.json:
        ui.print_json({"ok": True, "path": str(target), "kind": kind.value})
        return
        ui.print_hint('  `canfar lab studio review run . "C1: ...; C2: ..." my-slug`')
    ui.print_hint(f"  `cd {target}`")
    ui.print_hint("  `pixi add python numpy`" if kind.value == "pixi" else "  `uv add numpy`")
    if not no_gh and shutil.which("gh") and not no_git:
        ui.print_hint(f"  `gh repo create {name} --private --source=. --push`")


def _gh_fork_parent(spec: str) -> str | None:
    """Return parent owner/name when ``spec`` is a GitHub fork, else None."""
    try:
        parent = run_capture(
            [
                "gh",
                "repo",
                "view",
                spec,
                "--json",
                "isFork,parent",
                "-q",
                "if .isFork then .parent.nameWithOwner else empty end",
            ]
        ).strip()
    except LabError:
        return None
    return parent or None


def _finalize_clone(
    dest: Path,
    repo: str,
    *,
    ref: str | None,
) -> str:
    """Checkout ``ref`` if given, wire upstream for forks, return short HEAD SHA."""
    from canfar_lab.core.git import git_ensure_upstream, git_head_sha, git_sync_from_origin

    if ref:
        git_sync_from_origin(dest, ref=ref, force=True)
    parent = _gh_fork_parent(repo)
    if parent:
        git_ensure_upstream(dest, parent)
    return git_head_sha(dest)


def register(app: typer.Typer) -> None:
    @app.command("init")
    def init_cmd(
        ctx: typer.Context,
        name: Annotated[str, typer.Argument(help="Project directory name.")],
        uv_project: Annotated[bool, typer.Option("--uv")] = False,
        no_git: Annotated[bool, typer.Option("--no-git")] = False,
        no_gh: Annotated[bool, typer.Option("--no-gh")] = False,
        src_dir: Annotated[
            Path | None,
            typer.Option(
                "--dir",
                help="Source directory (default: $SRCDIR).",
            ),
        ] = None,
        with_dsh: Annotated[
            bool,
            typer.Option("--with-dsh", help="Scaffold .dsh/ review-panel patch + README."),
        ] = False,
    ) -> None:
        """Create a new pixi or uv project under the work directory.

        Examples:
            canfar lab init mylab
            canfar lab init mylab --uv
            canfar lab init mylab --dir ~/src
            canfar lab init mylab --with-dsh
        """
        _init_impl(ctx, name, uv_project, no_git, no_gh, src_dir, with_dsh=with_dsh)

    @app.command()
    def clone(
        ctx: typer.Context,
        repos: Annotated[
            list[str] | None,
            typer.Argument(help="GitHub repo(s): owner/name, or a name (your user, then astroai)."),
        ] = None,
        to: Annotated[
            Path | None,
            typer.Option("--to", help="Destination directory (one repo only)."),
        ] = None,
        src_dir: Annotated[
            Path | None,
            typer.Option(
                "--dir",
                help="Source directory (parent for clones; default: $SRCDIR / $WORK).",
            ),
        ] = None,
        from_env: Annotated[str | None, typer.Option("--from-env")] = None,
        from_path: Annotated[Path | None, typer.Option("--from")] = None,
        update: Annotated[
            bool,
            typer.Option(
                "--update",
                help="If the dest already exists, fetch+ff from origin (latest fork tip).",
            ),
        ] = False,
        ref: Annotated[
            str | None,
            typer.Option(
                "--ref",
                help="Branch, tag, or commit SHA to check out after clone/update.",
            ),
        ] = None,
        force: Annotated[
            bool,
            typer.Option(
                "--force",
                help="With --update, hard-reset a dirty tree to the target tip.",
            ),
        ] = False,
    ) -> None:
        """Clone GitHub repo(s) into your code folder ($WORK, default $SCRATCH/src); install deps.

        Prefers your GitHub user fork when given a bare name. Use ``--update`` so
        jobs/sessions refresh to the latest pushed tip on origin. ``--ref`` pins a
        branch/SHA. Prints the short HEAD SHA so job scripts can record what ran.

        Examples:
            canfar lab clone myproject
            canfar lab clone you/myproject --update
            canfar lab clone you/myproject --ref topic
            canfar lab clone --from-env ml-base myorg/myproject
            canfar lab clone owner/repo --to $WORK/custom
        """
        from canfar_lab.core.git import git_ensure_upstream, git_head_sha, git_sync_from_origin
        from canfar_lab.core.project import (
            bootstrap_lock,
            detect_project,
            install_project,
            resolve_save_dir,
            warm_cache,
        )
        from canfar_lab.utils.subprocess import run

        opts = get_opts(ctx)
        settings = get_settings()
        from_env = from_env or settings.clone_from_env
        names = list(repos or [])
        if not names:
            ui.print_error("clone needs a repo name")
            ui.print_hint("  canfar lab clone myproject")
            ui.print_hint("  canfar lab clone owner/repo")
            ui.print_hint("  canfar lab clone myproject --update")
            raise typer.Exit(1)
        if to is not None and src_dir is not None:
            ui.print_error("--dir and --to cannot be combined")
            ui.print_hint("  --dir is the parent; --to is the exact destination for one repo")
            raise typer.Exit(1)
        if to is not None and len(names) != 1:
            ui.print_error("--to only works with one repo")
            raise typer.Exit(1)
        if from_path and not from_env:
            ui.print_error("--from requires --from-env <name>")
            raise typer.Exit(1)
        if force and not update:
            ui.print_error("--force requires --update")
            raise typer.Exit(1)
        if shutil.which("gh") is None:
            ui.print_error("gh required.\n  `gh auth login`")
            raise typer.Exit(1)
        paths = resolve_paths()
        try:
            parent = _src_dir(src_dir) if src_dir is not None else paths.work_dir
        except LabError as exc:
            ui.print_error(str(exc))
            raise typer.Exit(1) from exc
        ui.print_hint(f"  work dir: {parent}")
        jobs: list[tuple[str, Path]] = []
        for raw in names:
            try:
                repo = resolve_clone_spec(raw)
            except LabError as exc:
                ui.print_error(str(exc))
                raise typer.Exit(1) from exc
            dest = to.expanduser() if to is not None else parent / repo.rsplit("/", 1)[-1]
            jobs.append((repo, dest))

        failed = 0
        save_dir: Path | None = None
        if opts.dry_run and from_env:
            ui.print_hint(f"  would warm caches from '{from_env}'")
        if from_env and not opts.dry_run:
            try:
                save_dir = resolve_save_dir(from_env, paths.save_dir, from_path)
                with ui.progress_task(f"Warming caches from '{from_env}'...", quiet=opts.quiet):
                    warm_cache(save_dir)
            except LabError as exc:
                ui.print_error(str(exc))
                raise typer.Exit(1) from exc

        results: list[dict[str, str]] = []

        def note(repo: str, dest: Path, action: str, **extra: str) -> None:
            results.append({"repo": repo, "path": str(dest), "action": action, **extra})

        for repo, dest in jobs:
            if dest.exists():
                if not update:
                    ui.print_error(f"Target already exists: {dest}")
                    ui.print_hint("  canfar lab clone … --update   # fetch+ff latest from origin")
                    failed += 1
                    note(repo, dest, "failed", error="target already exists")
                    continue
                if opts.dry_run:
                    extra = f" ref={ref}" if ref else ""
                    ui.print_ok(f"dry-run: would update {repo} @ {dest}{extra}")
                    note(repo, dest, "would-update")
                    continue
                try:
                    with ui.progress_task(f"Updating {repo}...", quiet=opts.quiet):
                        sha = git_sync_from_origin(dest, ref=ref, force=force)
                        parent_repo = _gh_fork_parent(repo)
                        if parent_repo:
                            git_ensure_upstream(dest, parent_repo)
                    ui.print_ok(f"Updated: `cd {dest}` @ {sha} ({repo})")
                    note(repo, dest, "updated", sha=sha)
                except LabError as exc:
                    ui.print_error(str(exc))
                    failed += 1
                    note(repo, dest, "failed", error=exc.message)
                continue
            if opts.dry_run:
                extra = f" ref={ref}" if ref else ""
                ui.print_ok(f"dry-run: would clone {repo} -> {dest}{extra}")
                note(repo, dest, "would-clone")
                continue
            try:
                with ui.progress_task(f"Cloning {repo}...", quiet=opts.quiet):
                    run(["gh", "repo", "clone", repo, str(dest)])
                    sha = _finalize_clone(dest, repo, ref=ref)
                kind = detect_project(dest)
                bootstrap = bool(save_dir and kind and bootstrap_lock(save_dir, dest))
                if kind:
                    with ui.progress_task(f"Installing {kind.value}...", quiet=opts.quiet):
                        install_project(dest, bootstrap_lock=bootstrap, quiet=opts.quiet)
            except LabError as exc:
                ui.print_error(str(exc))
                failed += 1
                note(repo, dest, "failed", error=exc.message)
                continue
            sha = sha or git_head_sha(dest)
            ui.print_ok(f"Ready: `cd {dest}` @ {sha} ({repo})")
            note(repo, dest, "cloned", sha=sha)
        if opts.json:
            ui.print_json({"ok": not failed, "repos": results})
        if failed:
            raise typer.Exit(1)

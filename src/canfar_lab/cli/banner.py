from __future__ import annotations

from pathlib import Path

from canfar_lab.core.git import git_status
from canfar_lab.core.paths import quota_used_pct, resolve_paths
from canfar_lab.core.project import detect_project, list_saves
from canfar_lab.core.storage import cwd_arc_project
from canfar_lab.version import display_version, version_info


def show_banner(*, json_output: bool = False) -> None:
    from canfar_lab import ui

    paths = resolve_paths()
    git = git_status()
    saves = list_saves(paths.save_dir)
    cwd = Path.cwd()
    project_kind = detect_project(cwd)
    home_pct = quota_used_pct(paths.home)
    active_arc = cwd_arc_project(cwd)

    if json_output:
        ui.print_json(
            {
                "version": version_info(),
                "work_dir": str(paths.work_dir),
                "scratch_dir": str(paths.scratch_dir) if paths.scratch_dir else None,
                "save_dir": str(paths.save_dir),
                "saves_count": len(saves),
                "git_dirty": git.uncommitted if git.in_repo else None,
                "project": project_kind.value if project_kind else None,
                "home_quota_pct": home_pct,
                "arc_project": (
                    {
                        "name": active_arc.name,
                        "path": str(active_arc.path),
                        "access": active_arc.access,
                        "quota_pct": active_arc.quota.pct if active_arc.quota else None,
                        "quota_free": active_arc.quota.free if active_arc.quota else None,
                    }
                    if active_arc
                    else None
                ),
            }
        )
        return

    ui.print_markup(
        f"[bold #00d7ff]canfar-lab {display_version()} — CANFAR session workbench[/bold #00d7ff]"
    )
    ui.print_hint(f"  work:    {paths.work_dir}  (your code)")
    ui.print_hint(
        f"  scratch: {paths.scratch_dir or '(not mounted)'}  (fast; wiped at session end)"
    )
    ui.print_hint(f"  home:    {paths.home}  (small, kept: logins, keys, environment saves)")
    ui.print_hint(f"  saves:   {len(saves)} in {paths.save_dir}")
    if active_arc is not None:
        q = active_arc.quota
        if q is not None:
            ui.print_hint(
                f"  team:    {active_arc.path} [{active_arc.access}] "
                f"({q.free} free of {q.total}, {q.pct}% used)"
            )
        else:
            ui.print_hint(f"  team:    {active_arc.path} [{active_arc.access}]")
    if home_pct is not None and home_pct >= 80:
        ui.print_warn(f"  home quota: {home_pct}% — see `canfar lab status` for details")
    if git.in_repo and git.uncommitted:
        ui.print_warn("  uncommitted changes — `git add -A && git commit -m 'session work'`")
    if project_kind:
        ui.print_hint(f"  project: {project_kind.value} in {cwd.name}")
        ui.print_hint("  before you leave: `canfar lab save`; next session `canfar lab resume`")
    else:
        ui.print_hint("  start:   `canfar lab init mylab`  ·  `canfar lab clone owner/repo`")
    ui.print_hint("  cluster: `canfar lab cluster start`  ·  `canfar lab run train.py --cpus 2`")
    ui.print_hint("  help:    `canfar lab --help`  ·  overview: `canfar lab status`")

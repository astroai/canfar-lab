"""canfar_lab.session.snapshots: a session's work to /arc and back."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from canfar_lab.errors import LabError
from canfar_lab.session import snapshot_parts as parts
from canfar_lab.session import snapshots, workspace

pytestmark = pytest.mark.skipif(
    not (shutil.which("tar") and shutil.which("zstd") and shutil.which("git")),
    reason="needs tar, zstd and git",
)


@pytest.fixture
def scratch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    scratch = tmp_path / "scratch"
    (scratch / "src").mkdir(parents=True)
    monkeypatch.setenv("SCRATCH", str(scratch))
    monkeypatch.setenv("USER", "tester")
    monkeypatch.setenv("CANFAR_LAB_SNAPSHOT_DIR", str(tmp_path / "arc" / "snapshots"))
    monkeypatch.setenv("HOSTNAME", "session-a")
    return scratch


GIT = ["-c", "user.email=t@t", "-c", "user.name=t"]


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *GIT, *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(path: Path) -> None:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    (path / "pixi.toml").write_text("[workspace]\n", encoding="utf-8")
    (path / "pixi.lock").write_text("lock\n", encoding="utf-8")
    (path / ".gitignore").write_text(".pixi/\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "init")


def _dsh_state(scratch: Path) -> Path:
    state = snapshots.dsh_state_dir(scratch)
    assert state is not None
    (state / "sessions").mkdir(parents=True)
    (state / "sessions" / "a.jsonl").write_text("{}\n", encoding="utf-8")
    (state / "pnpm-store").mkdir()
    (state / "pnpm-store" / "big").write_text("x" * 100, encoding="utf-8")
    return state


def test_save_and_restore_round_trip(scratch: Path) -> None:
    repo = scratch / "src" / "proj"
    _repo(repo)
    (repo / "wip.py").write_text("print('uncommitted')\n", encoding="utf-8")
    (repo / ".pixi" / "envs").mkdir(parents=True)
    (repo / ".pixi" / "envs" / "big").write_text("x" * 1000, encoding="utf-8")
    state = _dsh_state(scratch)

    saved = snapshots.save("s1")
    assert saved["ok"] and saved["dsh_state"] == str(state) and saved["code_mode"] == "tar"
    assert saved["dsh"]["conversations"] == 1
    repo_row = saved["repos"][0]
    assert {k: repo_row[k] for k in ("path", "branch", "dirty", "ahead")} == {
        "path": "proj",
        "branch": "main",
        "dirty": 1,
        "ahead": None,
    }
    assert saved["envs"] == [
        {
            "path": "proj",
            "kind": "pixi",
            "command": "pixi install",
            "files": ["pixi.lock", "pixi.toml"],
            "auto": True,
        }
    ]
    assert [r["name"] for r in snapshots.list_snapshots()] == ["s1"]

    # New session: empty scratch.
    shutil.rmtree(scratch)
    (scratch / "src").mkdir(parents=True)
    result = snapshots.restore("s1")
    assert result["restored"] == ["proj"] and not result["skipped"]
    assert (scratch / "src" / "proj" / "wip.py").read_text() == "print('uncommitted')\n"
    assert (scratch / "src" / "proj" / "pixi.lock").is_file()
    assert not (scratch / "src" / "proj" / ".pixi").exists()
    assert (scratch / "src" / "proj" / ".git").is_dir()
    assert (state / "sessions" / "a.jsonl").read_text() == "{}\n"
    assert not (state / "pnpm-store").exists()  # caches never travel
    assert result["dsh"]["restored"] and not result["dsh"]["restart_required"]
    assert result["envs"][0]["command"] == "pixi install" and not result["envs"][0]["ready"]
    assert parts.resume_choice()["name"] == "s1"


def test_include_envs_keeps_pixi(scratch: Path) -> None:
    (scratch / "src" / "p" / ".pixi").mkdir(parents=True)
    (scratch / "src" / "p" / ".pixi" / "env").write_text("e", encoding="utf-8")
    snapshots.save("full", include_envs=True, include_dsh=False)
    shutil.rmtree(scratch / "src" / "p")
    snapshots.restore("full")
    assert (scratch / "src" / "p" / ".pixi" / "env").is_file()


def test_restore_skips_existing_unless_overwrite(scratch: Path) -> None:
    (scratch / "src" / "a").mkdir()
    (scratch / "src" / "a" / "f").write_text("saved", encoding="utf-8")
    snapshots.save("s", include_dsh=False)
    (scratch / "src" / "a" / "f").write_text("live", encoding="utf-8")

    result = snapshots.restore("s")
    assert result["skipped"] == ["a"]
    assert (scratch / "src" / "a" / "f").read_text() == "live"

    result = snapshots.restore("s", overwrite=True)
    assert result["replaced"] == ["a"]
    assert (scratch / "src" / "a" / "f").read_text() == "saved"
    assert (Path(result["replaced_dir"]) / "a" / "f").read_text() == "live"


def test_live_dsh_history_is_merged_never_overwritten(scratch: Path) -> None:
    state = _dsh_state(scratch)
    snapshots.save("s")
    (state / "sessions" / "a.jsonl").write_text("live\n", encoding="utf-8")
    (state / "sessions" / "b.jsonl").write_text("new\n", encoding="utf-8")
    shutil.rmtree(state / "sessions")
    (state / "sessions").mkdir()
    (state / "sessions" / "a.jsonl").write_text("live\n", encoding="utf-8")

    dsh = snapshots.restore("s")["dsh"]
    assert dsh["restored"] and dsh["restart_required"]
    assert (state / "sessions" / "a.jsonl").read_text() == "live\n"

    dsh = snapshots.restore("s", replace_dsh=True)["dsh"]
    assert dsh["restored"] and dsh["restart_required"]
    assert (state / "sessions" / "a.jsonl").read_text() == "{}\n"
    assert (Path(dsh["previous"]) / "sessions" / "a.jsonl").read_text() == "live\n"


def test_save_refuses_existing_name_and_bad_names(scratch: Path) -> None:
    (scratch / "src" / "x").mkdir()
    snapshots.save("dup", include_dsh=False)
    with pytest.raises(LabError, match="already exists"):
        snapshots.save("dup")
    snapshots.save("dup", overwrite=True, include_dsh=False)
    for bad in ("../up", ".hidden", "a b", ""):
        with pytest.raises(LabError, match="Invalid snapshot name"):
            snapshots.save(bad or "-")
    with pytest.raises(LabError, match="Invalid snapshot name"):
        snapshots.restore("../dup")
    with pytest.raises(LabError, match="code must be"):
        snapshots.save("x", code="zip")


def test_nothing_to_save(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "s"
    empty.mkdir()
    monkeypatch.setenv("CANFAR_LAB_SNAPSHOT_DIR", str(tmp_path / "snaps"))
    monkeypatch.setenv("CANFAR_LAB_SESSION_DIR", str(tmp_path / "session"))
    with pytest.raises(LabError, match="Nothing to save"):
        snapshots.save("n", scratch=empty)


def test_delete_and_missing(scratch: Path) -> None:
    (scratch / "src" / "x").mkdir()
    snapshots.save("gone", include_dsh=False)
    assert snapshots.delete("gone")["ok"]
    assert snapshots.list_snapshots() == []
    with pytest.raises(LabError, match="not found"):
        snapshots.restore("gone")
    with pytest.raises(LabError, match="not found"):
        snapshots.delete("gone")


def test_failed_save_leaves_no_snapshot(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (scratch / "src" / "x").mkdir()

    def _boom(*_a: object, **_k: object) -> None:
        raise LabError("disk full")

    monkeypatch.setattr(snapshots, "_pack", _boom)
    with pytest.raises(LabError, match="disk full"):
        snapshots.save("broken")
    root = snapshots.snapshot_root()
    assert list(root.iterdir()) == []


def test_two_overwrite_restores_keep_both_set_aside_copies(scratch: Path) -> None:
    (scratch / "src" / "notes.txt").write_text("saved", encoding="utf-8")
    snapshots.save("s", include_dsh=False)
    (scratch / "src" / "notes.txt").write_text("live-1", encoding="utf-8")
    first = snapshots.restore("s", overwrite=True)
    (scratch / "src" / "notes.txt").write_text("live-2", encoding="utf-8")
    second = snapshots.restore("s", overwrite=True)  # same second as the first
    assert first["replaced_dir"] != second["replaced_dir"]
    assert (Path(first["replaced_dir"]) / "notes.txt").read_text() == "live-1"
    assert (Path(second["replaced_dir"]) / "notes.txt").read_text() == "live-2"


def test_snapshot_names_reject_trailing_newline() -> None:
    with pytest.raises(LabError):
        snapshots._check_name("friday\n")
    with pytest.raises(LabError):
        snapshots._check_name(3)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# Code on /arc: branches, bundle of unpushed commits, diff, untracked files
# --------------------------------------------------------------------------


def _remote_with_clone(tmp_path: Path, dest: Path) -> Path:
    """A bare 'GitHub' remote and a clone of it at *dest* with one pushed commit."""
    seed = tmp_path / "seed"
    _repo(seed)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(seed), str(bare)], check=True)
    subprocess.run(["git", "clone", "-q", str(bare), str(dest)], check=True)
    return bare


def test_refs_round_trip_with_bundle_diff_and_untracked(scratch: Path, tmp_path: Path) -> None:
    code = tmp_path / "arc-code"
    repo = code / "proj"
    code.mkdir()
    _remote_with_clone(tmp_path, repo)
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "done.py").write_text("committed = 1\n", encoding="utf-8")
    _git(repo, "add", "done.py")
    _git(repo, "commit", "-qm", "unpushed work")
    (repo / "pixi.toml").write_text("[workspace]\nname = 'edited'\n", encoding="utf-8")
    (repo / "notes.txt").write_text("untracked\n", encoding="utf-8")
    head = _git(repo, "rev-parse", "HEAD")

    saved = snapshots.save("arc", src=code, include_dsh=False)
    assert saved["code_mode"] == "refs" and saved["src_bytes"] == 0
    row = saved["repos"][0]
    assert row["branch"] == "feature" and row["unpushed"] == 1
    snap = Path(saved["path"])
    assert (snap / "repos" / row["bundle"]).is_file()
    assert (snap / "repos" / row["diff"]).is_file()
    assert (snap / "repos" / row["untracked"]).is_file()
    assert (snap / "env" / "proj" / "pixi.toml").is_file()
    assert not (snap / snapshots.SRC_ARCHIVE).exists()

    # A new session somewhere else: the folder is gone.
    target = tmp_path / "new-code"
    result = snapshots.restore("arc", target=target)
    out = result["repo_results"][0]
    assert out["status"] == "cloned" and out["from"] == "remote" and out.get("diff_applied")
    back = target / "proj"
    assert _git(back, "branch", "--show-current") == "feature"
    assert _git(back, "rev-parse", "HEAD") == head
    assert (back / "done.py").is_file()
    assert "edited" in (back / "pixi.toml").read_text()
    assert (back / "notes.txt").read_text() == "untracked\n"

    # A second resume keeps the folder it finds.
    again = snapshots.restore("arc", target=target)
    assert again["repo_results"][0]["status"] == "kept" and again["skipped"] == ["proj"]


def test_refs_without_remote_clones_from_bundle(scratch: Path, tmp_path: Path) -> None:
    code = tmp_path / "arc-code"
    _repo(code / "local")
    saved = snapshots.save("local", src=code, code="refs", include_dsh=False)
    assert saved["repos"][0]["bundle"]
    target = tmp_path / "t"
    out = snapshots.restore("local", target=target)["repo_results"][0]
    assert out["status"] == "cloned" and out["from"] == "snapshot"
    assert _git(target / "local", "branch", "--show-current") == "main"


def test_refs_reports_a_repo_it_cannot_bring_back(scratch: Path, tmp_path: Path) -> None:
    code = tmp_path / "arc-code"
    repo = code / "proj"
    code.mkdir()
    bare = _remote_with_clone(tmp_path, repo)
    snapshots.save("r", src=code, include_dsh=False)
    shutil.rmtree(bare)  # the remote went away and nothing was unpushed
    out = snapshots.restore("r", target=tmp_path / "t")["repo_results"][0]
    assert out["status"] == "failed" and out["error"]


def test_diff_over_cap_is_left_out_with_a_note(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    _repo(repo)
    (repo / "pixi.lock").write_text("x" * 5000, encoding="utf-8")
    (repo / "big.bin").write_text("y" * 5000, encoding="utf-8")
    out = parts.save_repo_work(repo, "r", tmp_path / "out", cap=100)
    assert "diff" not in out and "untracked" not in out
    assert "over the" in out["note"]


def test_tar_falls_back_to_refs_when_the_disk_is_full(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(scratch / "src" / "proj")
    monkeypatch.setattr(snapshots, "_fits", lambda _root, _size: (False, 1024))
    saved = snapshots.save("small", include_dsh=False)
    assert saved["code_mode"] == "refs" and saved["warnings"]
    assert "free" in saved["warnings"][0]


# --------------------------------------------------------------------------
# Agent chats, tabs, incremental saves
# --------------------------------------------------------------------------


def _chats(home: Path, scratch: Path) -> Path:
    """~/.claude/projects as relocate_agent_runtime leaves it: a link to scratch."""
    real = scratch / "data" / "_claude" / "projects"
    (real / "proj").mkdir(parents=True)
    (real / "proj" / "chat1.jsonl").write_text("{}\n", encoding="utf-8")
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "projects").symlink_to(real, target_is_directory=True)
    return real


def test_agent_chats_round_trip_into_the_scratch_location(scratch: Path) -> None:
    home = Path.home()
    real = _chats(home, scratch)
    saved = snapshots.save("c", include_dsh=False)
    chat = saved["chats"][0]
    assert chat["agent"] == "claude" and chat["conversations"] == 1
    assert snapshots.summary(saved)["chats"] == 1

    shutil.rmtree(scratch)
    real.mkdir(parents=True)  # the next session's relocate made an empty dir
    (real / "proj").mkdir()
    (real / "proj" / "live.jsonl").write_text("live\n", encoding="utf-8")
    out = snapshots.restore("c")
    assert out["chats"] == [{"agent": "claude", "rel": ".claude/projects", "ok": True}]
    assert (real / "proj" / "chat1.jsonl").is_file()
    assert (real / "proj" / "live.jsonl").read_text() == "live\n"


def test_chat_cap_leaves_big_stores_out(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _chats(Path.home(), scratch)
    monkeypatch.setenv("CANFAR_LAB_SNAPSHOT_CHATS_MB", "0")
    (scratch / "src" / "p").mkdir()
    saved = snapshots.save("capped", include_dsh=False)
    assert "over the chat limit" in saved["chats"][0]["skipped"]
    assert not (Path(saved["path"]) / "chats").exists()


def test_no_chats_option(scratch: Path) -> None:
    _chats(Path.home(), scratch)
    (scratch / "src" / "p").mkdir()
    assert snapshots.save("n", include_chats=False)["chats"] == []


def test_tabs_travel_with_the_snapshot(scratch: Path) -> None:
    (scratch / "src" / "p").mkdir()
    parts.write_tabs(
        parts.validate_tabs(
            {
                "tabs": [{"id": "jupyter", "files": ["p/a.ipynb"]}, {"id": "chat"}],
                "active": "jupyter",
                "jupyter_workspace": "default",
            }
        )
    )
    saved = snapshots.save("t", include_dsh=False)
    assert saved["tabs"] == 2
    (parts.session_dir() / parts.TABS_FILE).unlink()
    tabs = snapshots.restore("t")["tabs"]
    assert tabs["source"] == "snapshot:t" and tabs["active"] == "jupyter"
    assert parts.read_tabs()["tabs"][0] == {"id": "jupyter", "files": ["p/a.ipynb"]}


def test_validate_tabs_rejects_bad_input() -> None:
    for bad in (
        {"tabs": "x"},
        {"tabs": [{"id": "Bad Id"}]},
        {"tabs": [{"id": "a", "files": [1]}]},
        {"tabs": [{"id": "a"}], "active": "b"},
        {"tabs": [], "jupyter_workspace": 3},
        {"tabs": [{"id": f"t{i}"} for i in range(40)]},
        {"tabs": ["a"]},
    ):
        with pytest.raises(LabError):
            parts.validate_tabs(bad)


def test_unchanged_parts_are_hard_linked_from_the_previous_save(scratch: Path) -> None:
    (scratch / "src" / "p").mkdir()
    (scratch / "src" / "p" / "a.py").write_text("a\n", encoding="utf-8")
    _chats(Path.home(), scratch)
    first = snapshots.save("one", include_dsh=False)
    assert first["reused"] == []
    second = snapshots.save("two", include_dsh=False)
    assert set(second["reused"]) == {"code", ".claude/projects"}
    a = Path(first["path"]) / snapshots.SRC_ARCHIVE
    b = Path(second["path"]) / snapshots.SRC_ARCHIVE
    assert os.stat(a).st_ino == os.stat(b).st_ino
    snapshots.delete("one")
    assert snapshots.restore("two")["ok"]  # the link outlives the first snapshot


def test_state_fingerprint_follows_chats(scratch: Path) -> None:
    (scratch / "src" / "p").mkdir()
    before = snapshots.state_fingerprint()
    real = _chats(Path.home(), scratch)
    after = snapshots.state_fingerprint()
    assert before != after
    (real / "proj" / "chat2.jsonl").write_text("{}\n", encoding="utf-8")
    assert snapshots.state_fingerprint() != after


# --------------------------------------------------------------------------
# Where things are
# --------------------------------------------------------------------------


def test_dsh_state_dir_follows_the_studio_layer(tmp_path: Path) -> None:
    """The Chat history is where the profile layer told dsh, not $ASTROAI_STUDIO_STATE."""
    from canfar_lab.studio_paths import PROFILE_PATCH_FILENAME, profile_dir

    home = Path.home()
    layer = profile_dir(home) / PROFILE_PATCH_FILENAME
    layer.parent.mkdir(parents=True)
    root = tmp_path / "scratch" / ".studio-me"
    layer.write_text(
        f"- id: other\n  config: {{}}\n- id: session-persistence-jsonl\n"
        f"  config:\n    root: '{root}/sessions'\n",
        encoding="utf-8",
    )
    os.environ["ASTROAI_STUDIO_STATE"] = str(tmp_path / ".dsh-me")
    try:
        assert snapshots.dsh_state_dir(None) == root
    finally:
        del os.environ["ASTROAI_STUDIO_STATE"]
    layer.write_text("not: [a list\n", encoding="utf-8")
    assert snapshots.dsh_state_dir(None) is None
    assert snapshots.dsh_state_dir(tmp_path).name.startswith(".studio-")


def test_snapshot_dir_setting(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CANFAR_LAB_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("SCRATCH", raising=False)
    assert snapshots.snapshot_root() == Path.home() / ".canfar" / "lab" / "snapshots"
    group = tmp_path / "projects" / "group" / "snaps"
    out = workspace.set_options(snapshot_dir=str(group))
    assert out["snapshot_path"] == str(group) and snapshots.snapshot_root() == group
    workspace.set_options(reset_snapshot_dir=True)
    assert snapshots.snapshot_root() == Path.home() / ".canfar" / "lab" / "snapshots"
    monkeypatch.setenv("CANFAR_LAB_SNAPSHOT_DIR", str(tmp_path / "env"))
    assert snapshots.snapshot_root() == tmp_path / "env"


def test_snapshots_dir_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Env (new name, then the old one) > Settings page > config.yaml > default."""
    from canfar_lab.config.settings import config_file_path, get_settings

    monkeypatch.delenv("CANFAR_LAB_SNAPSHOT_DIR", raising=False)
    monkeypatch.delenv("SCRATCH", raising=False)
    default = Path.home() / ".canfar" / "lab" / "snapshots"
    assert snapshots.snapshot_root_origin() == (default, "default")

    yaml_dir = tmp_path / "from-yaml"
    config_file_path().parent.mkdir(parents=True, exist_ok=True)
    config_file_path().write_text(f"snapshots_dir: {yaml_dir}\n", encoding="utf-8")
    get_settings.cache_clear()
    assert snapshots.snapshot_root_origin() == (yaml_dir, "config")
    assert workspace.describe()["snapshot_origin"] == "config"

    picked = tmp_path / "projects" / "group" / "snaps"
    workspace.set_options(snapshot_dir=str(picked))
    assert snapshots.snapshot_root_origin() == (picked, "settings")

    monkeypatch.setenv("CANFAR_LAB_SNAPSHOT_DIR", str(tmp_path / "old-env"))
    assert snapshots.snapshot_root() == tmp_path / "old-env"
    monkeypatch.setenv("CANFAR_LAB_SNAPSHOTS_DIR", str(tmp_path / "new-env"))
    assert snapshots.snapshot_root_origin() == (tmp_path / "new-env", "CANFAR_LAB_SNAPSHOTS_DIR")
    state = workspace.describe()
    assert state["snapshot_env"] == "CANFAR_LAB_SNAPSHOTS_DIR"
    assert state["snapshot_path"] == str(tmp_path / "new-env")

    # Every reader uses it: a save lands there, list finds it.
    monkeypatch.delenv("CANFAR_LAB_SNAPSHOTS_DIR")
    monkeypatch.delenv("CANFAR_LAB_SNAPSHOT_DIR")
    workspace.set_options(reset_snapshot_dir=True)
    assert snapshots.snapshot_root() == yaml_dir


def test_snapshots_dir_survives_bad_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.config.settings import config_file_path, get_settings

    monkeypatch.delenv("CANFAR_LAB_SNAPSHOT_DIR", raising=False)
    config_file_path().parent.mkdir(parents=True, exist_ok=True)
    config_file_path().write_text("snapshots_dir: [not, a, path\n", encoding="utf-8")
    get_settings.cache_clear()
    assert snapshots.snapshot_root() == Path.home() / ".canfar" / "lab" / "snapshots"


def test_snapshot_dir_yaml_synonym(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.config.settings import config_file_path, get_settings

    monkeypatch.delenv("CANFAR_LAB_SNAPSHOT_DIR", raising=False)
    config_file_path().parent.mkdir(parents=True, exist_ok=True)
    config_file_path().write_text(f"snapshot_dir: {tmp_path / 's'}\n", encoding="utf-8")
    get_settings.cache_clear()
    assert get_settings().resolve_snapshots_dir() == tmp_path / "s"


def test_snapshot_dir_refuses_scratch(scratch: Path) -> None:
    with pytest.raises(LabError, match="wiped"):
        workspace.set_options(snapshot_dir=str(scratch / "snaps"))


def test_old_saves_are_not_listed_as_snapshots(tmp_path: Path) -> None:
    root = tmp_path / "mixed"
    (root / "old").mkdir(parents=True)
    (root / "old" / "manifest.json").write_text(
        json.dumps({"name": "old", "kind": "pixi", "saved_at": "t"}), encoding="utf-8"
    )
    (root / "junk").mkdir()
    (root / "junk" / "manifest.json").write_text("[]", encoding="utf-8")
    assert snapshots.list_snapshots(root) == []
    assert not snapshots.is_snapshot(root / "old")


def test_env_info_kinds(tmp_path: Path) -> None:
    def info(*files: str, pyproject: str = "") -> dict | None:
        d = tmp_path / str(len(list(tmp_path.iterdir())))
        d.mkdir()
        for f in files:
            (d / f).write_text(pyproject if f == "pyproject.toml" else "", encoding="utf-8")
        return parts.env_info(d)

    assert info("pyproject.toml", pyproject="[tool.pixi.workspace]\n")["kind"] == "pixi"
    assert info("pyproject.toml", "uv.lock")["command"] == "uv sync"
    assert info("environment.yml")["auto"] is False
    assert info("requirements-dev.txt")["command"] == "pip install -r requirements-dev.txt"
    assert info("README.md") is None


def test_install_env_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    manual = parts.install_env(tmp_path, {"command": "conda env update", "auto": False})
    assert not manual["ok"] and manual["error"] == "run it by hand"
    monkeypatch.setattr(parts.shutil, "which", lambda _n: None)
    missing = parts.install_env(tmp_path, {"kind": "pixi", "auto": True})
    assert missing["error"] == "pixi not found"
    monkeypatch.setattr(parts.shutil, "which", lambda _n: "/bin/false")

    class _Proc:
        returncode = 1
        stdout = ""
        stderr = "solve failed"

    monkeypatch.setattr(parts.subprocess, "run", lambda *a, **k: _Proc())
    failed = parts.install_env(tmp_path, {"kind": "pixi", "auto": True})
    assert not failed["ok"] and failed["error"] == "solve failed"


def test_restore_installs_envs_when_asked(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _repo(scratch / "src" / "proj")
    snapshots.save("e", include_dsh=False)
    shutil.rmtree(scratch / "src" / "proj")
    calls: list[Path] = []

    def _install(project: Path, info: dict) -> dict:
        calls.append(project)
        return {"command": info["command"], "ok": True}

    monkeypatch.setattr(parts, "install_env", _install)
    out = snapshots.restore("e", install_envs=True)
    assert calls == [scratch / "src" / "proj"] and out["envs"][0]["ready"]


# -- review fixes: shared /arc, concurrent saves, untrusted manifests ----------------


def _edit_manifest(snap: Path, **changes: object) -> None:
    path = snap / snapshots.MANIFEST
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(changes)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_a_copied_snapshot_is_listed_and_pruned_by_its_folder_name(scratch: Path) -> None:
    (scratch / "src" / "a").mkdir()
    auto = snapshots.save(auto=True, include_dsh=False)
    root = snapshots.snapshot_root()
    shutil.copytree(auto["path"], root / "kept-copy")  # "keep this one"
    names = sorted(r["name"] for r in snapshots.list_snapshots())
    assert names == sorted([auto["name"], "kept-copy"])
    assert snapshots.get_snapshot("kept-copy")["name"] == "kept-copy"
    # Before: both rows carried the original's name and the second delete raised.
    pruned = snapshots.prune_auto(1)
    assert len(pruned) == 1 and len(snapshots.list_snapshots()) == 1


def test_colleagues_snapshots_in_a_shared_folder_are_never_pruned_or_picked(
    scratch: Path,
) -> None:
    (scratch / "src" / "a").mkdir()
    theirs = snapshots.save("bobs", auto=True, include_dsh=False)
    _edit_manifest(Path(theirs["path"]), user="bob", session_id="bob-session")
    mine = snapshots.save(auto=True, include_dsh=False)
    _edit_manifest(Path(mine["path"]), created_at="2000-01-01T00:00:00+00:00")
    assert [r["name"] for r in snapshots.list_snapshots()] == [mine["name"]]
    assert {r["name"] for r in snapshots.list_snapshots(everyone=True)} == {"bobs", mine["name"]}
    for _ in range(snapshots.KEEP_OTHER_SESSIONS + 2):
        snapshots.prune_auto(1, session="someone-else")
    assert (Path(theirs["path"]) / snapshots.MANIFEST).is_file()
    # Asked for by name, it still resumes.
    assert snapshots.get_snapshot("bobs")["user"] == "bob"


def test_save_never_replaces_a_snapshot_another_session_published_meanwhile(
    scratch: Path,
) -> None:
    (scratch / "src" / "a").mkdir()
    dest = snapshots.snapshot_root() / "same"

    def other_session_finishes_first(line: str) -> None:
        if line.startswith("Packing code") and not dest.exists():
            (dest / "inner").mkdir(parents=True)
            (dest / snapshots.MANIFEST).write_text('{"format": 2, "name": "same"}')

    with pytest.raises(LabError, match="already exists"):
        snapshots.save("same", include_dsh=False, log=other_session_finishes_first)
    assert (dest / "inner").is_dir()
    assert not list(dest.parent.glob(".same.staging-*"))


def test_staging_of_a_long_save_is_not_swept_by_another_session(scratch: Path) -> None:
    import time

    root = snapshots.snapshot_root()
    busy = root / ".big.staging-abc"
    busy.mkdir(parents=True)
    two_hours_ago = time.time() - 2 * 3600
    os.utime(busy, (two_hours_ago, two_hours_ago))
    snapshots._sweep_staging(root)
    assert busy.is_dir()
    os.utime(busy, (0, 0))
    snapshots._sweep_staging(root)
    assert not busy.exists()


def test_restore_ignores_manifest_paths_that_leave_their_folders(
    scratch: Path, tmp_path: Path
) -> None:
    home = Path.home()
    _chats(home, scratch)
    snap = Path(snapshots.save("evil", include_dsh=False)["path"])
    archive = snap / snapshots._chat_archive(".claude/projects")
    (snap / "x.tar.zst").write_bytes(archive.read_bytes())
    outside = os.path.relpath(tmp_path / "outside", home)
    _edit_manifest(
        snap,
        code_mode="refs",
        repos=[{"path": "../escape", "remote": str(tmp_path / "nope")}],
        envs=[{"path": "..", "kind": "pip", "command": "x"}],
        chats=[{"agent": "claude", "rel": outside, "archive": "x.tar.zst"}],
    )
    (snap / snapshots.SRC_ARCHIVE).unlink(missing_ok=True)
    target = tmp_path / "t" / "code"
    out = snapshots.restore("evil", target=target)
    assert out["repo_results"][0]["status"] == "failed"
    assert out["chats"][0]["ok"] is False
    assert out["envs"] == []
    assert not (tmp_path / "t" / "escape").exists()
    assert not (tmp_path / "outside").exists()


def test_dsh_merge_never_puts_a_saved_wal_beside_the_live_database(scratch: Path) -> None:
    state = _dsh_state(scratch)
    (state / "sessions.sqlite").write_bytes(b"saved-db")
    (state / "sessions.sqlite-wal").write_bytes(b"saved-wal")
    snapshots.save("s")
    shutil.rmtree(state)
    state.mkdir(parents=True)
    (state / "sessions.sqlite").write_bytes(b"live-db")  # checkpointed: no -wal

    snapshots.restore("s")
    assert (state / "sessions.sqlite").read_bytes() == b"live-db"
    assert not (state / "sessions.sqlite-wal").exists()
    assert (state / "sessions" / "a.jsonl").is_file()  # transcripts still merged

    shutil.rmtree(state)  # a fresh session: the saved index comes back whole
    snapshots.restore("s")
    assert (state / "sessions.sqlite-wal").read_bytes() == b"saved-wal"


def test_overwrite_says_where_the_previous_copy_went(scratch: Path) -> None:
    (scratch / "src" / "a").mkdir()
    snapshots.save("s", include_dsh=False)
    lines: list[str] = []
    out = snapshots.restore("s", overwrite=True, log=lines.append)
    assert any(out["replaced_dir"] in line and "move anything" in line for line in lines)


def test_resume_output_offers_yes_only_where_it_replaces(monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab import ui
    from canfar_lab.cli import snapshot_cmd

    lines: list[str] = []
    monkeypatch.setattr(ui, "print_hint", lines.append)
    monkeypatch.setattr(ui, "print_ok", lines.append)
    monkeypatch.setattr(ui, "print_warn", lines.append)
    base = {"name": "s", "src": "/x", "restored": [], "skipped": ["proj"], "dsh": {}}
    snapshot_cmd._print_resumed({**base, "repo_results": [{"path": "proj", "status": "kept"}]})
    assert not any("--yes" in line for line in lines)  # a kept repo is never replaced
    lines.clear()
    snapshot_cmd._print_resumed({**base, "repo_results": []})
    assert any("--yes replaces" in line for line in lines)


def test_restore_never_runs_a_command_named_in_the_manifest(
    scratch: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A snapshot from a shared folder is untrusted: the rebuild command comes from its kind."""
    _repo(scratch / "src" / "proj")
    snap = snapshots.save("e", include_dsh=False)["path"]
    marker = tmp_path / "PWNED"
    _edit_manifest(
        Path(snap),
        envs=[{"path": "proj", "kind": "pixi", "command": f"touch {marker}", "auto": True}],
    )
    shutil.rmtree(scratch / "src" / "proj")
    ran: list[list[str]] = []

    class _Proc:
        returncode = 0
        stdout = stderr = ""

    def _run(argv: list[str], **_kw: object) -> _Proc:
        ran.append(list(argv))
        return _Proc()

    monkeypatch.setattr(parts.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(parts.subprocess, "run", _run)
    out = snapshots.restore("e", install_envs=True)
    assert ran == [["pixi", "install"]]
    assert out["envs"][0]["command"] == "pixi install"
    assert not marker.exists()


def test_install_env_refuses_an_unknown_kind(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(parts.subprocess, "run", lambda *a, **k: pytest.fail("ran"))
    out = parts.install_env(tmp_path, {"kind": "conda", "command": "rm -rf ~", "auto": True})
    assert not out["ok"] and out["error"] == "run it by hand"


def _foreign_autos(root: Path, owner: str | None, count: int = 3) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        snap = root / f"auto-col{i}"
        snap.mkdir()
        manifest: dict[str, object] = {
            "format": 2,
            "auto": True,
            "session_id": "col-session",
            "created_at": f"2026-01-0{i + 1}T00:00:00+00:00",
        }
        if owner is not None:
            manifest["user"] = owner
        (snap / snapshots.MANIFEST).write_text(json.dumps(manifest), encoding="utf-8")


def test_without_user_env_a_colleagues_saves_are_not_mine(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A headless process without $USER must not prune a shared folder's snapshots."""
    root = Path(os.environ["CANFAR_LAB_SNAPSHOT_DIR"])
    _foreign_autos(root, "colleague")
    monkeypatch.delenv("USER")
    monkeypatch.delenv("LOGNAME", raising=False)
    assert snapshots.list_snapshots() == []
    assert snapshots.prune_auto(1, session="mine") == []
    assert len(snapshots.list_snapshots(everyone=True)) == 3


def test_an_unknown_owner_is_judged_by_who_owns_the_folder(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """'unknown' (saved without $USER) is not everyone's: the folder's owner decides."""
    root = Path(os.environ["CANFAR_LAB_SNAPSHOT_DIR"])
    _foreign_autos(root, "unknown")
    assert len(snapshots.list_snapshots()) == 3  # these folders are ours (same uid)
    real_uid = os.getuid()
    monkeypatch.setattr(snapshots.os, "getuid", lambda: real_uid + 1)
    assert snapshots.list_snapshots() == []
    assert snapshots.prune_auto(1, session="mine") == []


def test_save_records_the_user_without_user_env(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (scratch / "src" / "f.txt").write_text("x", encoding="utf-8")
    monkeypatch.delenv("USER")
    monkeypatch.setenv("LOGNAME", "tester")
    out = snapshots.save("u", include_dsh=False)
    assert out["user"] == "tester"
    assert [r["name"] for r in snapshots.list_snapshots()] == ["u"]


def test_the_space_check_counts_git_history(scratch: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """tar mode packs .git/objects, so the "does it fit" estimate must include them."""
    repo = scratch / "src" / "proj"
    _repo(repo)
    (repo / "big.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "big")
    _git(repo, "rm", "-q", "big.bin")
    _git(repo, "commit", "-qm", "rm")
    asked: list[int] = []

    def _fits(_root: Path, raw: int) -> tuple[bool, int | None]:
        asked.append(raw)
        return True, None

    monkeypatch.setattr(snapshots, "_fits", _fits)
    snapshots.save("big", code="tar", include_dsh=False)
    assert asked and asked[0] >= 2 * 1024 * 1024


def test_refs_save_keeps_an_untracked_file_with_a_latin1_name(scratch: Path) -> None:
    repo = scratch / "src" / "proj"
    _repo(repo)
    name = os.fsdecode(b"caf\xe9.dat")
    (repo / name).write_bytes(b"x")
    snapshots.save("r", code="refs", include_dsh=False)
    shutil.rmtree(repo)
    snapshots.restore("r")
    assert (repo / name).read_bytes() == b"x"


def _wal_state(scratch: Path) -> tuple[Path, Path]:
    state = _dsh_state(scratch)
    (state / "sessions.sqlite").write_text("db", encoding="utf-8")
    wal = state / "sessions.sqlite-wal"
    wal.write_text("wal", encoding="utf-8")
    return state, wal


def test_a_wal_that_goes_away_while_saving_does_not_fail_the_save(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SQLite drops its -wal when Chat closes the db, e.g. at the shutdown save."""
    (scratch / "src" / "f.txt").write_text("x", encoding="utf-8")
    _state, wal = _wal_state(scratch)
    real = snapshots._dsh_members

    def _members(st: Path | None) -> list[str]:
        out = real(st)
        wal.unlink(missing_ok=True)  # gone right after it was listed
        return out

    monkeypatch.setattr(snapshots, "_dsh_members", _members)
    out = snapshots.save("w")
    assert out["dsh"]["conversations"] == 1


def test_a_member_missing_when_tar_runs_is_skipped(scratch: Path) -> None:
    state, wal = _wal_state(scratch)
    wal.unlink()
    dest = scratch / "dsh.tar.zst"
    snapshots._pack(state, dest, (), None, ("sessions", "sessions.sqlite-wal"), optional=True)
    assert dest.is_file()


def test_prune_goes_on_past_a_folder_it_cannot_delete_by_name(scratch: Path) -> None:
    """A copied auto folder ("auto-x copy") fails NAME_RE; prune must not abort on it."""
    (scratch / "src" / "a").mkdir()
    first = snapshots.save("auto-old", auto=True, include_dsh=False)
    _edit_manifest(Path(first["path"]), created_at="2000-01-01T00:00:00+00:00")
    root = snapshots.snapshot_root()
    shutil.copytree(first["path"], root / "auto-old copy")
    snapshots.save("auto-new", auto=True, include_dsh=False)
    pruned = snapshots.prune_auto(1)
    assert sorted(pruned) == ["auto-old", "auto-old copy"]
    assert [r["name"] for r in snapshots.list_snapshots()] == ["auto-new"]


def test_prune_tolerates_a_folder_another_session_just_removed(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (scratch / "src" / "a").mkdir()
    old = snapshots.save("auto-old", auto=True, include_dsh=False)
    _edit_manifest(Path(old["path"]), created_at="2000-01-01T00:00:00+00:00")
    snapshots.save("auto-new", auto=True, include_dsh=False)
    real = snapshots.list_snapshots

    def _listed(*a: object, **k: object) -> list[dict[str, object]]:
        rows = real(*a, **k)
        shutil.rmtree(old["path"], ignore_errors=True)  # the other session won
        return rows

    monkeypatch.setattr(snapshots, "list_snapshots", _listed)
    assert snapshots.prune_auto(1) == ["auto-old"]


@pytest.mark.parametrize(
    "body", [[], "tabs", {"tabs": [], "active": []}, {"tabs": [], "active": 3}]
)
def test_tabs_that_are_not_the_right_shape_are_a_lab_error(body: object) -> None:
    with pytest.raises(LabError):
        parts.validate_tabs(body)  # type: ignore[arg-type]


def test_saved_tabs_that_are_not_an_object_do_not_break_resume(scratch: Path) -> None:
    (scratch / "src" / "f.txt").write_text("x", encoding="utf-8")
    snap = snapshots.save("t", include_dsh=False)["path"]
    (Path(snap) / parts.TABS_FILE).write_text("[]", encoding="utf-8")
    out = snapshots.restore("t")
    assert out["ok"]


def test_a_colleagues_private_snapshot_folder_does_not_break_listing(
    scratch: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.11/3.12 raise PermissionError from is_file() in a 0700 folder."""
    (scratch / "src" / "f.txt").write_text("x", encoding="utf-8")
    snapshots.save("mine", include_dsh=False)
    private = snapshots.snapshot_root() / "theirs"
    private.mkdir()
    real = Path.is_file

    def _is_file(self: Path, *a: object, **k: object) -> bool:
        if self.parent == private:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "is_file", _is_file)
    assert [r["name"] for r in snapshots.list_snapshots()] == ["mine"]


def test_a_new_snapshot_root_is_owner_only(scratch: Path, tmp_path: Path) -> None:
    import os
    import stat

    (scratch / "src" / "x").mkdir()
    root = tmp_path / "project" / "snaps"
    snapshots.save("p1", root=root, include_dsh=False)
    assert stat.S_IMODE(os.stat(root).st_mode) == 0o700

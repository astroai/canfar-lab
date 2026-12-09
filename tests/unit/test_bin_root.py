"""Install root: home vs scratch, upgrade drop links, settings payload."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from canfar_lab.agent.bin_root import (
    ROOT_HOME,
    ROOT_SCRATCH,
    align_home_bin_drops,
    layout_report,
    set_bin_root,
    settings_payload,
    sync_fast_io_env,
    write_bin_root,
)
from canfar_lab.core.paths import user_bin_dir
from canfar_lab.errors import LabError


def _session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, scratch: bool
) -> tuple[Path, Path | None]:
    home = tmp_path / "home"
    work = tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("WORK", str(work))
    monkeypatch.delenv("CANFAR_LAB_BIN_DIR", raising=False)
    monkeypatch.setenv("CANFAR_LAB_RUNTIME_ROOT", str(work / ".runtime-test"))
    for name in ("SKAHA_SESSIONID", "skaha_sessionid", "SKAHA_HOSTNAME", "skaha_hostname"):
        monkeypatch.delenv(name, raising=False)
    scratch_dir: Path | None = None
    if scratch:
        scratch_dir = tmp_path / "scratch"
        scratch_dir.mkdir()
        monkeypatch.setenv("SCRATCH", str(scratch_dir))
        monkeypatch.setenv("ASTROAI_SESSION_KIND", "studio")
    else:
        monkeypatch.delenv("SCRATCH", raising=False)
        monkeypatch.delenv("ASTROAI_SESSION_KIND", raising=False)
    return home, scratch_dir


def test_home_root_uses_home_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    write_bin_root(home, ROOT_HOME)
    assert user_bin_dir() == home / ".local" / "bin"


def test_bin_dir_override_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, _scratch = _session(tmp_path, monkeypatch, scratch=True)
    write_bin_root(home, ROOT_HOME)
    override = tmp_path / "override" / "bin"
    monkeypatch.setenv("CANFAR_LAB_BIN_DIR", str(override))
    assert user_bin_dir() == override


def test_laptop_path_unchanged_when_root_file_says_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _scratch = _session(tmp_path, monkeypatch, scratch=False)
    write_bin_root(home, ROOT_SCRATCH)
    bin_dir = user_bin_dir()
    assert bin_dir == tmp_path / "work" / ".runtime-test" / "bin"
    assert not str(bin_dir).startswith(str(home))


def test_scratch_directory_without_a_session_is_a_laptop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    monkeypatch.delenv("ASTROAI_SESSION_KIND", raising=False)
    assert user_bin_dir() == tmp_path / "work" / ".runtime-test" / "bin"
    payload = settings_payload(home)
    assert payload["choice"] is False
    with pytest.raises(LabError, match="CANFAR"):
        set_bin_root(home, ROOT_SCRATCH)


def test_set_bin_root_refuses_on_laptop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, _scratch = _session(tmp_path, monkeypatch, scratch=False)
    with pytest.raises(LabError, match="CANFAR"):
        set_bin_root(home, ROOT_SCRATCH)


def test_scratch_root_symlinks_drop_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    drop = home / ".opencode" / "bin"
    drop.mkdir(parents=True)
    (drop / "opencode").write_text("bin", encoding="utf-8")
    actions = align_home_bin_drops(home, scratch=scratch, root=ROOT_SCRATCH)
    assert any(item.endswith(".opencode/bin") for item in actions)
    assert drop.is_symlink()
    assert (scratch / ".local" / "bin" / "opencode").is_file()


def test_home_root_leaves_drop_dir_real(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    drop = home / ".opencode" / "bin"
    drop.mkdir(parents=True)
    (drop / "opencode").write_text("bin", encoding="utf-8")
    align_home_bin_drops(home, scratch=scratch, root=ROOT_HOME)
    assert drop.is_dir()
    assert not drop.is_symlink()
    assert (drop / "opencode").is_file()


def test_home_root_keeps_binaries_from_a_scratch_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    managed = scratch / ".local" / "bin"
    managed.mkdir(parents=True)
    (managed / "opencode").write_text("bin", encoding="utf-8")
    drop = home / ".local" / "bin"
    drop.parent.mkdir(parents=True)
    drop.symlink_to(managed, target_is_directory=True)
    align_home_bin_drops(home, scratch=scratch, root=ROOT_HOME)
    assert drop.is_dir() and not drop.is_symlink()
    assert (drop / "opencode").read_text(encoding="utf-8") == "bin"


def test_scratch_root_keeps_drop_dir_with_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    drop = home / ".kilo" / "bin"
    (drop / "extra").mkdir(parents=True)
    (drop / "kilo").write_text("bin", encoding="utf-8")
    actions = align_home_bin_drops(home, scratch=scratch, root=ROOT_SCRATCH)
    assert "kept:.kilo/bin" in actions
    assert not drop.is_symlink()


def test_second_home_binary_is_an_issue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    write_bin_root(home, ROOT_SCRATCH)
    drop = home / ".opencode" / "bin"
    drop.mkdir(parents=True)
    (drop / "opencode").write_text("home", encoding="utf-8")
    managed = scratch / ".local" / "bin"
    managed.mkdir(parents=True)
    (managed / "opencode").write_text("scratch", encoding="utf-8")
    (drop / "notes").mkdir()
    report = layout_report(home)
    assert any("second binary" in str(item) for item in report["issues"])


def test_fast_io_hook_prefixes_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    write_bin_root(home, ROOT_SCRATCH)
    assert sync_fast_io_env(home) == "updated"
    text = (home / ".canfar" / "lab" / "agent-env.sh").read_text(encoding="utf-8")
    assert "CANFAR_LAB_BIN_DIR" in text
    assert 'export PATH="${CANFAR_LAB_BIN_DIR}:${PATH}"' in text
    assert "XDG_CACHE_HOME" in text
    assert sync_fast_io_env(home) is None


def test_settings_payload_has_key_names_not_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, _scratch = _session(tmp_path, monkeypatch, scratch=True)
    secret = "supersecretvalue1"
    env = home / ".canfar" / "lab" / ".env"
    env.parent.mkdir(parents=True)
    env.write_text(f"OPENROUTER_API_KEY={secret}\n", encoding="utf-8")
    payload = settings_payload(home)
    blob = json.dumps(payload)
    assert secret not in blob
    assert "value" not in payload
    keys = payload["keys"]
    assert isinstance(keys, list)
    row = next(
        item for item in keys if isinstance(item, dict) and item["key"] == "OPENROUTER_API_KEY"
    )
    assert row["present"] is True
    assert row["label"] == "OpenRouter"
    assert row["signup_url"].startswith("https://")
    assert payload["root"] == ROOT_SCRATCH
    assert payload["choice"] is True
    assert payload["default_root"] == ROOT_SCRATCH


def test_exported_managed_bin_dir_does_not_pin_the_old_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The profile exports CANFAR_LAB_BIN_DIR=$SCRATCH/.local/bin; switching the
    root to home must still move the bin dir (and the agent-env.sh export)."""
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    monkeypatch.setenv("CANFAR_LAB_BIN_DIR", str(scratch / ".local" / "bin"))
    set_bin_root(home, ROOT_HOME)
    assert user_bin_dir() == home / ".local" / "bin"
    text = (home / ".canfar" / "lab" / "agent-env.sh").read_text(encoding="utf-8")
    assert f"export CANFAR_LAB_BIN_DIR={home / '.local' / 'bin'}" in text
    monkeypatch.setenv("CANFAR_LAB_BIN_DIR", str(home / ".local" / "bin"))
    set_bin_root(home, ROOT_SCRATCH)
    assert user_bin_dir() == scratch / ".local" / "bin"
    # A drop dir must point at the scratch bin, not at the stale home export.
    assert (home / ".kilo" / "bin").resolve() == (scratch / ".local" / "bin").resolve()


def test_fast_io_hook_creates_tmpdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A new session's $SCRATCH is empty: the persisted TMPDIR must be created."""
    import subprocess

    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    monkeypatch.delenv("TMPDIR", raising=False)
    write_bin_root(home, ROOT_SCRATCH)
    assert sync_fast_io_env(home) == "updated"
    hook = home / ".canfar" / "lab" / "agent-env.sh"
    out = subprocess.run(
        ["bash", "-c", f'source "{hook}"; printf %s "$TMPDIR"; test -d "$TMPDIR"'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.startswith(str(scratch))


def test_bin_dir_and_drop_links_share_one_root_choice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """session_bin_dir is the single selector: user_bin_dir and the drop
    symlinks must agree for every root (they used to be two copies)."""
    from canfar_lab.agent.bin_root import session_bin_dir

    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    for root in (ROOT_HOME, ROOT_SCRATCH):
        write_bin_root(home, root)
        assert user_bin_dir() == session_bin_dir(home, scratch)
    override = tmp_path / "mine"
    monkeypatch.setenv("CANFAR_LAB_BIN_DIR", str(override))
    assert session_bin_dir(home, scratch) == override == user_bin_dir()


def test_unwritable_scratch_bin_falls_back_off_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    (scratch / ".local").write_text("not a dir", encoding="utf-8")
    bin_dir = user_bin_dir()
    assert bin_dir == tmp_path / "work" / ".runtime-test" / "bin"
    assert not str(bin_dir).startswith(str(home))


def test_scratch_root_never_moves_the_users_own_local_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """~/.local/bin holds the user's own scripts: they must not move onto scratch,
    which is wiped when the session ends."""
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    drop = home / ".local" / "bin"
    drop.mkdir(parents=True)
    (drop / "reduce_night.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    managed = scratch / ".local" / "bin"
    managed.mkdir(parents=True)
    (managed / "notes").write_text("agent copy", encoding="utf-8")
    (drop / "notes").write_text("mine", encoding="utf-8")
    actions = align_home_bin_drops(home, scratch=scratch, root=ROOT_SCRATCH)
    assert "kept:.local/bin" in actions
    assert drop.is_dir() and not drop.is_symlink()
    assert (drop / "reduce_night.sh").is_file()
    assert (drop / "notes").read_text(encoding="utf-8") == "mine"


def test_scratch_root_moves_agent_binaries_out_of_local_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    drop = home / ".local" / "bin"
    drop.mkdir(parents=True)
    (drop / "claude").write_text("bin", encoding="utf-8")
    actions = align_home_bin_drops(home, scratch=scratch, root=ROOT_SCRATCH)
    assert "link:.local/bin" in actions
    assert drop.is_symlink()
    assert (scratch / ".local" / "bin" / "claude").is_file()


def test_program_dirs_live_on_scratch_and_self_updates_follow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent.bin_root import align_program_dirs

    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    # A Claude self-update left 200 MB of versions on the home disk.
    versions = home / ".local" / "share" / "claude" / "versions"
    versions.mkdir(parents=True)
    (versions / "2.1.0").write_bytes(b"x" * 10)
    (home / ".copilot").mkdir()  # Copilot used before: its pkg folder is linked too

    # Session boot does not delete (that waits for the full layout).
    assert "clear:.local/share/claude" not in align_program_dirs(
        home, scratch=scratch, root=ROOT_SCRATCH, light=True
    )
    assert versions.is_dir() and not (home / ".local" / "share" / "claude").is_symlink()

    actions = align_program_dirs(home, scratch=scratch, root=ROOT_SCRATCH)
    claude = home / ".local" / "share" / "claude"
    assert "link:.local/share/claude" in actions
    assert claude.is_symlink() and claude.resolve().is_relative_to(scratch.resolve())
    assert not (claude / "versions").exists()  # dropped, the Lab reinstalls
    assert (home / ".copilot" / "pkg").is_symlink()
    assert not (home / ".grok").exists()  # never used: nothing created
    assert align_program_dirs(home, scratch=scratch, root=ROOT_SCRATCH) == []  # idempotent

    # A new session: scratch is empty, the link dangles and is pointed again.
    store = claude.resolve()
    store.rmdir()
    assert "link:.local/share/claude" in align_program_dirs(
        home, scratch=scratch, root=ROOT_SCRATCH, light=True
    )
    assert claude.resolve().is_dir()

    # Back to the home root: plain folders again.
    align_program_dirs(home, scratch=scratch, root=ROOT_HOME)
    assert claude.is_dir() and not claude.is_symlink()


def test_program_dirs_untouched_on_a_laptop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent.bin_root import align_program_dirs

    home, _ = _session(tmp_path, monkeypatch, scratch=False)
    assert align_program_dirs(home, scratch=None, root=ROOT_SCRATCH) == []


def test_session_env_turns_off_agent_self_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_lab.agent.bin_root import AGENT_SESSION_ENV

    home, _ = _session(tmp_path, monkeypatch, scratch=True)
    sync_fast_io_env(home)
    text = next(p for p in home.rglob("*.sh") if "DISABLE_AUTOUPDATER" in p.read_text()).read_text()
    for name, value in AGENT_SESSION_ENV.items():
        assert f"{name}={value}" in text or f"{name}='{value}'" in text, name
    assert "AGY_CLI_DISABLE_AUTO_UPDATE" in text


def test_generated_opencode_dir_is_retired_and_never_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OpenCode fills any ~/.opencode with node_modules: the Lab makes none."""
    home, scratch = _session(tmp_path, monkeypatch, scratch=True)
    assert scratch is not None
    sbin = scratch / ".local" / "bin"
    base = home / ".opencode"
    (base / "node_modules" / "effect").mkdir(parents=True)
    (base / ".gitignore").write_text("node_modules\n")
    sbin.mkdir(parents=True)
    (base / "bin").symlink_to(sbin, target_is_directory=True)
    actions = align_home_bin_drops(home, scratch=scratch, root=ROOT_SCRATCH)
    assert "retire:.opencode" in actions and not base.exists()
    align_home_bin_drops(home, scratch=scratch, root=ROOT_SCRATCH)
    assert not base.exists()  # not created again for the drop link

    # The user's own OpenCode agents keep the folder (and its drop link).
    (base / "agent").mkdir(parents=True)
    (base / "agent" / "mine.md").write_text("x")
    align_home_bin_drops(home, scratch=scratch, root=ROOT_SCRATCH)
    assert (base / "agent" / "mine.md").is_file() and (base / "bin").is_symlink()

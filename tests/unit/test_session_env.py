from __future__ import annotations

import pwd
from pathlib import Path

import pytest

from canfar_lab.core.session_common import scratch_cache_root
from canfar_lab.shell.session_env import export_shell, resolve_session_env


def test_user_tag_numeric_uid_when_passwd_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    from canfar_lab.core import session_common

    monkeypatch.delenv("USER", raising=False)
    monkeypatch.delenv("LOGNAME", raising=False)

    def _missing(_uid: int) -> pwd.struct_passwd:
        raise KeyError(_uid)

    monkeypatch.setattr(session_common.pwd, "getpwuid", _missing)
    assert session_common.user_tag() == str(os.getuid())


def _scratch_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Point WORK/SCRATCH at tmp_path subdirs; return (work, scratch)."""
    home = tmp_path / "session_home"
    home.mkdir(exist_ok=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    work = tmp_path / "srcdir"
    work.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("WORK", str(work))
    monkeypatch.setenv("SCRATCH", str(scratch))
    monkeypatch.setenv("ASTROAI_SESSION_KIND", "studio")
    monkeypatch.delenv("CANFAR_LAB_BIN_DIR", raising=False)
    return work, scratch


def test_resolve_session_env_prefers_scratch_bin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work, scratch = _scratch_session(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "UV_CACHE_DIR",
        "PIP_CACHE_DIR",
        "NPM_CONFIG_CACHE",
        "PIXI_CACHE_DIR",
        "MAMBA_PKGS_DIRS",
        "PIXI_HOME",
        "UV_PYTHON_INSTALL_DIR",
    ):
        monkeypatch.delenv(var, raising=False)

    env = resolve_session_env(ensure=True)
    assert env.canfar_lab_bin_dir == scratch / ".local" / "bin"
    assert env.uv_cache_dir == scratch_cache_root(work, scratch) / "uv"


def test_scratch_overrides_image_build_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    work, scratch = _scratch_session(tmp_path, monkeypatch)
    monkeypatch.setenv("PIXI_CACHE_DIR", "/usr/local/share/pixi/cache")
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", "/usr/local/share/uv/python")
    monkeypatch.setenv("PIXI_HOME", "/usr/local/share/pixi")

    env = resolve_session_env(ensure=False)
    cache_root = scratch_cache_root(work, scratch)
    assert env.pixi_cache_dir == cache_root / "pixi"
    assert env.uv_python_install_dir == env.canfar_lab_runtime_root / "uv" / "python"
    assert env.pixi_home == env.canfar_lab_runtime_root / "pixi"


def test_package_caches_never_land_on_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """XDG/uv/pixi/rattler caches stay off $HOME even when the platform sets them there."""
    work, scratch = _scratch_session(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setenv("UV_CACHE_DIR", str(home / ".cache" / "uv"))
    monkeypatch.setenv("PIXI_CACHE_DIR", str(home / ".pixi" / "cache"))
    monkeypatch.setenv("RATTLER_CACHE_DIR", str(home / ".cache" / "rattler"))

    env = resolve_session_env(ensure=False)
    cache_root = scratch_cache_root(work, scratch)
    home_s = str(home)
    for path in (
        env.xdg_cache_home,
        env.uv_cache_dir,
        env.pixi_cache_dir,
        env.rattler_cache_dir,
    ):
        assert str(path) != home_s
        assert not str(path).startswith(home_s + "/")
    assert env.xdg_cache_home == cache_root
    assert env.uv_cache_dir == cache_root / "uv"
    assert env.pixi_cache_dir == cache_root / "pixi"
    assert env.rattler_cache_dir == cache_root / "rattler"


def test_package_caches_off_home_without_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("WORK", str(work))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    monkeypatch.setattr("canfar_lab.shell.session_env.resolve_scratch_dir", lambda: None)

    env = resolve_session_env(ensure=False)
    cache_root = scratch_cache_root(work, None)
    assert env.xdg_cache_home == cache_root
    assert env.uv_cache_dir == cache_root / "uv"
    assert env.rattler_cache_dir == cache_root / "rattler"
    assert not str(env.xdg_cache_home).startswith(str(home))


def test_empty_env_values_are_not_exported_as_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``TMPDIR=`` (set but empty) is "unset", not Path("") == "."."""
    work = tmp_path / "work"
    work.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("WORK", str(work))
    monkeypatch.setenv("HOME", str(home))
    for var in ("TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "HF_HOME", "PIXI_HOME"):
        monkeypatch.setenv(var, "")
    monkeypatch.setattr("canfar_lab.shell.session_env.resolve_scratch_dir", lambda: None)

    exported = resolve_session_env(ensure=False).exports()
    for var in ("TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "HF_HOME", "PIXI_HOME"):
        assert exported[var] not in ("", "."), var
        assert Path(exported[var]).is_absolute(), var


def test_cache_root_not_home_when_work_is_on_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    work = home / "work"
    work.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("WORK", str(work))
    monkeypatch.setattr("canfar_lab.shell.session_env.resolve_scratch_dir", lambda: None)

    env = resolve_session_env(ensure=False)
    home_s = str(home)
    for path in (env.xdg_cache_home, env.uv_cache_dir, env.pixi_cache_dir, env.rattler_cache_dir):
        assert str(path) != home_s
        assert not str(path).startswith(home_s + "/")
    assert str(env.xdg_cache_home).startswith("/tmp/")


def test_resolve_session_env_honors_scratch_backed_cache_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-existing cache vars pointing under scratch are kept, not redirected.

    Complement to test_scratch_overrides_image_build_env: a cache var that a
    user already set to a scratch-backed location must survive resolution,
    while a stray system-prefix value is still redirected to the session cache.
    """
    work, scratch = _scratch_session(tmp_path, monkeypatch)

    custom_uv = scratch / "custom-uv"
    custom_uv.mkdir()
    custom_pip = scratch / "custom-pip"
    custom_pip.mkdir()
    custom_xdg = scratch / "xdg-cache"
    custom_xdg.mkdir()
    monkeypatch.setenv("UV_CACHE_DIR", str(custom_uv))
    monkeypatch.setenv("PIP_CACHE_DIR", str(custom_pip))
    monkeypatch.setenv("XDG_CACHE_HOME", str(custom_xdg))
    # A stray system-prefix value (not under work or scratch) is redirected.
    monkeypatch.setenv("PIXI_CACHE_DIR", "/usr/local/share/pixi/cache")

    env = resolve_session_env(ensure=False)
    cache_root = scratch_cache_root(work, scratch)
    # Pre-existing scratch-backed locations are honored verbatim.
    assert env.uv_cache_dir == custom_uv
    assert env.pip_cache_dir == custom_pip
    assert env.xdg_cache_home == custom_xdg
    # The system-prefix value is redirected to the session cache default.
    assert env.pixi_cache_dir == cache_root / "pixi"


def test_export_shell_includes_canfar_lab_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("WORK", str(work))
    monkeypatch.delenv("SCRATCH", raising=False)

    out = export_shell(ensure=False)
    assert "export CANFAR_LAB_BIN_DIR=" in out
    assert "export CANFAR_LAB_RUNTIME_ROOT=" in out
    assert "export WORK=" in out
    assert "export SRCDIR=" in out
    # NOTE: no "SCRATCH absent" assertion — a writable /scratch on the host is
    # the canonical scratch default and is legitimately exported when unset.
    assert "ASTROAI_LAB_" not in out


def test_scratch_seeds_omp_xdg_and_puppeteer_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """omp only uses XDG when $XDG_*/omp exists; seed those + Puppeteer cache."""
    work, scratch = _scratch_session(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for var in (
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "PUPPETEER_CACHE_DIR",
        "CODEX_SQLITE_HOME",
        "HERMES_HOME",
    ):
        monkeypatch.delenv(var, raising=False)

    env = resolve_session_env(ensure=True)
    exports = env.exports()
    assert exports["XDG_STATE_HOME"] == str(env.xdg_state_home)
    assert exports["PUPPETEER_CACHE_DIR"] == str(env.xdg_cache_home / "puppeteer")
    assert exports["CODEX_SQLITE_HOME"] == str(env.xdg_data_home / "codex-sqlite")
    assert exports["HERMES_HOME"] == str(env.xdg_data_home / "hermes-home")
    assert not str(env.xdg_state_home).startswith(str(home))
    assert (env.xdg_cache_home / "omp").is_dir()
    assert (env.xdg_data_home / "omp").is_dir()
    assert (env.xdg_state_home / "omp").is_dir()
    assert (env.xdg_cache_home / "puppeteer").is_dir()
    assert (env.xdg_data_home / "codex-sqlite").is_dir()
    assert (env.xdg_data_home / "hermes-home").is_dir()


def test_hermes_config_seeded_from_arc_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HERMES_HOME on scratch adopts ~/.hermes/config.yaml once."""
    _scratch_session(tmp_path, monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    (home / ".hermes").mkdir()
    (home / ".hermes" / "config.yaml").write_text("provider: openai\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("HERMES_HOME", raising=False)

    env = resolve_session_env(ensure=True)
    cfg = env.xdg_data_home / "hermes-home" / "config.yaml"
    assert cfg.is_file()
    assert cfg.read_text(encoding="utf-8") == "provider: openai\n"
    assert env.exports()["HERMES_HOME"] == str(env.xdg_data_home / "hermes-home")


def test_pythonpath_export_is_idempotent_across_nested_shells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Re-sourcing the profile must not grow PYTHONPATH with duplicates."""
    work, _scratch = _scratch_session(tmp_path, monkeypatch)
    (work / ".canfar-lab").mkdir()
    (work / ".canfar-lab" / "pythonpath").write_text("/a\n# note\n/b\n", encoding="utf-8")
    monkeypatch.setenv("CANFAR_LAB_PYTHONPATH", "/x")
    monkeypatch.setenv("PYTHONPATH", "/user")
    first = resolve_session_env(ensure=False).exports()["PYTHONPATH"]
    assert first == "/x:/a:/b:/user"
    monkeypatch.setenv("PYTHONPATH", first)
    assert resolve_session_env(ensure=False).exports()["PYTHONPATH"] == first


def test_unwritable_paths_do_not_break_env_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read-only runtime root or cache dir crashed `env export` (and so the
    shell profile) with PermissionError instead of exporting what it can."""
    blocked = tmp_path / "ro"
    blocked.write_text("a file, so nothing can be created below it", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("WORK", str(tmp_path / "work"))
    monkeypatch.delenv("SCRATCH", raising=False)
    monkeypatch.delenv("ASTROAI_SESSION_KIND", raising=False)
    monkeypatch.delenv("CANFAR_LAB_BIN_DIR", raising=False)
    monkeypatch.setenv("CANFAR_LAB_RUNTIME_ROOT", str(blocked / "runtime"))
    monkeypatch.setenv("UV_CACHE_DIR", str(blocked / "uv"))
    text = export_shell(ensure=True)
    assert f"{blocked}/runtime/bin" in text
    assert "export " in text

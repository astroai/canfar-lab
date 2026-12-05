from __future__ import annotations

from pathlib import Path

import pytest

from canfar_lab.config.settings import get_settings
from canfar_lab.errors import LabError


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> None:
    get_settings.cache_clear()


def test_yaml_config_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg_dir = home / ".canfar" / "lab"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.yaml").write_text("default_pm: uv\nclone_from_env: ml-base\n")
    monkeypatch.setenv("HOME", str(home))
    settings = get_settings()
    assert settings.default_pm == "uv"
    assert settings.clone_from_env == "ml-base"


def test_desk_is_off_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CANFAR_LAB_DESK", raising=False)
    assert get_settings().desk is False
    get_settings.cache_clear()
    monkeypatch.setenv("CANFAR_LAB_DESK", "yes")
    assert get_settings().desk is True


def test_lab_error_hint() -> None:
    err = LabError("missing tool", hint="astroai doctor")
    assert "missing tool" in str(err)
    assert err.hint == "astroai doctor"


def _home_with_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> Path:
    home = tmp_path / "home"
    cfg = home / ".canfar" / "lab" / "config.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    return cfg


def test_environment_overrides_config_yaml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """docs/config.md: environment variables override YAML."""
    _home_with_config(tmp_path, monkeypatch, "desk_port: 5081\nsync_publish_mode: report\n")
    monkeypatch.setenv("CANFAR_LAB_DESK_PORT", "6001")
    monkeypatch.setenv("CANFAR_LAB_SYNC_PUBLISH_MODE", "commit")
    settings = get_settings()
    assert settings.desk_port == 6001
    assert settings.sync_publish_mode == "commit"
    get_settings.cache_clear()
    monkeypatch.delenv("CANFAR_LAB_DESK_PORT")
    assert get_settings().desk_port == 5081


def test_corrupt_config_yaml_is_a_lab_error_naming_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _home_with_config(tmp_path, monkeypatch, "default_pm: [pixi\n")
    with pytest.raises(LabError) as info:
        get_settings()
    assert str(cfg) in str(info.value)


def test_bad_env_value_is_a_lab_error_naming_the_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CANFAR_LAB_DESK_PORT", "abc")
    with pytest.raises(LabError) as info:
        get_settings()
    assert "CANFAR_LAB_DESK_PORT" in str(info.value)


def _clean_path_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SRCDIR",
        "WORK",
        "SCRATCH",
        "TMP_SRC_DIR",
        "CANFAR_LAB_WORK_DIR",
        "CANFAR_LAB_SCRATCH_DIR",
    ):
        monkeypatch.delenv(name, raising=False)


def test_config_yaml_scratch_dir_beats_bare_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The image bakes ENV SCRATCH=/scratch; a scratch_dir in config.yaml must still win."""
    _clean_path_env(monkeypatch)
    mine, image = tmp_path / "mine", tmp_path / "image"
    mine.mkdir()
    image.mkdir()
    _home_with_config(tmp_path, monkeypatch, f'scratch_dir: "{mine}"\n')
    monkeypatch.setenv("SCRATCH", str(image))
    assert get_settings().resolve_scratch_dir() == mine


def test_canfar_lab_scratch_dir_beats_config_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_path_env(monkeypatch)
    mine, explicit = tmp_path / "mine", tmp_path / "explicit"
    mine.mkdir()
    explicit.mkdir()
    _home_with_config(tmp_path, monkeypatch, f'scratch_dir: "{mine}"\n')
    monkeypatch.setenv("SCRATCH", str(tmp_path))
    monkeypatch.setenv("CANFAR_LAB_SCRATCH_DIR", str(explicit))
    assert get_settings().resolve_scratch_dir() == explicit


@pytest.mark.parametrize("key", ["work_dir", "srcdir"])
def test_srcdir_and_work_beat_config_yaml_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """As in 0.10.0: startup-studio sets SRCDIR/WORK from the Settings code
    folder, which is the supported control; a YAML key must not override it."""
    _clean_path_env(monkeypatch)
    _home_with_config(tmp_path, monkeypatch, f'{key}: "{tmp_path / "mine"}"\n')
    src, work = tmp_path / "session-src", tmp_path / "session-work"
    monkeypatch.setenv("SRCDIR", str(src))
    monkeypatch.setenv("WORK", str(work))
    assert get_settings().resolve_work_dir() == src
    get_settings.cache_clear()
    monkeypatch.delenv("SRCDIR")
    assert get_settings().resolve_work_dir() == work


def test_settings_code_folder_beats_config_yaml_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_path_env(monkeypatch)
    _home_with_config(tmp_path, monkeypatch, f'work_dir: "{tmp_path / "mine"}"\n')
    chosen = tmp_path / "chosen"
    monkeypatch.setattr("canfar_lab.config.settings._saved_code_dir", lambda scratch: chosen)
    assert get_settings().resolve_work_dir() == chosen


@pytest.mark.parametrize("key", ["work_dir", "srcdir"])
def test_config_yaml_work_dir_used_when_nothing_else_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    _clean_path_env(monkeypatch)
    mine = tmp_path / "mine"
    _home_with_config(tmp_path, monkeypatch, f'{key}: "{mine}"\n')
    settings = get_settings()
    assert settings.work_dir == mine
    assert settings.resolve_work_dir() == mine


def test_canfar_lab_work_dir_beats_srcdir_and_config_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_path_env(monkeypatch)
    explicit = tmp_path / "explicit"
    _home_with_config(tmp_path, monkeypatch, f'work_dir: "{tmp_path / "mine"}"\n')
    monkeypatch.setenv("SRCDIR", str(tmp_path / "session-src"))
    monkeypatch.setenv("WORK", str(tmp_path / "session-work"))
    monkeypatch.setenv("CANFAR_LAB_WORK_DIR", str(explicit))
    assert get_settings().resolve_work_dir() == explicit


def test_bare_srcdir_still_used_without_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clean_path_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    src = tmp_path / "src"
    monkeypatch.setenv("SRCDIR", str(src))
    settings = get_settings()
    assert settings.work_dir is None
    assert settings.resolve_work_dir() == src

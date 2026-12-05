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

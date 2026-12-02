from __future__ import annotations

import pytest

from canfar_lab.desk import apps
from canfar_lab.errors import LabError

MAC = "darwin"
LINUX = "linux"


def _which_factory(found: dict[str, str]):
    def which(name: str) -> str | None:
        return found.get(name)

    return which


def test_terminal_darwin_auto_prefers_ghostty(tmp_path):
    installed = {"Ghostty": True, "iTerm": True}
    cmd = apps.terminal_command(
        tmp_path,
        "auto",
        platform=MAC,
        app_installed=lambda app: installed.get(app, False),
    )
    assert cmd == ["open", "-a", "Ghostty", str(tmp_path)]


def test_terminal_darwin_auto_skips_missing_apps(tmp_path):
    cmd = apps.terminal_command(tmp_path, "auto", platform=MAC, app_installed=lambda app: False)
    assert cmd == ["open", "-a", "Terminal", str(tmp_path)]


def test_terminal_darwin_explicit_missing_raises(tmp_path):
    with pytest.raises(LabError):
        apps.terminal_command(tmp_path, "ghostty", platform=MAC, app_installed=lambda app: False)


def test_terminal_darwin_unknown_raises(tmp_path):
    with pytest.raises(LabError):
        apps.terminal_command(tmp_path, "tmux", platform=MAC)


def test_terminal_linux_explicit(tmp_path):
    which = _which_factory({"kitty": "/usr/bin/kitty"})
    cmd = apps.terminal_command(tmp_path, "kitty", platform=LINUX, which=which)
    assert cmd == ["/usr/bin/kitty"]


def test_terminal_linux_explicit_missing_raises(tmp_path):
    with pytest.raises(LabError):
        apps.terminal_command(tmp_path, "kitty", platform=LINUX, which=_which_factory({}))


def test_terminal_linux_env_preference(tmp_path):
    which = _which_factory({"wezterm": "/usr/bin/wezterm", "xterm": "/usr/bin/xterm"})
    cmd = apps.terminal_command(
        tmp_path, "auto", platform=LINUX, which=which, environ={"TERMINAL": "wezterm"}
    )
    assert cmd == ["/usr/bin/wezterm"]


def test_terminal_linux_fallback_list(tmp_path):
    which = _which_factory({"x-terminal-emulator": "/usr/bin/x-terminal-emulator"})
    cmd = apps.terminal_command(tmp_path, "auto", platform=LINUX, which=which, environ={})
    assert cmd == ["/usr/bin/x-terminal-emulator"]


def test_terminal_linux_none_found_raises(tmp_path):
    with pytest.raises(LabError):
        apps.terminal_command(
            tmp_path, "auto", platform=LINUX, which=_which_factory({}), environ={}
        )


def test_open_terminal_runs_runner(tmp_path):
    which = _which_factory({"kitty": "/usr/bin/kitty"})
    description = apps.open_terminal(
        tmp_path, "kitty", runner=lambda cmd, cwd: 0, platform=LINUX, which=which
    )
    assert description == "/usr/bin/kitty"


def test_default_runner_does_not_wait_for_a_terminal_window(tmp_path):
    """A Linux emulator runs until its window closes. The runner used
    subprocess.run(timeout=30): Login raised TimeoutExpired after 30 s."""
    import time

    started = time.monotonic()
    assert apps._default_runner(["sleep", "30"], tmp_path) == 0
    assert time.monotonic() - started < 10
    assert apps._default_runner(["false"], tmp_path) == 1
    assert apps._default_runner(["/no/such/terminal"], tmp_path) == 127

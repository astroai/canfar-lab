"""Open a terminal for the Desk dock's Login button.

macOS uses ``open -a <App> <dir>`` (Ghostty, iTerm, Terminal all accept a
folder). Linux uses ``$TERMINAL`` or a known emulator with ``cwd=dir``.
Everything is injectable so tests can pin a platform without a display.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from canfar_lab.errors import LabError

#: terminal key → macOS app name
TERMINAL_APPS: dict[str, str] = {
    "ghostty": "Ghostty",
    "iterm": "iTerm",
    "terminal": "Terminal",
}

_LINUX_TERMINALS = (
    "x-terminal-emulator",
    "gnome-terminal",
    "konsole",
    "wezterm",
    "alacritty",
    "kitty",
    "xterm",
)

Runner = Callable[..., object]


def _platform() -> str:
    return sys.platform


def _app_installed(app: str) -> bool:
    for root in ("/Applications", "/System/Applications", str(Path.home() / "Applications")):
        if Path(root, f"{app}.app").is_dir():
            return True
    return False


def terminal_command(
    path: Path,
    terminal: str = "auto",
    *,
    platform: str | None = None,
    which: Callable[[str], str | None] = shutil.which,
    app_installed: Callable[[str], bool] = _app_installed,
    environ: dict[str, str] | None = None,
) -> list[str]:
    """argv that opens a terminal in ``path``."""
    plat = platform or _platform()
    env = environ if environ is not None else os.environ
    wanted = (terminal or "auto").strip().lower()

    if plat == "darwin":
        if wanted == "auto":
            for key in ("ghostty", "iterm"):
                app = TERMINAL_APPS[key]
                if app_installed(app):
                    return ["open", "-a", app, str(path)]
            return ["open", "-a", TERMINAL_APPS["terminal"], str(path)]
        if wanted in TERMINAL_APPS:
            app = TERMINAL_APPS[wanted]
            if wanted != "terminal" and not app_installed(app):
                raise LabError(
                    f"Terminal app not installed: {app}",
                    hint="Set apps_terminal to `terminal`, `iterm`, or `ghostty`.",
                )
            return ["open", "-a", app, str(path)]
        raise LabError(f"Unknown terminal: {terminal}", hint="Use auto|ghostty|iterm|terminal")

    if wanted not in ("auto", ""):
        found = which(wanted)
        if found:
            return [found]
        raise LabError(f"Terminal not found: {terminal}", hint="Install it or set apps_terminal.")
    env_terminal = str(env.get("TERMINAL", "")).strip()
    if env_terminal:
        found = which(env_terminal)
        if found:
            return [found]
    for name in _LINUX_TERMINALS:
        found = which(name)
        if found:
            return [found]
    raise LabError(
        "No terminal emulator found",
        hint="Install one or set $TERMINAL / apps_terminal.",
    )


def _default_runner(cmd: list[str], cwd: Path) -> int:
    """Start *cmd* detached; its exit code if it ends within 5 s, else 0.

    macOS ``open -a`` returns at once. A Linux terminal emulator keeps running
    while its window is open: ``subprocess.run(timeout=30)`` used to raise
    TimeoutExpired after 30 s, so the dock's Login button always failed there.
    """
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return 127
    try:
        return proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return 0


def open_terminal(
    path: Path,
    terminal: str = "auto",
    *,
    runner: Runner | None = None,
    **kwargs,  # noqa: ANN003 — forwarded to terminal_command
) -> str:
    """Launch a terminal in ``path``; returns a human description."""
    target = Path(path).expanduser().resolve()
    cmd = terminal_command(target, terminal, **kwargs)
    run = runner or _default_runner
    if run(cmd, target) != 0:  # type: ignore[call-arg]
        raise LabError(f"Terminal launch failed: {' '.join(cmd)}")
    return " ".join(cmd)


__all__ = ["TERMINAL_APPS", "open_terminal", "terminal_command"]

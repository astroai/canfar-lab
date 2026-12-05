"""``canfar lab`` must start without the platform client's config loader."""

from __future__ import annotations

import os
import re
import subprocess
import sys

import pytest

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _help_text(proc: subprocess.CompletedProcess[str]) -> str:
    """Help as one line. GitHub Actions color and a narrow column split flags."""
    return _ANSI.sub("", proc.stdout).replace("\n", "")


def test_lab_dispatch_does_not_load_platform_config() -> None:
    env = os.environ.copy()
    env["COLUMNS"] = "120"
    env["NO_COLOR"] = "1"
    env.pop("FORCE_COLOR", None)
    proc = subprocess.run(
        [sys.executable, "-m", "canfar_lab.cli.dispatch", "lab", "studio", "--help"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "ConfigResetRequiredError" not in proc.stderr
    assert "--no-open" in _help_text(proc)


def test_lab_dispatch_usage_names_canfar_lab() -> None:
    env = os.environ.copy()
    env["COLUMNS"] = "200"
    env["NO_COLOR"] = "1"
    env.pop("FORCE_COLOR", None)
    proc = subprocess.run(
        [sys.executable, "-m", "canfar_lab.cli.dispatch", "lab", "cluster", "--help"],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Usage: canfar lab cluster" in _help_text(proc)


_LOCK_ERROR = """
import sys
import canfar_lab.cli.status as status
from canfar_lab.errors import LabError

def held(*_a, **_k):
    raise LabError("Timed out waiting for /home/u/.canfar/lab/x.lock", hint="retry")

status.collect_resources = held
via = sys.argv[1]
if via == "canfar":
    sys.argv = ["canfar", "lab", "status"]
    from canfar.cli.main import main
elif via == "dispatch":
    sys.argv = ["canfar", "lab", "status"]
    from canfar_lab.cli.dispatch import main
else:
    sys.argv = ["canfar-lab", "status"]
    from canfar_lab.cli.main import main_entry as main
raise SystemExit(main())
"""


@pytest.mark.parametrize("via", ["canfar", "dispatch", "canfar-lab"])
def test_lab_error_is_a_message_on_every_entry_point(via: str, tmp_path) -> None:
    """A LabError (e.g. a lock timeout) is 'Error: …' and exit 1, never a traceback."""
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-c", _LOCK_ERROR, via],
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
    )
    assert proc.returncode == 1, proc.stderr
    assert "Traceback" not in proc.stderr
    assert "Timed out waiting for" in proc.stderr

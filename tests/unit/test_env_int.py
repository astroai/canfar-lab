"""Bad numeric env values fall back to defaults instead of breaking every command."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from canfar_lab.utils.env import env_int


@pytest.mark.parametrize("raw", ["30m", "", "  ", "1.5"])
def test_env_int_falls_back(raw: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANFAR_LAB_TEST_INT", raw)
    assert env_int("CANFAR_LAB_TEST_INT", 7) == 7


def test_env_int_reads_a_number(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANFAR_LAB_TEST_INT", " 42 ")
    assert env_int("CANFAR_LAB_TEST_INT", 7) == 42


def test_cli_starts_with_a_bad_timeout_value() -> None:
    env = dict(os.environ)
    env["CANFAR_LAB_AGENT_INSTALL_TIMEOUT"] = "30m"
    env["CANFAR_LAB_AGENT_LOCK_TIMEOUT"] = ""
    env["CANFAR_LAB_AGENT_GIT_TIMEOUT"] = "x"
    env["CANFAR_LAB_SNAPSHOT_TIMEOUT"] = "1h"
    env["CANFAR_LAB_RESUME_INSTALL_TIMEOUT"] = "30m"
    code = (
        "import canfar_lab.cli.main, canfar_lab.session.snapshots, "
        "canfar_lab.session.snapshot_parts"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr

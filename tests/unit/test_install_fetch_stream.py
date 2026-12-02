"""Streaming installer runs honour the install budget."""

from __future__ import annotations

import subprocess
import time

import pytest

from canfar_lab.agent.install_fetch import _stream_installer
from canfar_lab.errors import LabError


def test_stream_installer_kills_a_stalled_installer() -> None:
    """The old ``wait(timeout)`` ran only after stdout closed: a hang never ended."""
    started = time.monotonic()
    # The background child keeps stdout open after bash itself would exit.
    script = b"echo starting\nsleep 30 &\nsleep 30\n"
    code, text, timed_out = _stream_installer(["bash", "-s"], script, {"PATH": "/usr/bin:/bin"}, 1)
    assert timed_out is True
    assert code != 0
    assert "starting" in text
    assert time.monotonic() - started < 15


def test_stream_installer_reports_exit_code_and_output() -> None:
    code, text, timed_out = _stream_installer(
        ["bash", "-s"], b"echo hello\nexit 3\n", {"PATH": "/usr/bin:/bin"}, 30
    )
    assert (code, timed_out) == (3, False)
    assert text == "hello"


def test_quiet_install_is_bounded_when_a_child_keeps_the_pipe(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Non-TTY installs used subprocess.run(capture_output, timeout): on
    timeout it killed bash only, then waited for the pipe a background child
    still held, forever. Both modes now go through the process-group watchdog."""
    from canfar_lab.agent import install_fetch

    real_run = subprocess.run

    def fake_run(cmd: list[str], *a: object, **k: object) -> object:
        if cmd[0] == "curl":  # hand back a stalling script
            return subprocess.CompletedProcess(cmd, 0, b"echo hi\nsleep 30 &\nsleep 30\n", b"")
        return real_run(cmd, *a, **k)  # type: ignore[call-overload]

    monkeypatch.setattr(install_fetch, "_require", lambda cmd: None)
    monkeypatch.setattr(
        install_fetch, "curl_installer_environ", lambda env=None: {"PATH": "/usr/bin:/bin"}
    )
    monkeypatch.setattr(install_fetch.subprocess, "run", fake_run)
    # The bash budget is floored at 30 s; shrink it at the runner.
    monkeypatch.setattr(
        install_fetch,
        "_stream_installer",
        lambda cmd, script, env, budget, **k: _stream_installer(cmd, script, env, 1, **k),
    )
    started = time.monotonic()
    with pytest.raises(LabError, match="timed out"):
        install_fetch._curl_pipe_bash("https://example.test/i.sh", stream=False)
    assert time.monotonic() - started < 15
    assert "hi" not in capsys.readouterr().err  # quiet mode does not echo

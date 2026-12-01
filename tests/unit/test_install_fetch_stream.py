"""Streaming installer runs honour the install budget."""

from __future__ import annotations

import time

from canfar_lab.agent.install_fetch import _stream_installer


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

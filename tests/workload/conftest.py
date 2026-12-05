"""Shared fixtures for the canfar_workload tests."""

from __future__ import annotations

import pytest


class SweepClock:
    """Fake clock for teardown sweeps: ``sleep`` advances time instantly."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def _instant_teardown_sweeps(monkeypatch: pytest.MonkeyPatch) -> SweepClock:
    """``cluster stop`` waits out a quiet period; tests must not sleep through it."""
    clock = SweepClock()
    try:
        import canfar_workload.autoscaler as autoscaler
    except ImportError:  # pragma: no cover — collected without the package
        return clock
    monkeypatch.setattr(autoscaler, "_sweep_clock", clock.monotonic)
    monkeypatch.setattr(autoscaler, "_sweep_sleep", clock.sleep)
    return clock

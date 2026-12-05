"""Regression tests for the December review of canfar_workload."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

runner = CliRunner()

_MANIFEST = """\
name: job
image: images.canfar.net/astroai/improc:26.12
cmd: bash
args: /arc/x/run.sh {unit}
units: [u0, u1]
"""


def _manifest(tmp_path: Path) -> Path:
    path = tmp_path / "job.yaml"
    path.write_text(_MANIFEST, encoding="utf-8")
    return path


@pytest.mark.parametrize("verb", ["run", "cancel"])
def test_root_dry_run_reaches_fanout(
    verb: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`canfar lab --dry-run fanout run|cancel` launches and deletes nothing."""
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    manifest = _manifest(tmp_path)
    with (
        patch("canfar_workload.canfar_ops.CanfarOps") as ops,
        patch("canfar_workload.fanout.Fanout") as fanout,
    ):
        result = runner.invoke(app, ["--dry-run", "fanout", verb, str(manifest)])
    assert result.exit_code == 0, result.output
    ops.assert_not_called()
    fanout.assert_not_called()
    assert not (tmp_path / ".canfar/lab/fanout/job/CANCEL").exists()


def test_root_json_reaches_fanout_status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_lab.cli.main import app

    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["--json", "fanout", "status", str(_manifest(tmp_path))])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["meta"] == {}

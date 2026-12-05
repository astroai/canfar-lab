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


@pytest.mark.parametrize("cluster_id", ["mgr-u4n3gbxq", "local", "Default_1"])
def test_legacy_write_config_loads_in_the_provider(
    cluster_id: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ray-head-start.sh passes RAY_CLUSTER_ID, which is mgr-<session> without a config.

    The provider validates the inline config; a name it rejects stopped Ray's
    autoscaler from starting at all.
    """
    from unittest.mock import MagicMock

    from canfar_workload.autoscaler import PoolScaler, _load_config_from, write_autoscaling_config

    monkeypatch.setenv("HOME", str(tmp_path))
    path = write_autoscaling_config(
        path=tmp_path / "autoscaling.yaml",
        cluster_name=cluster_id,
        worker_count=0,
        max_workers=4,
    )
    doc = json.loads(path.read_text(encoding="utf-8").split("\n", 1)[1])
    name = doc["cluster_name"]
    scaler = PoolScaler(name, _load_config_from(doc["provider"]["config"], name), ops=MagicMock())
    assert scaler.config.name == name
    assert set(scaler.config.pools) == {"cpu"}


def test_find_manager_needs_the_manager_image() -> None:
    """A session that only shares a manager name is someone else's work."""
    from canfar_workload.canfar_ops import CanfarOps

    rows = [
        {
            "id": "s1",
            "name": "astroai-compute",
            "status": "Running",
            "image": "images.canfar.net/astroai/studio:26.12",
        },
        {
            "id": "s2",
            "name": "ray-manager",
            "status": "Running",
            "image": "images.canfar.net/skaha/notebook:latest",
        },
    ]
    ops = CanfarOps()
    with patch.object(CanfarOps, "list_sessions", return_value=rows):
        assert ops.find_manager() is None
    rows.append(
        {
            "id": "m1",
            "name": "raymgr",
            "status": "Pending",
            "image": "images.canfar.net/astroai/ray-manager:26.12",
        }
    )
    with patch.object(CanfarOps, "list_sessions", return_value=rows):
        assert ops.find_manager()["id"] == "m1"
    # A row without an image (older Skaha) still matches by the names we use.
    with patch.object(
        CanfarOps,
        "list_sessions",
        return_value=[{"id": "m2", "name": "raymgr", "status": "Running"}],
    ):
        assert ops.find_manager()["id"] == "m2"

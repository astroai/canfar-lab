"""Node pools, per-cluster config files and the private canfar config copy."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
import yaml

from canfar_workload import cluster_config as cc
from canfar_workload.pools import (
    AUTO_MAX_WORKERS,
    BUILTIN_POOLS,
    NodePool,
    check_worker_image,
    image_notes,
    parse_pool_spec,
    pool_resource_name,
    ray_memory_split,
)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_IMAGE_TAG", "26.12")
    return tmp_path


def test_builtin_pools_are_valid_and_typed() -> None:
    for pool in BUILTIN_POOLS.values():
        pool.validate()
    assert BUILTIN_POOLS["cpu-io"].flexible
    assert not BUILTIN_POOLS["mem-xl"].flexible
    assert BUILTIN_POOLS["gpu"].gpus == 1
    # cpu-io runs the improc science image (Ray in its venv); the rest ray-worker.
    assert BUILTIN_POOLS["cpu-io"].image == "improc"
    assert {p.image for n, p in BUILTIN_POOLS.items() if n != "cpu-io"} == {"ray-worker"}


def test_fixed_pool_falls_back_to_flexible() -> None:
    shapes = BUILTIN_POOLS["mem-xl"].shapes()
    assert [s.flexible for s in shapes] == [False, True]
    assert shapes[1].describe() == "flexible 8c/64G"
    assert len(BUILTIN_POOLS["gpu"].shapes()) == 1
    assert len(BUILTIN_POOLS["cpu-io"].shapes()) == 1


def test_explicit_fallback_shapes() -> None:
    pool = NodePool(
        "big",
        flexible=False,
        cores=16,
        ram_gb=128,
        fallback=[{"cores": 8, "ram": 64}, {"flexible": True}],
    )
    assert [s.describe() for s in pool.shapes()] == [
        "fixed 16c/128G",
        "fixed 8c/64G",
        "flexible 16c/128G",
    ]


def test_ray_resources_and_memory_split() -> None:
    pool = NodePool("cpu-io", cores=4, ram_gb=16, resources={"io": 2})
    res = pool.ray_resources()
    heap, store = ray_memory_split(16)
    assert res["CPU"] == 4 and res["memory"] == heap and res["io"] == 2
    assert res[pool_resource_name("cpu-io")] == 1000
    assert heap + store < 16 * 1024**3
    assert pool.ray_labels()["astroai.pool"] == "cpu-io"


@pytest.mark.parametrize(
    ("spec", "check"),
    [
        ("cpu-io", lambda p: p.max_workers == AUTO_MAX_WORKERS and p.flexible),
        ("cpu:max=auto", lambda p: p.max_workers == AUTO_MAX_WORKERS),
        ("cpu:max=20", lambda p: p.max_workers == 20),
        ("cpu-io:max=16", lambda p: p.max_workers == 16 and p.image == "improc"),
        ("cpu:image=specproc", lambda p: p.image == "specproc"),
        (
            "cpu:image=images.canfar.net/me/ray-mine:1.0",
            lambda p: p.image == "images.canfar.net/me/ray-mine:1.0",
        ),
        # Retired name: read as improc (a tag is kept).
        ("cpu-io:image=ray-worker-improc", lambda p: p.image == "improc"),
        ("cpu:image=ray-worker-improc:26.11", lambda p: p.image == "improc:26.11"),
        (
            "mine:cores=3,ram=12,max=2,fixed,res.io=1,label.team=x,pending=5",
            lambda p: (
                (p.cores, p.ram_gb, p.flexible, p.resources, p.labels, p.pending_minutes)
                == (3, 12, False, {"io": 1.0}, {"team": "x"}, 5)
            ),
        ),
        ("mem-xl:flexible=true", lambda p: p.flexible),
    ],
)
def test_parse_pool_spec(spec: str, check) -> None:  # noqa: ANN001
    assert check(parse_pool_spec(spec))


@pytest.mark.parametrize(
    "spec",
    [
        "nosuch",
        "cpu:bogus=1",
        "Bad_Name:cores=1",
        "cpu:min=5,max=1",
        "cpu:res.CPU=2",
        "cpu:junk",
        "cpu:image=",
        "cpu:image=Not An Image",
        "cpu:image=improc;rm -rf",
        "cpu:image=$HOME/x:1",
    ],
)
def test_parse_pool_spec_rejects(spec: str) -> None:
    with pytest.raises(ValueError):
        parse_pool_spec(spec)


def test_save_and_load_cluster_config(home: Path) -> None:
    config = cc.ClusterConfig(
        pools={"cpu-io": parse_pool_spec("cpu-io"), "mem-xl": parse_pool_spec("mem-xl")}
    )
    path = cc.save_cluster_config(config, ray_version="2.60.1")
    assert path == home / ".canfar/lab/ray/clusters/default/cluster.json"
    assert cc.active_cluster_name() == "default"
    loaded = cc.load_cluster_config()
    assert loaded is not None and set(loaded.pools) == {"cpu-io", "mem-xl"}
    doc = yaml.safe_load(config.yaml_path.read_text())
    assert doc["max_workers"] == AUTO_MAX_WORKERS + 2  # cpu-io: auto; mem-xl: 2
    assert set(doc["available_node_types"]) == {"ray.head.default", "cpu-io", "mem-xl"}
    mem = doc["available_node_types"]["mem-xl"]
    assert mem["resources"]["CPU"] == 8 and mem["labels"]["astroai.pool"] == "mem-xl"
    pc = doc["provider"]["config"]
    assert pc["cluster_config_path"] == str(path) and pc["ray_version"] == "2.60.1"
    assert doc["provider"]["foreground_node_launch"] is True
    assert config.nodes_dir.is_dir()


def test_yaml_matches_ray_schema_keys(home: Path) -> None:
    """Only keys Ray's autoscaler schema allows (additionalProperties: false)."""
    allowed_top = {
        "cluster_name",
        "max_workers",
        "upscaling_speed",
        "idle_timeout_minutes",
        "provider",
        "auth",
        "docker",
        "head_node_type",
        "file_mounts",
        "cluster_synced_files",
        "file_mounts_sync_continuously",
        "rsync_exclude",
        "rsync_filter",
        "metadata",
        "initialization_commands",
        "setup_commands",
        "head_setup_commands",
        "worker_setup_commands",
        "head_start_ray_commands",
        "worker_start_ray_commands",
        "no_restart",
        "available_node_types",
    }
    allowed_type = {
        "node_config",
        "min_workers",
        "max_workers",
        "idle_timeout_s",
        "priority",
        "resources",
        "labels",
        "initialization_commands",
        "worker_setup_commands",
        "docker",
    }
    doc = json.loads(cc.autoscaling_yaml_text(cc.ClusterConfig()).split("\n", 1)[1])
    assert set(doc) <= allowed_top
    for spec in doc["available_node_types"].values():
        assert set(spec) <= allowed_type


def test_manager_env_lines(home: Path) -> None:
    config = cc.ClusterConfig(name="mine", autoscaler_version=2, gcs_reconnect_timeout_s=300)
    lines = cc.manager_env_lines(config)
    assert "RAY_CLUSTER_ID=mine" in lines
    assert "RAY_enable_autoscaler_v2=1" in lines
    assert "RAY_GCS_RECONNECT_TIMEOUT_S=300" in lines
    assert all(" " not in line and "$" not in line for line in lines)


def test_cluster_config_validation() -> None:
    with pytest.raises(ValueError):
        cc.ClusterConfig(name="Bad Name").validate()
    with pytest.raises(ValueError):
        cc.ClusterConfig(mode="batch").validate()
    with pytest.raises(ValueError):
        cc.ClusterConfig.from_dict({"pools": {}, "surprise": 1})


def test_load_pools_file(tmp_path: Path) -> None:
    path = tmp_path / "pools.yaml"
    path.write_text(
        "pools:\n"
        "  cpu-io: {image: ray-worker-improc, max_workers: 12}\n"
        "  sp: {image: specproc}\n"
        "  big: {from: mem-xl, ram_gb: 96}\n"
        "  tiny: {cores: 1, ram_gb: 2}\n",
        encoding="utf-8",
    )
    pools = cc.load_pools_file(path)
    assert pools["cpu-io"].image == "improc" and pools["cpu-io"].max_workers == 12
    assert pools["sp"].image == "specproc"
    assert pools["big"].ram_gb == 96 and not pools["big"].flexible
    assert pools["tiny"].cores == 1
    path.write_text("pools: {x: {from: nope}}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="unknown built-in"):
        cc.load_pools_file(path)


def test_expand_image(home: Path) -> None:
    assert cc.expand_image("improc") == "images.canfar.net/astroai/improc:26.12"
    assert cc.expand_image("specproc") == "images.canfar.net/astroai/specproc:26.12"
    assert cc.expand_image("ray-worker") == "images.canfar.net/astroai/ray-worker:26.12"
    assert cc.expand_image("ray-worker:dev") == "images.canfar.net/astroai/ray-worker:dev"
    assert cc.expand_image("example.org/p/i:1") == "example.org/p/i:1"
    digest = "sha256:" + "a" * 64
    assert cc.expand_image(f"improc@{digest}") == f"images.canfar.net/astroai/improc@{digest}"


@pytest.mark.parametrize(
    "image",
    [
        "ray-worker",
        "improc",
        "specproc:26.12",
        "images.canfar.net/astroai/improc:26.12",
        "localhost:5000/me/img",
        "ghcr.io/org/sub/name:v1.2-rc_3",
        "images.canfar.net/me/img@sha256:" + "0" * 64,
    ],
)
def test_worker_image_references_accepted(image: str) -> None:
    assert check_worker_image(image) is None


@pytest.mark.parametrize(
    "image",
    ["", "Improc", "improc:", "a b", "x/../y", "img:tag with space", "$IMG", "img;id", "a" * 300],
)
def test_worker_image_junk_rejected(image: str) -> None:
    assert check_worker_image(image)


def test_retired_image_in_old_cluster_json_reads_as_improc(home: Path) -> None:
    """cluster.json written before the retirement names ray-worker-improc."""
    config = cc.ClusterConfig(pools={"cpu-io": parse_pool_spec("cpu-io")})
    cc.save_cluster_config(config)
    data = json.loads(config.config_path.read_text())
    data["pools"]["cpu-io"]["image"] = "ray-worker-improc"
    config.config_path.write_text(json.dumps(data))
    with image_notes() as notes:
        loaded = cc.load_cluster_config()
    assert loaded is not None and loaded.pools["cpu-io"].image == "improc"
    assert len(notes) == 1 and "retired" in notes[0] and "'improc'" in notes[0]


def test_legacy_env_becomes_one_fixed_pool(home: Path) -> None:
    from canfar_workload.autoscaler import write_manager_autoscaling_env

    path = write_manager_autoscaling_env(max_workers=3, cores=2, ram_gb=8)
    config = cc.legacy_env_config(path)
    assert config is not None
    assert config.pools["cpu"].max_workers == 3 and not config.pools["cpu"].flexible


def test_private_canfar_config_copy(home: Path, tmp_path: Path, monkeypatch) -> None:
    """F10: the manager reads a private copy; the shared file is never rewritten."""
    import canfar

    from canfar_workload.canfar_config import ENV, use_private_canfar_config

    shared = home / ".canfar" / "config.yaml"
    shared.parent.mkdir(parents=True)
    shared.write_text("version: 2\n", encoding="utf-8")
    before = shared.stat().st_mtime
    private_dir = tmp_path / "private" / ".canfar"
    monkeypatch.setenv(ENV, str(private_dir))
    monkeypatch.setattr(canfar, "CONFIG_PATH", canfar.CONFIG_PATH)
    monkeypatch.setattr(canfar, "CONFIG_DIR", canfar.CONFIG_DIR)
    import canfar.models.config as model

    monkeypatch.setattr(model, "CONFIG_PATH", model.CONFIG_PATH)
    private = use_private_canfar_config()
    assert private == private_dir / "config.yaml"
    assert private.read_text() == "version: 2\n"
    assert private == canfar.CONFIG_PATH and private == model.CONFIG_PATH
    assert oct(os.stat(private).st_mode & 0o777) == "0o600"
    # A newer shared file is copied again; the copy never flows back.
    time.sleep(0.01)
    shared.write_text("version: 2\n# relogin\n", encoding="utf-8")
    os.utime(shared, (time.time() + 5, time.time() + 5))
    use_private_canfar_config()
    assert "relogin" in private.read_text()
    private.write_text("version: 3\n", encoding="utf-8")
    assert "version: 2" in shared.read_text()
    assert shared.stat().st_mtime >= before


def test_private_canfar_config_off_by_default(monkeypatch) -> None:
    from canfar_workload.canfar_config import ENV, use_private_canfar_config

    monkeypatch.delenv(ENV, raising=False)
    assert use_private_canfar_config() is None

"""canfar_lab.session.cluster: thin wrappers over canfar_workload payloads."""

from __future__ import annotations

from typing import Any

import pytest

import canfar_workload.cli as wl
from canfar_lab.errors import LabError
from canfar_lab.session import cluster
from canfar_workload.manager_client import NoManagerError


def test_status_not_running_when_no_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_address(address: str | None = None) -> dict[str, Any]:
        raise NoManagerError("No Ray manager address.")

    monkeypatch.setattr(wl, "cluster_status_payload", _no_address)
    monkeypatch.setattr(wl, "dashboard_url_payload", _no_address)
    monkeypatch.setattr(cluster, "_live_manager", lambda: (None, False, None))
    for name in ("CANFAR_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL"):
        monkeypatch.delenv(name, raising=False)
    result = cluster.status()
    assert result == {
        "ok": True,
        "running": False,
        "state": "none",
        "message": "No cluster is running.",
        "detail": "No Ray manager address.",
        "dashboard_url": None,
    }


def test_stale_exported_address_is_forgotten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Session start exported a dead manager's URL: say "none", not a raw 404."""
    dead = "https://workloads.canfar.net/session/contrib/old123/dashboard"
    monkeypatch.setenv("CANFAR_RAY_JOBS_ADDRESS", dead)
    cleared: list[bool] = []

    def _gone(address: str | None = None) -> dict[str, Any]:
        raise RuntimeError("Client error '404 Not Found' for url '.../api/v1/status'")

    monkeypatch.setattr(wl, "cluster_status_payload", _gone)
    monkeypatch.setattr(cluster, "_live_manager", lambda: (None, False, None))
    import canfar_workload.dashboard as dash

    monkeypatch.setattr(dash, "clear_persisted_connect_urls", lambda: cleared.append(True) or 1)
    result = cluster.status()
    assert result["state"] == "none" and result["message"] == "No cluster is running."
    assert "CANFAR_RAY_JOBS_ADDRESS" not in __import__("os").environ
    assert cleared == [True]


def test_stale_exported_address_falls_back_to_live_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CANFAR_RAY_JOBS_ADDRESS", "https://x/session/contrib/old/dashboard")
    live = "https://x/session/contrib/new/dashboard"
    payload = {"cluster": {"phase": "Ready"}, "joined_workers": 1, "auth": {"authenticated": True}}

    def _status(address: str | None = None) -> dict[str, Any]:
        if address != live:
            raise RuntimeError("404")
        return payload

    monkeypatch.setattr(wl, "cluster_status_payload", _status)
    monkeypatch.setattr(wl, "dashboard_url_payload", lambda address=None: address)
    monkeypatch.setattr(cluster, "_live_manager", lambda: (live, True, "new"))
    result = cluster.status()
    assert result["state"] == "running" and result["address"] == live
    assert result["dashboard_url"] == live


def test_manager_without_address_is_starting(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CANFAR_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL"):
        monkeypatch.delenv(name, raising=False)

    def _none(address: str | None = None) -> dict[str, Any]:
        raise NoManagerError("No Ray manager address.")

    monkeypatch.setattr(wl, "cluster_status_payload", _none)
    monkeypatch.setattr(cluster, "_live_manager", lambda: (None, True, "pend1"))
    result = cluster.status()
    assert result["state"] == "starting" and result["manager_id"] == "pend1"


def test_status_running(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {
        "cluster": {"phase": "Ready", "worker_count": 2},
        "ray_address": "ray://head:10001",
        "ray_nodes_alive": 3,
        "joined_workers": 2,
        "workers": [{"name": "w1"}],
        "auth": {"authenticated": True},
    }
    monkeypatch.setattr(wl, "cluster_status_payload", lambda address=None: payload)
    monkeypatch.setattr(wl, "dashboard_url_payload", lambda address=None: "https://x/dashboard")
    result = cluster.status()
    assert result["running"] and result["phase"] == "Ready"
    assert result["workers_joined"] == 2 and result["authenticated"]
    assert result["dashboard_url"] == "https://x/dashboard"


def test_start_and_stop_wrap_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def _start(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {"ray_address": "ray://h"}

    monkeypatch.setattr(wl, "cluster_start_payload", _start)
    assert cluster.start(max_workers=3) == {"ok": True, "ray_address": "ray://h"}
    assert seen["max_workers"] == 3

    def _fail(**_: Any) -> dict[str, Any]:
        raise RuntimeError("manager not ready")

    monkeypatch.setattr(wl, "cluster_stop_payload", _fail)
    with pytest.raises(LabError, match="manager not ready"):
        cluster.stop()


def test_jobs_newest_first_and_limited(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {
            "submission_id": f"r{i}",
            "status": "succeeded",
            "entrypoint": "python x.py",
            "start_time": i,
        }
        for i in range(5)
    ]
    monkeypatch.setattr(wl, "job_list_payload", lambda address=None: {"jobs": rows})
    result = cluster.jobs(limit=2)
    assert [j["id"] for j in result["jobs"]] == ["r4", "r3"]

    def _down(address: str | None = None) -> dict[str, Any]:
        raise ConnectionError("refused")

    monkeypatch.setattr(wl, "job_list_payload", _down)
    assert cluster.jobs() == {"ok": True, "jobs": [], "detail": "refused"}


def test_live_headless_manager_is_found_by_its_head_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A headless manager has no connect URL: its address is head.json's pod IP."""
    import canfar_workload.dashboard as dash

    monkeypatch.setattr(cluster, "_list_manager", lambda: (None, True, "mgr1"))
    monkeypatch.setattr(
        dash,
        "headless_jobs_url",
        lambda manager_id=None: "http://10.0.0.5:8265" if manager_id == "mgr1" else None,
    )
    assert cluster._live_manager() == ("http://10.0.0.5:8265", True, "mgr1")


def test_stale_export_falls_back_to_a_live_headless_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import canfar_workload.dashboard as dash

    monkeypatch.setenv("CANFAR_RAY_JOBS_ADDRESS", "http://10.0.0.9:8265")
    live = "http://10.0.0.5:8265"
    payload = {"cluster": {"phase": "Ready"}, "auth": {"authenticated": True}}

    def _status(address: str | None = None) -> dict[str, Any]:
        if address != live:
            raise ConnectionError("refused")
        return payload

    monkeypatch.setattr(wl, "cluster_status_payload", _status)
    monkeypatch.setattr(wl, "dashboard_url_payload", lambda address=None: address)
    monkeypatch.setattr(cluster, "_list_manager", lambda: (None, True, "mgr1"))
    monkeypatch.setattr(dash, "headless_jobs_url", lambda manager_id=None: live)
    result = cluster.status()
    assert result["state"] == "running" and result["address"] == live


def test_token_refused_is_not_reported_as_no_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_workload.ray_auth import RayAuthError

    def _refused(address: str | None = None) -> dict[str, Any]:
        raise RayAuthError("The ray-manager refused your Ray token (HTTP 401).")

    monkeypatch.setattr(wl, "cluster_status_payload", _refused)
    monkeypatch.setattr(cluster, "_live_manager", lambda: (None, True, "mgr1"))
    for name in ("CANFAR_RAY_JOBS_ADDRESS", "RAY_DASHBOARD_URL"):
        monkeypatch.delenv(name, raising=False)
    result = cluster.status()
    assert result["state"] == "unauthorized" and result["running"] is False
    assert "token" in result["message"] and "HTTP 401" in result["detail"]


def test_a_failed_canfar_listing_does_not_forget_the_cluster_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Expired login or a listing error is "unknown", not "no manager": keep the address."""
    import canfar_workload.canfar_ops as ops_mod
    import canfar_workload.dashboard as dash

    address = "https://x/session/contrib/abc/dashboard"
    monkeypatch.setenv("CANFAR_RAY_JOBS_ADDRESS", address)

    def _busy(address: str | None = None) -> dict[str, Any]:
        raise ConnectionError("manager busy")

    class _Ops:
        def auth_status(self) -> Any:
            raise RuntimeError("Skaha listing failed")

    monkeypatch.setattr(wl, "cluster_status_payload", _busy)
    monkeypatch.setattr(ops_mod, "CanfarOps", _Ops)
    cleared: list[bool] = []
    monkeypatch.setattr(dash, "clear_persisted_connect_urls", lambda: cleared.append(True) or 1)
    cluster.status()
    assert cleared == []
    assert __import__("os").environ.get("CANFAR_RAY_JOBS_ADDRESS") == address


def test_a_listing_that_finds_no_manager_still_forgets_the_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import canfar_workload.canfar_ops as ops_mod
    import canfar_workload.dashboard as dash

    monkeypatch.setenv("CANFAR_RAY_JOBS_ADDRESS", "https://x/session/contrib/old/dashboard")

    def _gone(address: str | None = None) -> dict[str, Any]:
        raise RuntimeError("404")

    class _Ops:
        def auth_status(self) -> Any:
            return type("A", (), {"authenticated": True})()

        def find_manager(self) -> None:
            return None

    monkeypatch.setattr(wl, "cluster_status_payload", _gone)
    monkeypatch.setattr(ops_mod, "CanfarOps", _Ops)
    cleared: list[bool] = []
    monkeypatch.setattr(dash, "clear_persisted_connect_urls", lambda: cleared.append(True) or 1)
    assert cluster.status()["state"] == "none"
    assert cleared == [True]


# --- worker images (Settings → Cluster) ---------------------------------------------


@pytest.fixture
def ray_home(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("RAY_IMAGE_TAG", "26.12")
    monkeypatch.setattr(cluster, "_older_manager_running", lambda: False)
    return tmp_path


def test_pools_without_a_cluster_config_offer_the_default(ray_home: Any) -> None:
    view = cluster.pools()
    assert view["configured"] is False and view["default_image"] == "ray-worker"
    [row] = view["pools"]
    assert (row["name"], row["image"], row["choice"]) == ("cpu", "ray-worker", "ray-worker")
    assert row["image_ref"] == "images.canfar.net/astroai/ray-worker:26.12"
    assert [i["value"] for i in view["images"]] == ["ray-worker", "improc", "specproc"]


def test_chosen_image_is_saved_with_the_pools_and_start_reuses_it(ray_home: Any) -> None:
    from canfar_workload.cluster_config import load_cluster_config

    result = cluster.set_worker_image("improc")
    assert result["changed"] == ["cpu"] and result["pools"] == ["cpu"]
    assert result["image_ref"] == "images.canfar.net/astroai/improc:26.12"
    config = load_cluster_config()
    assert config is not None and config.pools["cpu"].image == "improc"
    # What `cluster start` (Studio's Start: no pool arguments) builds from it.
    again = wl._requested_config(
        previous=config,
        name=None,
        mode=None,
        pools=None,
        pools_file=None,
        legacy={k: None for k in ("min_workers", "max_workers", "cores", "ram", "gpus")},
        idle_timeout_minutes=None,
        autoscaler_version=None,
        gcs_reconnect_timeout_s=None,
    )
    assert again.pools["cpu"].image == "improc"
    assert wl.config_changes(config, again) == ([], [])
    view = cluster.pools()
    assert view["configured"] and view["pools"][0]["choice"] == "improc"
    assert cluster.set_worker_image("improc")["changed"] == []


def test_custom_image_and_one_pool(ray_home: Any) -> None:
    from canfar_workload.cluster_config import ClusterConfig, save_cluster_config
    from canfar_workload.pools import parse_pool_spec

    save_cluster_config(
        ClusterConfig(pools={"cpu": parse_pool_spec("cpu"), "cpu-io": parse_pool_spec("cpu-io")})
    )
    ref = "images.canfar.net/myproj/ray-mine:1.2"
    result = cluster.set_worker_image(ref, "cpu")
    assert result["pools"] == ["cpu"] and result["image_ref"] == ref
    rows = {r["name"]: r for r in cluster.pools()["pools"]}
    assert rows["cpu"]["choice"] == "custom" and rows["cpu"]["image"] == ref
    assert rows["cpu-io"]["image"] == "improc"
    with pytest.raises(LabError, match="no pool 'gpu'"):
        cluster.set_worker_image("improc", "gpu")


@pytest.mark.parametrize("junk", ["", "a b", "$HOME/img:1", "img;reboot", "UPPER/case:1"])
def test_junk_image_is_refused_and_nothing_written(ray_home: Any, junk: str) -> None:
    from canfar_workload.cluster_config import load_cluster_config

    with pytest.raises(LabError):
        cluster.set_worker_image(junk)
    assert load_cluster_config() is None


def test_retired_image_name_is_read_as_improc(ray_home: Any) -> None:
    result = cluster.set_worker_image("ray-worker-improc")
    assert result["image"] == "improc"
    assert result["notes"] and "retired" in result["notes"][0]


def test_no_config_with_an_older_manager_running_is_refused(
    ray_home: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its manager reads no cluster.json; writing one would hide that from Start."""
    from canfar_workload.cluster_config import load_cluster_config

    monkeypatch.setattr(cluster, "_older_manager_running", lambda: True)
    with pytest.raises(LabError, match="older canfar-lab"):
        cluster.set_worker_image("improc")
    assert load_cluster_config() is None


def test_live_pools_carry_the_block_reason(ray_home: Any) -> None:
    import json

    from canfar_workload.cluster_config import load_cluster_config

    cluster.set_worker_image("specproc")
    config = load_cluster_config()
    assert config is not None
    blocked = "images.canfar.net/astroai/specproc:26.12 cannot be a Ray worker: ..."
    config.status_path.write_text(
        json.dumps({"pools": {"cpu": {"running": 0, "pending": 0, "blocked": blocked}}})
    )
    assert cluster.pools(live=True)["pools"][0]["blocked"] == blocked
    assert "blocked" not in cluster.pools(live=False)["pools"][0]  # stale when not running

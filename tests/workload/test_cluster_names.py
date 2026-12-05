"""Cluster names cannot overlap another cluster's worker-session prefix."""

from __future__ import annotations

import pytest

from canfar_workload.autoscaler import autoscaler_worker_name, autoscaler_worker_prefix
from canfar_workload.cluster_config import ClusterConfig


@pytest.mark.parametrize("name", ["c1-big", "my-cluster", "-a", "A", "1a", "a" * 21])
def test_cluster_names_reject_hyphens_and_bad_forms(name: str) -> None:
    with pytest.raises(ValueError, match="cluster name"):
        ClusterConfig(name=name).validate()


def test_a_cluster_prefix_never_matches_another_clusters_workers() -> None:
    ClusterConfig(name="c1").validate()
    ClusterConfig(name="c1big").validate()
    other = autoscaler_worker_name("c1big", "cpu", 0, ms=1764710000000)
    assert not other.startswith(autoscaler_worker_prefix("c1"))

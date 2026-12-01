"""CanfarOps session-catalog helpers."""

from __future__ import annotations

from unittest.mock import MagicMock

from canfar_workload.canfar_ops import CanfarOps


def test_list_headless_sessions_uses_own_catalog_not_view_all() -> None:
    """view=all strips id/name; hard-cap requires the caller\'s own catalog."""
    ops = CanfarOps.__new__(CanfarOps)
    sess = MagicMock()
    sess.fetch.return_value = [
        {"id": "a", "name": "ray-as-c1-1", "status": "Running"},
        {"id": "b", "name": "other", "status": "Running"},
    ]
    ops._fresh_session = MagicMock(return_value=sess)
    rows = ops.list_headless_sessions(name_prefix="ray-as-")
    assert [r["id"] for r in rows] == ["a"]
    assert sess.fetch.call_args.kwargs == {"kind": "headless"}


def test_list_headless_sessions_cluster_prefix_is_boundary() -> None:
    """``ray-as-c1`` must not match ``ray-as-c10-…``."""
    ops = CanfarOps.__new__(CanfarOps)
    sess = MagicMock()
    sess.fetch.return_value = [
        {"id": "a", "name": "ray-as-c1-111", "status": "Running"},
        {"id": "b", "name": "ray-as-c10-222", "status": "Running"},
        {"id": "c", "name": "ray-as-c1", "status": "Running"},
    ]
    ops._fresh_session = MagicMock(return_value=sess)
    rows = ops.list_headless_sessions(name_prefix="ray-as-c1")
    assert [r["id"] for r in rows] == ["a", "c"]


def test_list_sessions_uses_own_catalog() -> None:
    ops = CanfarOps.__new__(CanfarOps)
    sess = MagicMock()
    sess.fetch.return_value = [{"id": "m", "name": "raymgr", "status": "Running"}]
    ops._fresh_session = MagicMock(return_value=sess)
    assert ops.list_sessions()[0]["id"] == "m"
    assert sess.fetch.call_args.kwargs == {}


def test_registry_host_matches_canfar_client() -> None:
    from canfar_workload.canfar_ops import registry_host

    assert registry_host("images.canfar.net/astroai/ray:1") == "images.canfar.net"
    assert registry_host("Harbor.Example.org:8443/p/i") == "harbor.example.org:8443"
    assert registry_host("localhost/p/i") == "localhost"
    assert registry_host("astroai/ray:1") == "images.canfar.net"
    assert registry_host("ray") == "images.canfar.net"


def test_create_headless_sends_registry_auth_as_private_launch(monkeypatch) -> None:
    """canfar>=1.6 drops ``Configuration.registry`` and sends registry auth only
    for ``private=True``; workers must still get the Harbor credential."""
    from canfar.models.registry import RegistryCredential
    from pydantic import SecretStr

    monkeypatch.delenv("CANFAR_REGISTRY__USERNAME", raising=False)
    monkeypatch.delenv("CANFAR_REGISTRY__SECRET", raising=False)
    cred = RegistryCredential(username="u", secret=SecretStr("s3cret"))
    ops = CanfarOps.__new__(CanfarOps)
    sess = MagicMock()
    sess.config.registry_credential.side_effect = lambda host: (
        cred if host == "images.canfar.net" else None
    )
    sess.create.return_value = ["sid-1"]
    ops._fresh_session = MagicMock(return_value=sess)
    launches = ops.create_headless(
        name="w", image="images.canfar.net/astroai/ray:1", env={"A": "1"}
    )
    assert launches[0].session_id == "sid-1"
    kwargs = sess.create.call_args.kwargs
    assert kwargs["private"] is True
    assert kwargs["env"] == {
        "CANFAR_REGISTRY__USERNAME": "u",
        "CANFAR_REGISTRY__SECRET": "s3cret",
        "A": "1",
    }


def test_registry_credential_falls_back_to_env(monkeypatch, tmp_path) -> None:
    """Real canfar Configuration: ``CANFAR_REGISTRY__*`` env is honoured."""
    import canfar.models.config as cfg

    from canfar_workload.canfar_ops import _registry_credential

    monkeypatch.setattr(cfg, "CONFIG_PATH", tmp_path / "config.yaml", raising=False)
    monkeypatch.setenv("CANFAR_REGISTRY__USERNAME", "envuser")
    monkeypatch.setenv("CANFAR_REGISTRY__SECRET", "envsecret")
    sess = MagicMock()
    sess.config = cfg.Configuration()
    cred = _registry_credential(sess, "images.canfar.net/astroai/ray:1")
    assert cred is not None and cred.username == "envuser"


def test_auth_status_uses_current_canfar_api(monkeypatch, tmp_path) -> None:
    """canfar>=1.5: no ``Configuration.get_credential``, no ``fetch(view=...)``."""
    import canfar.models.config as cfg

    from canfar_workload import canfar_ops

    monkeypatch.setattr(cfg, "CONFIG_PATH", tmp_path / "config.yaml", raising=False)
    monkeypatch.setattr(canfar_ops, "Configuration", cfg.Configuration)
    ops = CanfarOps.__new__(CanfarOps)
    sess = MagicMock()
    sess.fetch.return_value = []
    ops._fresh_session = MagicMock(return_value=sess)
    status = ops.auth_status()
    assert status.authenticated is True, status.message
    assert sess.fetch.call_args.kwargs == {}


def test_auth_status_reports_unreadable_config(monkeypatch) -> None:
    from canfar_workload import canfar_ops

    def _boom():
        raise ValueError("config v9 is newer than this client")

    monkeypatch.setattr(canfar_ops, "Configuration", _boom)
    status = CanfarOps().auth_status()
    assert status.authenticated is False
    assert "newer" in (status.message or "")

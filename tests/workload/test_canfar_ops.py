"""CanfarOps session-catalog helpers."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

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


class _HTTPErr(Exception):
    def __init__(self, status: int, text: str) -> None:
        super().__init__(f"HTTP {status}")
        self.response = MagicMock(status_code=status, text=text)


class _ReqErr(Exception):
    def __init__(self, errors, results=None) -> None:  # noqa: ANN001
        super().__init__("create failed")
        self.errors = errors
        self.results = results or []


def _ops_with(sess) -> CanfarOps:  # noqa: ANN001
    ops = CanfarOps.__new__(CanfarOps)
    ops._fresh_session = MagicMock(return_value=sess)
    return ops


def _cred_session(cred) -> MagicMock:  # noqa: ANN001
    sess = MagicMock()
    sess.config.registry_credential.side_effect = lambda host: cred
    return sess


def test_create_headless_public_first_and_no_secret_in_env(monkeypatch) -> None:
    """P0.4: public launch first; the Harbor secret never goes into worker env."""
    monkeypatch.delenv("CANFAR_REGISTRY__USERNAME", raising=False)
    monkeypatch.delenv("CANFAR_REGISTRY__SECRET", raising=False)
    sess = _cred_session(MagicMock(username="u", secret="s3cret"))
    sess.create.return_value = ["sid-1"]
    ops = _ops_with(sess)
    launches = ops.create_headless(
        name="w", image="images.canfar.net/astroai/ray:1", env={"A": "1"}
    )
    assert launches[0].session_id == "sid-1"
    kwargs = sess.create.call_args.kwargs
    assert kwargs["private"] is False
    assert kwargs["env"] == {"A": "1"}
    assert kwargs["errors"] == "raise"


def test_create_headless_falls_back_to_private_when_credential(monkeypatch) -> None:
    sess = _cred_session(MagicMock(username="u", secret="s3cret"))
    calls = []

    def create(**kw):  # noqa: ANN003
        calls.append(kw)
        if not kw["private"]:
            raise _ReqErr({1: _HTTPErr(400, "image not labelled for headless")})
        return ["sid-p"]

    sess.create.side_effect = create
    ops = _ops_with(sess)
    out = ops.create_headless(name="w", image="images.canfar.net/astroai/ray:1")
    assert [launch.session_id for launch in out] == ["sid-p"]
    assert [c["private"] for c in calls] == [False, True]
    assert all("CANFAR_REGISTRY__SECRET" not in (c["env"] or {}) for c in calls)
    # Remembered: the next launch of that image goes private directly.
    calls.clear()
    ops.create_headless(name="w2", image="images.canfar.net/astroai/ray:1")
    assert [c["private"] for c in calls] == [True]


def test_create_headless_no_credential_reports_skaha_text() -> None:
    from canfar_workload.canfar_ops import LaunchError

    sess = _cred_session(None)
    sess.create.side_effect = _ReqErr({1: _HTTPErr(400, "Illegal group reference")})
    ops = _ops_with(sess)
    try:
        ops.create_headless(name="w", image="images.canfar.net/astroai/ray:1")
    except LaunchError as exc:
        assert "HTTP 400: Illegal group reference" in str(exc)
        assert exc.launches == []
    else:  # pragma: no cover
        raise AssertionError("expected LaunchError")
    assert sess.create.call_count == 1  # no private retry without a credential


def test_create_headless_partial_replicas_kept() -> None:
    from canfar_workload.canfar_ops import LaunchError

    sess = _cred_session(None)
    sess.create.side_effect = _ReqErr({2: _HTTPErr(500, "quota")}, results=["a"])
    ops = _ops_with(sess)
    ops._resolve_names = MagicMock(return_value={})
    try:
        ops.create_headless(name="w", image="i/x:1", replicas=2)
    except LaunchError as exc:
        assert [launch.session_id for launch in exc.launches] == ["a"]
        assert "1 of 2" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected LaunchError")


def test_create_headless_names_replicas() -> None:
    sess = _cred_session(None)
    sess.create.return_value = ["a", "b", "c"]
    launches = _ops_with(sess).create_headless(name="ray-w", image="i/x:1", replicas=3)
    assert [launch.name for launch in launches] == ["ray-w-1", "ray-w-2", "ray-w-3"]
    assert [launch.session_id for launch in launches] == ["a", "b", "c"]


def test_create_headless_empty_create_recovers_by_name() -> None:
    sess = _cred_session(None)
    sess.create.return_value = []
    ops = _ops_with(sess)
    ops._resolve_names = MagicMock(return_value={"ray-w": "recovered"})
    launches = ops.create_headless(name="ray-w", image="i/x:1")
    assert [launch.session_id for launch in launches] == ["recovered"]
    ops._resolve_names.assert_called_once_with(["ray-w"], attempts=6)


def test_create_headless_empty_create_and_no_match_raises() -> None:
    from canfar_workload.canfar_ops import LaunchError

    sess = _cred_session(None)
    sess.create.return_value = []
    ops = _ops_with(sess)
    ops._resolve_names = MagicMock(return_value={})
    try:
        ops.create_headless(name="ray-w", image="i/x:1")
    except LaunchError as exc:
        assert "no session ID" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected LaunchError")


def test_create_headless_flexible_passes_no_cores() -> None:
    sess = _cred_session(None)
    sess.create.return_value = ["x"]
    _ops_with(sess).create_headless(name="w", image="i/x:1")
    kwargs = sess.create.call_args.kwargs
    assert kwargs["cores"] is None and kwargs["ram"] is None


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


def _stub_ops(monkeypatch):  # noqa: ANN001, ANN202
    from canfar_workload import canfar_ops
    from tests.skaha_stub import FakeSkaha

    sk = FakeSkaha()
    monkeypatch.setattr(CanfarOps, "_fresh_session", lambda _self: sk.session())
    monkeypatch.setattr(canfar_ops, "_registry_credential", lambda _s, _i: None)
    monkeypatch.setattr(canfar_ops.time, "sleep", lambda _s: None)
    return sk, CanfarOps()


def test_create_headless_maps_ids_to_their_replica_names(monkeypatch) -> None:
    """A failed first replica must not shift the names of the ones that started."""
    from canfar_workload.canfar_ops import LaunchError
    from tests.skaha_stub import OK

    sk, ops = _stub_ops(monkeypatch)
    sk.plan = [(400, "bad"), OK, OK]
    try:
        ops.create_headless(name="w", image="i/x:1", replicas=3)
    except LaunchError as exc:
        got = {launch.name: launch.session_id for launch in exc.launches}
        assert "1 of 3" in str(exc) and "HTTP 400: bad" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected LaunchError")
    assert got == {r["name"]: sid for sid, r in sk.sessions.items()}
    assert set(got) == {"w-2", "w-3"}


def test_create_headless_timed_out_replica_that_started_is_tracked(monkeypatch) -> None:
    from tests.skaha_stub import OK, TIMEOUT_CREATED

    sk, ops = _stub_ops(monkeypatch)
    sk.plan = [TIMEOUT_CREATED, OK, TIMEOUT_CREATED]
    launches = ops.create_headless(name="w", image="i/x:1", replicas=3)
    assert {launch.name: launch.session_id for launch in launches} == {
        r["name"]: sid for sid, r in sk.sessions.items()
    }
    assert len(launches) == 3


def test_create_headless_timeout_without_session_is_an_error(monkeypatch) -> None:
    from canfar_workload.canfar_ops import LaunchError
    from tests.skaha_stub import OK, TIMEOUT

    sk, ops = _stub_ops(monkeypatch)
    sk.plan = [OK, TIMEOUT]
    try:
        ops.create_headless(name="w", image="i/x:1", replicas=2)
    except LaunchError as exc:
        assert [launch.name for launch in exc.launches] == ["w-1"]
        assert "1 of 2" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected LaunchError")


def test_name_probe_ignores_a_terminating_namesake(monkeypatch) -> None:
    from canfar_workload.canfar_ops import LaunchError
    from tests.skaha_stub import TIMEOUT

    sk, ops = _stub_ops(monkeypatch)
    sk.add("fo-job-u1-a1", status="Terminating")
    sk.plan = [TIMEOUT]
    try:
        ops.create_headless(name="fo-job-u1-a1", image="i/x:1")
    except LaunchError as exc:
        assert exc.launches == []
    else:  # pragma: no cover
        raise AssertionError("expected LaunchError")


@pytest.mark.parametrize(("plan", "refused"), [([(400, "bad")], True), ([(503, "busy")], False)])
def test_launch_error_says_whether_skaha_refused(monkeypatch, plan, refused) -> None:  # noqa: ANN001
    from canfar_workload.canfar_ops import LaunchError

    sk, ops = _stub_ops(monkeypatch)
    sk.plan = list(plan)
    with pytest.raises(LaunchError) as info:
        ops.create_headless(name="w", image="i/x:1")
    assert info.value.refused is refused


def test_create_contributed_reports_skaha_text_without_probing(monkeypatch) -> None:
    """A refused manager launch (e.g. the interactive session limit) says why."""
    sk, ops = _stub_ops(monkeypatch)
    sk.plan = [(400, "session limit reached: 3 interactive sessions")]
    probes: list[str] = []
    monkeypatch.setattr(ops, "_resolve_names", lambda names: probes.extend(names) or {})
    with pytest.raises(RuntimeError, match="session limit reached"):
        ops.create_contributed(name="raymgr", image="i/x:1")
    assert probes == []


def test_create_contributed_timeout_that_created_is_found(monkeypatch) -> None:
    from tests.skaha_stub import TIMEOUT_CREATED

    sk, ops = _stub_ops(monkeypatch)
    sk.plan = [TIMEOUT_CREATED]
    launch = ops.create_contributed(name="raymgr", image="i/x:1")
    assert launch.session_id in sk.sessions


@pytest.mark.parametrize(
    ("status", "text", "has", "lacks"),
    [
        # Skaha refuses an image that is not labelled for the session type.
        (400, "image not found or not labelled: astroai/ray-worker:26.12-ray3", "label", None),
        (
            403,
            "unauthorized to pull images.canfar.net/astroai/ray-worker",
            "canfar registry login images.canfar.net",
            None,
        ),
        (401, "Unauthorized", "canfar login", "Harbor"),
        (400, "Illegal group reference", "'$'", "Harbor"),
        (400, "session limit exceeded: 3", None, "Harbor"),
    ],
)
def test_refused_headless_launch_says_what_to_do(
    status: int, text: str, has: str | None, lacks: str | None
) -> None:
    from canfar_workload.canfar_ops import LaunchError

    sess = _cred_session(None)
    sess.create.side_effect = _ReqErr({1: _HTTPErr(status, text)})
    with pytest.raises(LaunchError) as info:
        _ops_with(sess).create_headless(name="w", image="images.canfar.net/astroai/ray:1")
    message = str(info.value)
    assert f"HTTP {status}" in message  # Skaha's own text stays
    if has:
        assert has in message
    if lacks:
        assert lacks not in message
    if "label" in text:
        assert "`headless` label" in message
        assert "canfar registry login images.canfar.net" in message


def test_refused_contributed_launch_names_the_contributed_label() -> None:
    sess = _cred_session(None)
    sess.create.side_effect = _ReqErr({1: _HTTPErr(400, "image not labelled contributed")})
    with pytest.raises(RuntimeError, match="`contributed` label"):
        _ops_with(sess).create_contributed(name="raymgr", image="images.canfar.net/astroai/m:1")

"""ManagerClient: URLs, auth headers, error mapping and polling against a fake manager."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from canfar_workload import manager_client as mc


class _Manager:
    """A fake ray-manager API behind httpx.MockTransport."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.status_replies: list[Any] = []
        self.ready = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path.endswith("/readyz"):
            return httpx.Response(200 if self.ready else 503)
        if path.endswith("/api/v1/status"):
            reply = self.status_replies.pop(0) if self.status_replies else {"cluster": {}}
            if isinstance(reply, Exception):
                raise reply
            if isinstance(reply, int):
                return httpx.Response(reply, json={"detail": "boom"})
            return httpx.Response(200, json=reply)
        if path.startswith("/api/v1/workers/") and request.method == "DELETE":
            return httpx.Response(200, json={"destroyed": path.rsplit("/", 1)[-1]})
        body = json.loads(request.content or b"{}")
        return httpx.Response(
            200,
            json={
                "path": path,
                "query": request.url.query.decode()
                if isinstance(request.url.query, bytes)
                else str(request.url.query),
                **body,
            },
        )


@pytest.fixture
def manager(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Manager:
    fake = _Manager()
    seen: dict[str, Any] = {}
    real_client = httpx.Client

    def client(**kwargs: Any) -> httpx.Client:
        seen.update(kwargs)
        kwargs.pop("cert", None)
        return real_client(transport=httpx.MockTransport(fake.handler), **kwargs)

    monkeypatch.setattr(mc.httpx, "Client", client)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CANFAR_TOKEN", raising=False)
    monkeypatch.delenv("CANFAR_CLIENT_CERT", raising=False)
    monkeypatch.delenv("CANFAR_CLIENT_KEY", raising=False)
    fake.seen = seen  # type: ignore[attr-defined]
    return fake


def test_status_joins_base_url_and_sends_bearer(
    manager: _Manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CANFAR_TOKEN", "tok123")
    manager.status_replies.append({"cluster": {"phase": "Running"}})
    data = mc.ManagerClient("https://ws.example/session/contrib/abc/").status()
    assert data == {"cluster": {"phase": "Running"}}
    req = manager.requests[-1]
    assert str(req.url) == "https://ws.example/session/contrib/abc/api/v1/status"
    assert req.headers["Authorization"] == "Bearer tok123"


def test_no_token_sends_no_authorization(manager: _Manager) -> None:
    mc.ManagerClient("http://127.0.0.1:5000").status()
    assert "Authorization" not in manager.requests[-1].headers


def test_http_errors_raise_for_actions_but_not_probes(manager: _Manager) -> None:
    manager.status_replies.append(500)
    client = mc.ManagerClient("http://m")
    with pytest.raises(httpx.HTTPStatusError):
        client.status()
    manager.ready = False
    assert client.readyz() is False
    manager.ready = True
    assert client.readyz() is True


def test_probes_swallow_connection_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    real_client = httpx.Client
    monkeypatch.setattr(
        mc.httpx,
        "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(refuse), timeout=kw["timeout"]),
    )
    client = mc.ManagerClient("http://m")
    assert client.readyz() is False
    assert client.healthz() is False
    with pytest.raises(httpx.ConnectError):
        client.status()


def test_create_cluster_posts_the_request_body(manager: _Manager) -> None:
    out = mc.ManagerClient("http://m").create_cluster(
        name="c1", worker_count=3, cores=2, ram_gb=8, min_joined=2, async_mode=True
    )
    assert out["path"] == "/api/v1/cluster/create"
    assert out["query"] == "async=1"
    assert (out["worker_count"], out["cores"], out["ram_gb"], out["min_joined"]) == (3, 2, 8, 2)
    assert out["partial_policy"] == "accept_partial"
    sync = mc.ManagerClient("http://m").create_cluster(async_mode=False)
    assert sync["query"] == ""


def test_lifecycle_endpoints(manager: _Manager) -> None:
    client = mc.ManagerClient("http://m")
    assert client.stop_cluster()["path"] == "/api/v1/cluster/stop"
    assert client.reconcile()["path"] == "/api/v1/cluster/reconcile"
    assert client.clean_orphans()["path"] == "/api/v1/cluster/clean-orphans"
    assert client.destroy_all_workers()["path"] == "/api/v1/workers/destroy-all"
    assert client.destroy_worker("s-9") == {"destroyed": "s-9"}
    assert client.preflight(async_mode=False)["query"] == ""
    assert client.launch_worker(cores=4)["cores"] == 4
    assert [r.method for r in manager.requests[-3:]] == ["DELETE", "POST", "POST"]


def test_wait_operation_retries_errors_until_idle(manager: _Manager) -> None:
    req = httpx.Request("GET", "http://m")
    manager.status_replies = [
        httpx.ConnectError("blip", request=req),
        {"operation": {"running": True}},
        {"operation": {"running": False}, "cluster": {"phase": "Running"}},
    ]
    out = mc.ManagerClient("http://m").wait_operation(timeout_seconds=10, poll_seconds=0)
    assert out["cluster"]["phase"] == "Running"
    assert manager.status_replies == []


def test_wait_ready_gives_up(manager: _Manager) -> None:
    manager.ready = False
    assert mc.ManagerClient("http://m").wait_ready(timeout_seconds=0, poll_seconds=0) is False
    manager.ready = True
    assert mc.ManagerClient("http://m").wait_ready(timeout_seconds=5, poll_seconds=0) is True


def test_client_cert_discovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CANFAR_CLIENT_CERT", raising=False)
    monkeypatch.delenv("CANFAR_CLIENT_KEY", raising=False)
    assert mc._client_cert() is None
    pem = tmp_path / ".ssl" / "cadcproxy.pem"
    pem.parent.mkdir()
    pem.write_text("cert", encoding="utf-8")
    assert mc._client_cert() == str(pem)
    monkeypatch.setenv("CANFAR_CLIENT_CERT", "/x/cert.pem")
    monkeypatch.setenv("CANFAR_CLIENT_KEY", "/x/key.pem")
    assert mc._client_cert() == ("/x/cert.pem", "/x/key.pem")


def _respond(monkeypatch: pytest.MonkeyPatch, status: int, **kw: Any) -> None:
    import httpx

    from canfar_workload.manager_client import ManagerClient

    def fake(self, method: str, path: str, **_: Any) -> httpx.Response:
        return httpx.Response(status, request=httpx.Request(method, self.base_url + path), **kw)

    monkeypatch.setattr(ManagerClient, "_request", fake)


def test_manager_refusing_the_ray_token_is_an_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_workload.manager_client import ManagerClient
    from canfar_workload.ray_auth import RayAuthError

    monkeypatch.setenv("RAY_AUTH_TOKEN", "stale-token")
    body = {"detail": "authentication required: send the cluster's Ray token as ..."}
    _respond(monkeypatch, 401, json=body)
    with pytest.raises(RayAuthError, match="refused your Ray token") as info:
        ManagerClient("http://10.0.0.5:5000").status()
    assert "auth_token" in str(info.value)


def test_platform_refusal_says_canfar_login(monkeypatch: pytest.MonkeyPatch) -> None:
    from canfar_workload.manager_client import ManagerClient
    from canfar_workload.ray_auth import RayAuthError

    _respond(monkeypatch, 403, text="<html>Forbidden</html>")
    with pytest.raises(RayAuthError, match="canfar login"):
        ManagerClient("https://ws-uv.canfar.net/session/contrib/abc").status()

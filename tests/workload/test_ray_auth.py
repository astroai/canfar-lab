"""Ray token auth: token file, headers, worker env, Jobs client."""

from __future__ import annotations

import stat
from pathlib import Path
from typing import Any

import pytest

from canfar_workload import ray_auth
from canfar_workload.executor import make_jobs_client


@pytest.fixture()
def token_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / ".ray").mkdir(parents=True)
    path = home / ".ray" / "auth_token"
    path.write_text("tok123\n", encoding="utf-8")
    path.chmod(0o604)
    monkeypatch.setenv("HOME", str(home))
    for var in ("RAY_AUTH_TOKEN", "RAY_AUTH_TOKEN_PATH", "CANFAR_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    return path


def test_token_read_from_default_path(token_file: Path) -> None:
    assert ray_auth.default_token_path() == token_file
    assert ray_auth.read_ray_token() == "tok123"


def test_env_token_wins(token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAY_AUTH_TOKEN", "fromenv")
    assert ray_auth.read_ray_token() == "fromenv"


def test_secure_token_file_fixes_0604(token_file: Path) -> None:
    assert ray_auth.token_file_mode() == 0o604
    assert ray_auth.secure_token_file() is True
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700


def test_secure_token_file_missing(tmp_path: Path) -> None:
    assert ray_auth.secure_token_file(tmp_path / "none") is False


def test_headers_plain(token_file: Path) -> None:
    assert ray_auth.ray_auth_headers() == {
        "X-Ray-Authorization": "Bearer tok123",
        "Authorization": "Bearer tok123",
    }


def test_headers_keep_canfar_token_in_authorization(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CANFAR_TOKEN", "platform")
    assert ray_auth.ray_auth_headers() == {
        "Authorization": "Bearer platform",
        "X-Ray-Authorization": "Bearer tok123",
    }


def test_headers_without_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("RAY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("RAY_AUTH_TOKEN_PATH", raising=False)
    monkeypatch.delenv("CANFAR_TOKEN", raising=False)
    assert ray_auth.ray_auth_headers() == {}


def test_worker_auth_env_has_path_not_value(token_file: Path) -> None:
    env = ray_auth.worker_auth_env()
    assert env == {"RAY_AUTH_MODE": "token", "RAY_AUTH_TOKEN_PATH": str(token_file)}
    assert "tok123" not in "".join(env.values())


@pytest.mark.parametrize(
    ("header", "expected", "ok"),
    [
        ("Bearer abc", "abc", True),
        ("bearer abc", "abc", True),
        ("abc", "abc", True),
        ("Bearer abd", "abc", False),
        ("", "abc", False),
        ("Bearer abc", None, False),
    ],
)
def test_bearer_matches(header: str, expected: str | None, ok: bool) -> None:
    assert ray_auth.bearer_matches(header, expected) is ok


class _FakeJobClient:
    def __init__(self, address: str, headers: dict[str, str] | None = None) -> None:
        self.address = address
        self.headers = headers
        self.calls: list[dict[str, Any]] = []

    def _do_request(self, method: str, endpoint: str, **kwargs: Any) -> Any:
        self.calls.append({"method": method, "endpoint": endpoint, **kwargs})
        return "ok"


def test_jobs_client_sends_bearer_and_cert(
    token_file: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cert = tmp_path / "proxy.pem"
    cert.write_text("pem", encoding="utf-8")
    monkeypatch.setenv("CANFAR_CLIENT_CERT", str(cert))
    client = make_jobs_client("https://ws.example/session/contrib/x/dashboard", cls=_FakeJobClient)
    assert client.headers["Authorization"] == "Bearer tok123"
    client._do_request("GET", "/api/jobs/")
    assert client.calls[0]["cert"] == str(cert)


def test_jobs_client_local_has_no_cert(token_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CANFAR_CLIENT_CERT", "/nonexistent.pem")
    client = make_jobs_client("http://127.0.0.1:8265", cls=_FakeJobClient)
    client._do_request("GET", "/api/jobs/")
    assert "cert" not in client.calls[0]
    assert client.headers["X-Ray-Authorization"] == "Bearer tok123"


def test_plain_http_targets_get_the_ray_token_not_the_platform_token(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ray's dashboard reads Authorization first: a CANFAR token there is a 403.

    Plain HTTP is the head itself or a headless manager's pod IP; the platform
    token must not go there (in clear text, and Ray would reject it).
    """
    monkeypatch.setenv("CANFAR_TOKEN", "platform")
    expected = {"Authorization": "Bearer tok123", "X-Ray-Authorization": "Bearer tok123"}
    assert ray_auth.ray_auth_headers(url="http://10.0.0.5:8265") == expected
    assert ray_auth.ray_auth_headers(url="https://ws-uv.canfar.net/session/contrib/x") == {
        "Authorization": "Bearer platform",
        "X-Ray-Authorization": "Bearer tok123",
    }


def test_jobs_client_on_http_sends_the_ray_token(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from canfar_workload.executor import make_jobs_client

    monkeypatch.setenv("CANFAR_TOKEN", "platform")
    seen: dict[str, object] = {}

    class Base:
        def __init__(self, address: str, headers: dict[str, str]) -> None:
            seen["headers"] = headers

    make_jobs_client("http://10.0.0.5:8265", cls=Base)
    assert seen["headers"] == {
        "Authorization": "Bearer tok123",
        "X-Ray-Authorization": "Bearer tok123",
    }


def test_manager_client_on_http_sends_the_ray_token(
    token_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from canfar_workload.manager_client import ManagerClient

    monkeypatch.setenv("CANFAR_TOKEN", "platform")
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    real_client = httpx.Client

    def client(**kw):  # noqa: ANN003, ANN202
        return real_client(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(httpx, "Client", client)
    ManagerClient("http://10.0.0.5:5000").status()
    ManagerClient("https://ws-uv.canfar.net/session/contrib/abc").status()
    assert sent[0].headers["authorization"] == "Bearer tok123"
    assert sent[1].headers["authorization"] == "Bearer platform"
    assert sent[1].headers["x-ray-authorization"] == "Bearer tok123"

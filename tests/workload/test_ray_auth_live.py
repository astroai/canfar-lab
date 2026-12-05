"""Token auth against a real token-mode Ray head (skipped without Ray).

Starts ``ray start --head`` with ``RAY_AUTH_MODE=token`` on free local ports
and checks every client path canfar-lab uses: the Jobs client
(:func:`make_jobs_client`) and the dashboard State API
(:func:`ray_cluster.list_ray_nodes`), with the right, a wrong and no token,
and with a CANFAR platform token in the environment.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("ray")
pytest.importorskip("ray.dashboard")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def head() -> Iterator[tuple[str, Path]]:
    ray_bin = Path(sys.executable).with_name("ray")
    if not ray_bin.exists():
        pytest.skip("ray CLI not next to this interpreter")
    # AF_UNIX socket paths must stay under 107 bytes.
    tmp = Path(tempfile.mkdtemp(prefix="rt", dir="/tmp"))
    token = tmp / "auth_token"
    token.write_text(secrets.token_hex(32) + "\n")
    token.chmod(0o600)
    port = _free_port()
    env = {
        **os.environ,
        "RAY_AUTH_MODE": "token",
        "RAY_AUTH_TOKEN_PATH": str(token),
        "HOME": str(tmp),
    }
    env.pop("RAY_AUTH_TOKEN", None)
    start = [
        str(ray_bin),
        "start",
        "--head",
        "--block",
        f"--port={_free_port()}",
        f"--dashboard-port={port}",
        "--dashboard-host=127.0.0.1",
        "--num-cpus=1",
        f"--temp-dir={tmp / 'ray'}",
        "--disable-usage-stats",
    ]
    # --block in its own process group: tear down only this head, never
    # `ray stop` (which stops every Ray on the machine).
    proc = subprocess.Popen(  # noqa: S603
        start,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    url = f"http://127.0.0.1:{port}"
    try:
        if not _wait_up(url, proc):
            pytest.skip("ray head did not come up")
        yield url, token
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        shutil.rmtree(tmp, ignore_errors=True)


def _wait_up(url: str, proc: subprocess.Popen) -> bool:
    import httpx

    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and proc.poll() is None:
        with contextlib.suppress(httpx.HTTPError):
            if httpx.get(f"{url}/api/gcs_healthz", timeout=2).status_code == 200:
                return True
        time.sleep(0.5)
    return False


@pytest.fixture()
def client_env(head: tuple[str, Path], monkeypatch: pytest.MonkeyPatch) -> tuple[str, Path]:
    url, token = head
    for var in ("RAY_AUTH_TOKEN", "CANFAR_TOKEN", "RAY_AUTH_MODE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("RAY_AUTH_TOKEN_PATH", str(token))
    monkeypatch.setenv("RAY_DASHBOARD_LOCAL_URL", url)
    return url, token


def _jobs(url: str) -> list:
    from canfar_workload.executor import make_jobs_client

    return list(make_jobs_client(url).list_jobs())


@pytest.mark.parametrize("canfar_token", [None, "platform-token"])
def test_right_token_works_on_every_client(
    client_env: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, canfar_token: str | None
) -> None:
    from canfar_workload import ray_cluster

    url, _ = client_env
    if canfar_token:
        monkeypatch.setenv("CANFAR_TOKEN", canfar_token)
    assert isinstance(_jobs(url), list)
    deadline = time.monotonic() + 60  # the head registers shortly after GCS is up
    while not ray_cluster.list_ray_nodes() and time.monotonic() < deadline:
        time.sleep(0.5)
    assert len(ray_cluster.list_ray_nodes()) == 1


@pytest.mark.parametrize("token", ["wrong", None])
def test_wrong_or_missing_token_is_refused(
    client_env: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    from canfar_workload import ray_cluster

    url, _ = client_env
    if token:
        monkeypatch.setenv("RAY_AUTH_TOKEN", token)
    else:
        monkeypatch.setenv("RAY_AUTH_TOKEN_PATH", "/nonexistent/auth_token")
    with pytest.raises(Exception, match="(?i)auth"):
        _jobs(url)
    assert ray_cluster.list_ray_nodes() == []


@pytest.mark.parametrize("token", ["wrong", None])
def test_wrong_token_is_an_auth_error_not_an_unreachable_cluster(
    client_env: tuple[str, Path], monkeypatch: pytest.MonkeyPatch, token: str | None
) -> None:
    """`canfar lab run`/`jobs` and the node count must say "token", not "cannot reach"."""
    from canfar_workload import ray_cluster
    from canfar_workload.executor import RayExecutor
    from canfar_workload.ray_auth import RayAuthError

    url, _ = client_env
    if token:
        monkeypatch.setenv("RAY_AUTH_TOKEN", token)
    else:
        monkeypatch.setenv("RAY_AUTH_TOKEN_PATH", "/nonexistent/auth_token")
    with pytest.raises(RayAuthError, match="Ray token") as info:
        RayExecutor(address=url)
    assert "Cannot reach" not in str(info.value)
    # A wrong token was refused; a missing one was never sent (Ray >= 2.61
    # refuses to build the client): the message says which.
    expected = "refused your Ray token" if token else "has no Ray token"
    assert expected in str(info.value), str(info.value)
    # The manager's node count: no silent "0 nodes" for a token mismatch.
    assert ray_cluster.list_ray_nodes() == []
    assert "token" in (ray_cluster.nodes_error() or "")
    with pytest.raises(RayAuthError):
        ray_cluster.list_ray_nodes(strict=True)


def test_nodes_error_clears_once_the_token_is_right(client_env: tuple[str, Path]) -> None:
    from canfar_workload import ray_cluster

    ray_cluster.list_ray_nodes()
    assert ray_cluster.nodes_error() is None

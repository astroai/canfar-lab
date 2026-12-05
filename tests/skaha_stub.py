"""A Skaha stub at the HTTP-client level (``canfar.sessions.Session``).

Drives the real :class:`canfar_workload.canfar_ops.CanfarOps` so scenario tests
cover the whole chain: Ray autoscaler → provider → PoolScaler → CanfarOps →
canfar ``Session`` semantics (per-replica requests, ``errors="raise"`` with
partial ``results``, HTTP 4xx/5xx and timeouts).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx2
from canfar.exceptions.session import SessionRequestError

# Per-replica create behaviours.
OK = "ok"
TIMEOUT = "timeout"  # the request times out; Skaha never created it
TIMEOUT_CREATED = "timeout-created"  # the request times out after Skaha created it


def http_error(status: int, body: str) -> httpx2.HTTPStatusError:
    request = httpx2.Request("POST", "https://ws-uv.canfar.net/skaha/v1/session")
    response = httpx2.Response(status, text=body, request=request)
    return httpx2.HTTPStatusError(f"{status}", request=request, response=response)


class FakeSkaha:
    """Session catalog + a queue of per-replica create behaviours."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self.clock = clock
        self.sessions: dict[str, dict[str, Any]] = {}
        self.plan: list[Any] = []
        self.creates: list[dict[str, Any]] = []
        self.destroyed: list[str] = []
        self.logs: dict[str, str] = {}
        self.list_fails = False
        # Next N destroy calls fail (Skaha 5xx): the session stays.
        self.destroy_fails = 0
        self._n = 0

    # -- test helpers ---------------------------------------------------------------

    def set_status(self, sid: str, status: str, **extra: Any) -> None:
        self.sessions[sid]["status"] = status
        self.sessions[sid].update(extra)

    def age(self, sid: str, seconds: float) -> None:
        self.sessions[sid]["startTime"] = self.clock() - seconds

    def live(self, prefix: str = "") -> list[dict[str, Any]]:
        return [
            r
            for r in self.sessions.values()
            if r["name"].startswith(prefix)
            and r["status"] not in {"Failed", "Succeeded", "Completed", "Terminating"}
        ]

    def add(self, name: str, status: str = "Pending", **extra: Any) -> str:
        self._n += 1
        sid = f"sk{self._n:04d}"
        self.sessions[sid] = {
            "id": sid,
            "name": name,
            "status": status,
            "type": "headless",
            "startTime": self.clock(),
            **extra,
        }
        return sid

    def session(self) -> FakeSession:
        return FakeSession(self)


class FakeSession:
    config = None

    def __init__(self, skaha: FakeSkaha) -> None:
        self.sk = skaha

    def create(self, **kw: Any) -> list[str]:
        sk = self.sk
        replicas = int(kw.pop("replicas", 1))
        errors = kw.pop("errors", "ignore")
        sk.creates.append({**kw, "replicas": replicas})
        results: list[str] = []
        failures: dict[int, Exception] = {}
        for replica in range(1, replicas + 1):
            name = kw["name"] if replicas == 1 else f"{kw['name']}-{replica}"
            behaviour = sk.plan.pop(0) if sk.plan else OK
            if behaviour in (OK, TIMEOUT_CREATED):
                sid = sk.add(name, env=dict(kw.get("env") or {}), image=kw.get("image"))
                if behaviour == OK:
                    results.append(sid)
                else:
                    failures[replica] = httpx2.ReadTimeout("timed out")
            elif behaviour == TIMEOUT:
                failures[replica] = httpx2.ReadTimeout("timed out")
            elif isinstance(behaviour, tuple):
                failures[replica] = http_error(*behaviour)
            else:
                raise AssertionError(behaviour)
        if failures and errors == "raise":
            raise SessionRequestError("create", results, failures)
        return results

    def fetch(self, kind: str | None = None, **_: Any) -> list[dict[str, Any]]:
        if self.sk.list_fails:
            raise http_error(503, "skaha unavailable")
        rows = [dict(r) for r in self.sk.sessions.values()]
        return [r for r in rows if kind is None or r.get("type") == kind]

    def destroy(self, sid: str) -> dict[str, bool]:
        if self.sk.destroy_fails:
            self.sk.destroy_fails -= 1
            raise http_error(503, "skaha unavailable")
        self.sk.destroyed.append(sid)
        found = self.sk.sessions.pop(sid, None) is not None
        return {sid: found}

    def logs(self, sid: str) -> dict[str, str]:
        return {sid: self.sk.logs.get(sid, "")}

    def info(self, sid: str) -> list[dict[str, Any]]:
        row = self.sk.sessions.get(sid)
        return [dict(row)] if row else []

"""Ray autoscaler node provider backed by CANFAR headless sessions.

Ray's own autoscaler (started on the head with ``--autoscaling-config``) asks
this provider for workers; workers are Skaha headless sessions named
``ray-as-<cluster>-<pool>-s<shape>-<ms>[-<replica>]`` and node IDs are Skaha
session IDs.

Design (see the review, items F5, F6, F7, F11, F13):

* :class:`CanfarNodeProvider` is a Ray ``BatchingNodeProvider``: one Skaha
  listing per autoscaler update (Skaha answers in ~1.5 s; the old provider
  listed several times per update), and one ``replicas=N`` create per pool.
* Node types are the user's pools (:mod:`canfar_workload.pools`), read from
  ``cluster.json`` on every update, so pool edits apply without a restart.
* Pending budgets: a pool has at most ``max_pending`` sessions Pending; a
  session Pending longer than its shape's ``pending_minutes`` is deleted and
  the pool falls back to its next launch shape (fixed → flexible by default).
* Launch failures carry Skaha's error text into ``autoscaler-status.json``
  (shown by the manager and ``canfar lab cluster status``); repeated failures
  back off exponentially and move to the next shape.
* Failed/finished ``ray-as-*`` sessions are deleted (after keeping their error)
  so they do not pile up in ``canfar ps``.
* Workers run :data:`~canfar_workload.pools.WORKER_ENTRYPOINT` as their
  command, so any Ray-ready image works whatever its ENTRYPOINT. A worker that
  says its image cannot be a Ray worker (no start script, wrong or no Ray)
  *blocks* its pool: no more launches until the pool's image or the cluster
  config changes, and the reason is in the status (no silent retries).
* Registry: a public launch first, the Harbor credential only as a fallback
  (:meth:`CanfarOps.create_headless`); the credential never enters worker env.

Ray autoscaler v2 (``autoscaler_version: 2``) wraps this provider in Ray's
``NodeProviderAdapter``, which never calls ``post_process``; in that mode
``create_node``/``terminate_nodes`` act immediately and workers report
``RAY_CLOUD_INSTANCE_ID=<session id>`` so v2 can match instances to nodes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from canfar_workload.canfar_ops import CanfarOps, LaunchError, row_failure_detail
from canfar_workload.cluster_config import ClusterConfig, expand_image
from canfar_workload.pools import (
    WORKER_ENTRYPOINT,
    LaunchShape,
    NodePool,
    pool_resource_name,
    ray_memory_split,
)
from canfar_workload.ray_cluster import parse_worker_ip_from_logs
from canfar_workload.settings import manager_pod_ip

logger = logging.getLogger(__name__)

# Keep the module importable without Ray (unit tests, laptops); record why so
# constructing the provider names the real cause. Only ImportError is caught:
# a genuine bug inside Ray's import chain must fail loudly.
_RAY_IMPORT_ERROR: ImportError | None = None
try:  # pragma: no cover - exercised in images where ray is installed
    from ray.autoscaler.batching_node_provider import (
        BatchingNodeProvider as _BatchingBase,
    )
    from ray.autoscaler.batching_node_provider import NodeData
except ImportError as exc:
    _BatchingBase = object  # type: ignore[assignment,misc]
    _RAY_IMPORT_ERROR = exc

    @dataclass
    class NodeData:  # type: ignore[no-redef]
        kind: str
        type: str
        ip: str | None
        status: str
        replica_index: str | None = None


TERMINAL_STATUSES = frozenset({"Failed", "Error", "Succeeded", "Completed", "Terminating"})
FAILED_STATUSES = frozenset({"Failed", "Error"})
HEAD_NODE_ID = "ray-head"
HEAD_TYPE = "ray.head.default"
STATUS_UP_TO_DATE = "up-to-date"
TAG_RAY_NODE_KIND = "ray-node-type"
TAG_RAY_USER_NODE_TYPE = "ray-user-node-type"
TAG_RAY_NODE_STATUS = "ray-node-status"
TAG_RAY_NODE_NAME = "ray-node-name"
TAG_RAY_LAUNCH_REQUEST = "ray-launch-request"
NODE_KIND_HEAD = "head"
NODE_KIND_WORKER = "worker"
WORKER_PREFIX = "ray-as-"
_EVENTS_KEPT = 60
_ERRORS_KEPT = 20
_LEVEL_HOLD_S = 30 * 60
_BACKOFF_BASE_S = 20
_BACKOFF_MAX_S = 600
_SHAPE_ESCALATE_AFTER = 2
_LOG_LOOKUPS_PER_REFRESH = 4
_STATUS_WRITE_EVERY_S = 30
# A worker Running with an IP this long ends a pool's run of failed workers.
_HEALTHY_AFTER_S = 120
# A worker failing this long after its session started is not a crash loop
# (e.g. workers of a restarted manager losing their head): no backoff.
_CRASH_LOOP_AGE_S = 30 * 60
# A replica whose create timed out (or got a 5xx) and that the one name probe
# did not find may still show up in Skaha's listing: it holds a slot of its
# pool this long, so the next update does not launch a twin.
_UNCONFIRMED_HOLD_S = 5 * 60
# This many workers of a pool failing in a row with no log block the pool.
_SILENT_FAILURES_BLOCK = 2
# A block inferred from silent failures (no log) may be transient (an image
# pull that failed twice): it lifts after this long, doubling each time it
# comes back, up to _SOFT_BLOCK_MAX_S. A block with an explicit worker error
# (Ray version mismatch) stays until the image or cluster.json changes.
_SOFT_BLOCK_RETRY_S = 10 * 60
_SOFT_BLOCK_MAX_S = 60 * 60


def autoscaler_worker_prefix(cluster_name: str) -> str:
    """``ray-as-<cluster>-``: every autoscaler worker of *cluster_name*."""
    return f"{WORKER_PREFIX}{cluster_name}-"


def autoscaler_worker_name(cluster: str, pool: str, level: int, *, ms: int | None = None) -> str:
    ms = int(time.time() * 1000) if ms is None else ms
    return f"{WORKER_PREFIX}{cluster}-{pool}-s{level}-{ms}"


def parse_worker_name(cluster: str, name: str) -> tuple[str, int] | None:
    """``(pool, shape level)`` from a worker session name, or None if not ours."""
    match = re.match(
        rf"^{re.escape(WORKER_PREFIX + cluster)}-(?P<pool>[a-z][a-z0-9-]*?)-s(?P<lvl>\d+)"
        r"-(?P<ms>\d{12,})(?:-r\d+)?(?:-\d+)?$",
        name,
    )
    if not match:
        return None
    return match.group("pool"), int(match.group("lvl"))


# Any cluster's worker (older clusters may have "-" in their name).
_ANY_WORKER_RE = re.compile(rf"^{WORKER_PREFIX}[a-z][a-z0-9-]*?-s\d+-\d{{12,}}(?:-r\d+)?(?:-\d+)?$")


def is_worker_name(name: str, cluster: str | None = None) -> bool:
    """True for a session name this provider makes (of *cluster*, when given)."""
    if cluster:
        return parse_worker_name(cluster, name) is not None
    return bool(_ANY_WORKER_RE.match(name))


@dataclass
class WorkerSession:
    session_id: str
    name: str
    pool: str
    level: int
    status: str
    age_s: float | None
    ip: str | None = None


@dataclass
class PoolState:
    """Per-pool counters kept across updates (and monitor restarts)."""

    level: int = 0
    level_until: float = 0.0
    consecutive_failures: int = 0
    backoff_until: float = 0.0
    launched_total: int = 0
    failed_total: int = 0
    pending_timeouts: int = 0
    # Launch requests Skaha refused (failed_total counts sessions that failed).
    launch_errors_total: int = 0
    # Workers that failed since a worker of the pool last stayed up; drives
    # the same backoff as refused launches (a crash-looping image or token).
    failed_streak: int = 0
    oom_kills: int = 0
    last_error: str | None = None
    last_error_at: float | None = None
    desired: int = 0
    # Set when a worker showed the pool's image cannot run Ray: launches stop
    # until the image (or cluster.json, by a new start) changes.
    blocked: str | None = None
    blocked_image: str | None = None
    blocked_config_at: str | None = None
    # Workers in a row that failed leaving no log at all (the container never
    # ran: typically no worker script in the image).
    silent_failures: int = 0
    # A block from silent failures only: retried after a delay (see
    # _SOFT_BLOCK_RETRY_S); soft_blocks counts how often it came back.
    blocked_soft: bool = False
    blocked_at: float | None = None
    soft_blocks: int = 0

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class ScalerStatus:
    pools: dict[str, PoolState] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)


class PoolScaler:
    """Skaha side of the provider: list, launch, delete, budgets, status.

    No Ray imports, so it is unit-testable and usable from the manager.
    """

    def __init__(
        self,
        cluster_name: str,
        load_config: Callable[[], ClusterConfig],
        *,
        ops: CanfarOps | None = None,
        clock: Callable[[], float] = time.time,
        status_path: Path | None = None,
        nodes_dir: Path | None = None,
    ) -> None:
        self.cluster = cluster_name
        self._load_config = load_config
        self.ops = ops or CanfarOps()
        self.clock = clock
        self.config = load_config()
        self.status_path = status_path or self.config.status_path
        self.nodes_dir = nodes_dir or self.config.nodes_dir
        self.state = self._load_state()
        self.workers: dict[str, WorkerSession] = {}
        self.list_error: str | None = None
        self._ips: dict[str, str] = {}
        self._deleted: dict[str, float] = {}
        self.launch_requests: dict[str, str] = {}
        self._last_written: tuple[float, str] = (0.0, "")
        # backoff_until already reported per pool (one event per backoff window).
        self._backoff_logged: dict[str, float] = {}
        # (reason, workers, pending) already reported per throttled pool.
        self._throttle_logged: dict[str, tuple[str, int, int]] = {}
        # First time each worker was seen Running with an IP.
        self._up_since: dict[str, float] = {}
        # Session name -> (pool, time) of creates Skaha may or may not have done.
        self._unconfirmed: dict[str, tuple[str, float]] = {}
        # Sessions we deleted but Skaha did not confirm: deleted again each refresh.
        self._undeleted: set[str] = set()
        self._lock = threading.RLock()

    # -- state persistence -------------------------------------------------

    def _load_state(self) -> ScalerStatus:
        status = ScalerStatus()
        try:
            data = json.loads(self.status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return status
        for name, raw in (data.get("pools") or {}).items():
            known = {k: v for k, v in raw.items() if k in PoolState.__dataclass_fields__}
            with contextlib.suppress(TypeError):
                status.pools[name] = PoolState(**known)
        status.events = list(data.get("events") or [])[-_EVENTS_KEPT:]
        status.errors = list(data.get("errors") or [])[-_ERRORS_KEPT:]
        return status

    def pool_state(self, name: str) -> PoolState:
        return self.state.pools.setdefault(name, PoolState())

    def event(self, pool: str, kind: str, detail: str = "", **extra: Any) -> None:
        item = {"ts": round(self.clock(), 1), "pool": pool, "kind": kind, "detail": detail}
        item.update(extra)
        self.state.events.append(item)
        del self.state.events[:-_EVENTS_KEPT]
        log = logger.warning if kind in {"launch_failed", "session_failed"} else logger.info
        log("autoscaler %s %s: %s", pool, kind, detail)

    def error(self, pool: str, message: str) -> None:
        now = self.clock()
        st = self.pool_state(pool)
        st.last_error = message
        st.last_error_at = now
        self.state.errors.append({"ts": round(now, 1), "pool": pool, "error": message})
        del self.state.errors[:-_ERRORS_KEPT]

    # -- reading Skaha -------------------------------------------------------

    def reload_config(self) -> ClusterConfig:
        try:
            self.config = self._load_config()
        except Exception as exc:  # noqa: BLE001 — keep the last good config
            self.error("*", f"cluster config unreadable, keeping previous: {exc}")
        return self.config

    def refresh(self) -> dict[str, WorkerSession]:
        """One Skaha listing → live workers. Also GC, Pending budgets, status."""
        with self._lock:
            self.reload_config()
            now = self.clock()
            try:
                rows = self.ops.list_headless_sessions(
                    name_prefix=autoscaler_worker_prefix(self.cluster)
                )
                self.list_error = None
            except Exception as exc:  # noqa: BLE001 — keep last view; never scale blind
                self.list_error = f"Skaha list failed: {exc}"
                self.error("*", self.list_error)
                self.write_status(force=True)
                return dict(self.workers)
            live: dict[str, WorkerSession] = {}
            terminal: list[tuple[dict[str, Any], tuple[str, int] | None]] = []
            listed_ids = {str(row.get("id") or "").strip() for row in rows}
            self._undeleted &= listed_ids  # gone from Skaha: the delete took
            retries = 0
            for row in rows:
                sid = str(row.get("id") or "").strip()
                name = str(row.get("name") or "")
                if not sid:
                    continue
                parsed = parse_worker_name(self.cluster, name)
                status = str(row.get("status") or "Unknown")
                if status in TERMINAL_STATUSES:
                    terminal.append((row, parsed))
                    continue
                if sid in self._deleted:
                    if sid in self._undeleted and retries < _LOG_LOOKUPS_PER_REFRESH:
                        retries += 1
                        self._retry_delete(sid, parsed[0] if parsed else "?")
                    continue
                if parsed is None:
                    continue  # another naming scheme (older provider); leave it alone
                pool, level = parsed
                if pool not in self.config.pools:
                    self._destroy(sid, pool, "pool removed from cluster config")
                    continue
                live[sid] = WorkerSession(
                    session_id=sid,
                    name=name,
                    pool=pool,
                    level=level,
                    status=status,
                    age_s=session_age_seconds(row, now=now),
                )
            listed = {str(row.get("name") or "") for row in rows}
            for name, (_pool, since) in list(self._unconfirmed.items()):
                if name in listed or now - since > _UNCONFIRMED_HOLD_S:
                    self._unconfirmed.pop(name, None)
            self._gc_terminal(terminal)
            self._resolve_ips(live)
            self._note_healthy(live, now)
            self._enforce_pending_budgets(live, now)
            self._expire_levels(now)
            self._forget_deleted(now)
            self.workers = live
            self.write_status()
            return dict(live)

    def _gc_terminal(self, rows: list[tuple[dict[str, Any], tuple[str, int] | None]]) -> None:
        """Record why sessions failed, then delete every finished worker session."""
        lookups = 0
        for row, parsed in rows:
            sid = str(row.get("id") or "").strip()
            status = str(row.get("status") or "")
            pool = parsed[0] if parsed else "?"
            if status == "Terminating":
                continue
            if status in FAILED_STATUSES and sid not in self._deleted:
                silent: bool | None = None  # None: its log was not read
                detail = row_failure_detail(row)
                # Skaha's row gives at most an exit code; the worker's own
                # ERROR line (Ray version mismatch, missing env) is in its log.
                if lookups < 2 and (not detail or detail.startswith("exitCode=")):
                    lookups += 1
                    logged = self._failure_from_logs(sid)
                    silent = None if logged is None else False
                    if logged:
                        detail = f"{detail} | {logged}" if detail else logged
                    elif logged == "" and parsed and not detail:
                        # Only a worker that never stayed up counts: healthy
                        # workers lost to a node drain or eviction also
                        # leave no log, and must not block the pool.
                        silent = self._looks_like_crash_loop(sid, row)
                        detail = (
                            "no log: the image may not have "
                            f"{WORKER_ENTRYPOINT} (not a Ray worker image)"
                        )
                st = self.pool_state(pool)
                st.failed_total += 1
                if detail and re.search(r"OOM|out of memory|memory", detail, re.IGNORECASE):
                    st.oom_kills += 1
                message = f"worker {sid} {status}" + (f": {detail}" if detail else "")
                self.error(pool, message)
                self.event(pool, "session_failed", message, session=sid)
                why = not_a_worker_image(detail or "")
                soft = False
                if silent is not None:
                    st.silent_failures = st.silent_failures + 1 if silent else 0
                if not why and st.silent_failures >= _SILENT_FAILURES_BLOCK:
                    soft = True
                    why = (
                        f"{st.silent_failures} workers in a row failed without a log line, "
                        f"so it most likely has no {WORKER_ENTRYPOINT} (or its image "
                        "could not be pulled)"
                    )
                if parsed and why:
                    self._block(
                        pool, why, session=sid, image=str(row.get("image") or ""), soft=soft
                    )
                if parsed and self._looks_like_crash_loop(sid, row):
                    st.failed_streak += 1
                    self._back_off(pool, st, self.clock(), st.failed_streak)
            with contextlib.suppress(Exception):
                self.ops.destroy(sid)
            self._deleted[sid] = self.clock()
            self._ips.pop(sid, None)

    def _looks_like_crash_loop(self, sid: str, row: dict[str, Any]) -> bool:
        """A failure that should hold launches: the worker never stayed up."""
        now = self.clock()
        since = self._up_since.get(sid)
        if since is not None and now - since >= _HEALTHY_AFTER_S:
            return False
        age = session_age_seconds(row, now=now)
        return age is None or age < _CRASH_LOOP_AGE_S

    def _note_healthy(self, live: dict[str, WorkerSession], now: float) -> None:
        """A worker that stays up ends its pool's run of failed workers."""
        for sid in list(self._up_since):
            if sid not in live:
                self._up_since.pop(sid, None)
        for sid, worker in live.items():
            if worker.status != "Running" or not worker.ip:
                continue
            since = self._up_since.setdefault(sid, now)
            st = self.state.pools.get(worker.pool)
            if st is not None and now - since >= _HEALTHY_AFTER_S:
                st.failed_streak = 0
                st.silent_failures = 0
                st.soft_blocks = 0

    def _block(
        self, pool_name: str, why: str, *, session: str = "", image: str = "", soft: bool = False
    ) -> None:
        """Stop launching *pool_name*: its image cannot be a Ray worker.

        *image* is the failed session's image (Skaha lists it): a worker of
        the pool's previous image does not block the image it has now.
        """
        st = self.pool_state(pool_name)
        pool = self.config.pools.get(pool_name)
        if pool is None:
            return
        current = expand_image(pool.image)
        if image and image != current:
            return
        image = current
        retry = ""
        if soft:
            delay = self._soft_block_delay(st.soft_blocks + 1)
            retry = f" Retrying in {delay // 60} min."
        message = (
            f"{image} cannot be a Ray worker: {why}. Launches of pool {pool_name} "
            "are paused: pick a Ray-ready image (ray-worker, improc, specproc) for it, "
            f"or fix the image and start the cluster again.{retry}"
        )
        if st.blocked == message and st.blocked_image == image:
            return
        st.blocked = message
        st.blocked_image = image
        st.blocked_config_at = self.config.updated_at
        st.blocked_soft = soft
        st.blocked_at = self.clock()
        if soft:
            st.soft_blocks += 1
        self.error(pool_name, message)
        self.event(pool_name, "blocked", message, session=session)

    @staticmethod
    def _soft_block_delay(count: int) -> int:
        return int(min(_SOFT_BLOCK_MAX_S, _SOFT_BLOCK_RETRY_S * 2 ** max(count - 1, 0)))

    def _still_blocked(self, pool_name: str, pool: NodePool, st: PoolState) -> bool:
        """True while the block stands.

        A new image or a re-saved config lifts any block. A block inferred
        from silent failures also lifts after its retry delay; then one more
        silent failure blocks again, for twice as long.
        """
        if not st.blocked:
            return False
        same = (
            st.blocked_image == expand_image(pool.image)
            and st.blocked_config_at == self.config.updated_at
        )
        retry_due = (
            same
            and st.blocked_soft
            and st.blocked_at is not None
            and self.clock() - st.blocked_at >= self._soft_block_delay(st.soft_blocks)
        )
        if retry_due:
            st.blocked = st.blocked_image = st.blocked_config_at = None
            st.blocked_soft, st.blocked_at = False, None
            st.silent_failures = _SILENT_FAILURES_BLOCK - 1
            st.failed_streak = 0
            st.backoff_until = 0.0
            self.event(pool_name, "unblocked", "retrying the pool after a silent-failure block")
            return False
        if same:
            return True
        st.blocked = st.blocked_image = st.blocked_config_at = None
        st.blocked_soft, st.blocked_at = False, None
        st.soft_blocks = 0
        st.failed_streak = 0
        st.silent_failures = 0
        st.consecutive_failures = 0
        st.backoff_until = 0.0
        self.event(pool_name, "unblocked", "pool image or cluster config changed; launching again")
        return False

    def _back_off(self, pool_name: str, st: PoolState, now: float, failures: int) -> int:
        """Hold launches for 20 s, 40 s, ... (max 10 min); escalate the shape."""
        delay = min(_BACKOFF_MAX_S, _BACKOFF_BASE_S * 2 ** min(failures - 1, 16))
        st.backoff_until = max(st.backoff_until, now + delay)
        pool = self.config.pools.get(pool_name)
        if pool is not None and failures >= _SHAPE_ESCALATE_AFTER:
            shapes = pool.shapes()
            level = min(st.level, len(shapes) - 1)
            if level + 1 < len(shapes):
                st.level = level + 1
                st.level_until = now + _LEVEL_HOLD_S
        return delay

    def _failure_from_logs(self, sid: str) -> str | None:
        """The lines of *sid*'s log that say why it failed; ``""`` for no log.

        ``None`` when the log could not be fetched.
        """
        try:
            logs = self.ops.session_logs(sid)
        except Exception:  # noqa: BLE001
            return None
        lines = [ln for ln in (logs or "").splitlines() if ln.strip()]
        picked = [
            ln
            for ln in lines
            if re.search(r"ERROR|Error|OOM|Killed|denied|no such file|not found", ln, re.I)
        ]
        tail = (picked or lines)[-3:]
        return " | ".join(tail)[-500:]

    def _resolve_ips(self, live: dict[str, WorkerSession]) -> None:
        lookups = 0
        for sid, worker in live.items():
            if worker.status != "Running":
                continue
            ip = self._ips.get(sid) or self._ip_from_registry(sid)
            if not ip and lookups < _LOG_LOOKUPS_PER_REFRESH:
                lookups += 1
                with contextlib.suppress(Exception):
                    ip = parse_worker_ip_from_logs(self.ops.session_logs(sid) or "")
            if ip:
                self._ips[sid] = ip
                worker.ip = ip

    def _ip_from_registry(self, sid: str) -> str | None:
        path = self.nodes_dir / f"{sid}.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        ip = str(data.get("ip") or "").strip()
        return ip or None

    def _enforce_pending_budgets(self, live: dict[str, WorkerSession], now: float) -> None:
        """Delete sessions Pending past their shape's budget; fall back a shape."""
        for sid, worker in list(live.items()):
            if worker.status != "Pending" or worker.age_s is None:
                continue
            pool = self.config.pools.get(worker.pool)
            if pool is None:
                continue
            shapes = pool.shapes()
            level = min(worker.level, len(shapes) - 1)
            budget_s = shapes[level].pending_minutes * 60
            if worker.age_s < budget_s or level + 1 >= len(shapes):
                continue
            st = self.pool_state(worker.pool)
            st.pending_timeouts += 1
            st.level = max(st.level, level + 1)
            st.level_until = now + _LEVEL_HOLD_S
            self.event(
                worker.pool,
                "fallback",
                f"{sid} Pending {int(worker.age_s)}s as {shapes[level].describe()}; "
                f"next launches use {shapes[st.level].describe()}",
                session=sid,
            )
            self._destroy(sid, worker.pool, "pending budget exceeded")
            live.pop(sid, None)

    def _expire_levels(self, now: float) -> None:
        for name, st in self.state.pools.items():
            if st.level and st.level_until and now >= st.level_until:
                st.level = 0
                st.level_until = 0.0
                self.event(name, "fallback_reset", "trying the primary shape again")

    def _forget_deleted(self, now: float) -> None:
        for sid, ts in list(self._deleted.items()):
            if now - ts > 600 and sid not in self._undeleted:
                self._deleted.pop(sid, None)

    def _retry_delete(self, sid: str, pool: str) -> None:
        ok = False
        with contextlib.suppress(Exception):
            ok = bool(self.ops.destroy(sid))
        if ok:
            self._undeleted.discard(sid)
            self.event(pool, "deleted", f"{sid}: delete confirmed on retry", session=sid)

    # -- changing Skaha ------------------------------------------------------

    def _destroy(self, sid: str, pool: str, why: str) -> None:
        ok = False
        with contextlib.suppress(Exception):
            ok = bool(self.ops.destroy(sid))
        self._deleted[sid] = self.clock()
        if not ok:
            self._undeleted.add(sid)  # retried on every refresh while Skaha lists it
        self._ips.pop(sid, None)
        self.launch_requests.pop(sid, None)
        self.event(
            pool,
            "deleted",
            f"{sid}: {why}" + ("" if ok else " (destroy not confirmed)"),
            session=sid,
        )

    def delete(self, session_ids: set[str] | list[str], why: str = "autoscaler") -> None:
        with self._lock:
            for sid in session_ids:
                if sid == HEAD_NODE_ID:
                    continue
                worker = self.workers.pop(sid, None)
                self._destroy(sid, worker.pool if worker else "?", why)
            self.write_status(force=True)

    def launch(self, pool_name: str, count: int, *, request_id: str | None = None) -> list[str]:
        """Start up to *count* workers of *pool_name*, within its budgets."""
        with self._lock:
            pool = self.config.pools.get(pool_name)
            if pool is None or count <= 0:
                return []
            now = self.clock()
            st = self.pool_state(pool_name)
            if self._still_blocked(pool_name, pool, st):
                return []
            if now < st.backoff_until:
                if self._backoff_logged.get(pool_name) != st.backoff_until:
                    self._backoff_logged[pool_name] = st.backoff_until
                    self.event(
                        pool_name,
                        "backoff",
                        f"holding {count} launch(es) for "
                        f"{int(st.backoff_until - now)}s after "
                        f"{st.consecutive_failures + st.failed_streak} failure(s)",
                    )
                return []
            mine = [w for w in self.workers.values() if w.pool == pool_name]
            unsure = self.unconfirmed(pool_name)
            pending = sum(1 for w in mine if w.status == "Pending") + unsure
            room = min(pool.max_workers - len(mine) - unsure, pool.max_pending - pending)
            if room <= 0:
                reason = "max_workers" if len(mine) >= pool.max_workers else "max_pending"
                # Ray asks again every update: one event per situation, so the
                # event ring keeps the launches and failures that matter.
                situation = (reason, len(mine), pending)
                if self._throttle_logged.get(pool_name) != situation:
                    self._throttle_logged[pool_name] = situation
                    self.event(pool_name, "throttled", f"{count} wanted; at {reason}")
                return []
            self._throttle_logged.pop(pool_name, None)
            count = min(count, room)
            shapes = pool.shapes()
            level = min(st.level, len(shapes) - 1)
            shape = shapes[level]
            name = autoscaler_worker_name(self.cluster, pool_name, level)
            try:
                launches = self.ops.create_headless(
                    name=name,
                    image=expand_image(pool.image),
                    cores=None if shape.flexible else shape.cores,
                    ram=None if shape.flexible else shape.ram_gb,
                    gpu=pool.gpus or None,
                    # Explicit: science images (improc, specproc) have another
                    # ENTRYPOINT, or none; Skaha's cmd replaces it.
                    cmd=WORKER_ENTRYPOINT,
                    env=self.worker_env(pool, shape),
                    replicas=count,
                    # One immediate look-up: this runs inside Ray's update loop.
                    name_probes=1,
                )
                error: str | None = None
            except LaunchError as exc:
                launches = exc.launches
                error = str(exc)
                for unsure_name in exc.unsure:
                    self._unconfirmed[unsure_name] = (pool_name, now)
            except Exception as exc:  # noqa: BLE001 — any client failure is a launch failure
                launches = []
                error = f"{type(exc).__name__}: {exc}"
            started = [launch.session_id for launch in launches]
            for sid in started:
                self.workers[sid] = WorkerSession(sid, name, pool_name, level, "Pending", 0.0)
                if request_id:
                    self.launch_requests[sid] = request_id
            st.launched_total += len(started)
            if started:
                self.event(
                    pool_name,
                    "launched",
                    f"{len(started)} x {shape.describe()} ({name})",
                    sessions=started,
                )
            if error:
                st.consecutive_failures += 1
                st.launch_errors_total += 1
                delay = self._back_off(pool_name, st, now, st.consecutive_failures)
                self.error(pool_name, error)
                self.event(pool_name, "launch_failed", f"{error} (retry in {delay}s)")
            elif started:
                st.consecutive_failures = 0
                st.backoff_until = 0.0
            self.write_status(force=True)
            return started

    def reconcile(self, desired: dict[str, int], to_delete: set[str]) -> None:
        """Apply a Ray scale request: delete named nodes, then launch the gap."""
        with self._lock:
            if to_delete:
                self.delete(to_delete, "idle or not needed (autoscaler)")
            for name, pool in self.config.pools.items():
                mine = [w for w in self.workers.values() if w.pool == name]
                want = max(0, min(int(desired.get(name, len(mine))), pool.max_workers))
                self.pool_state(name).desired = want
                have = len(mine) + self.unconfirmed(name)
                if want > have:
                    self.launch(name, want - have)
                elif want < len(mine):
                    pending = sorted(
                        (w for w in mine if w.status == "Pending"), key=lambda w: w.age_s or 0
                    )
                    extra = [w.session_id for w in pending[: len(mine) - want]]
                    if extra:
                        self.delete(set(extra), "scale request lowered")
            self.write_status(force=True)

    def unconfirmed(self, pool_name: str) -> int:
        """Timed-out creates of *pool_name* Skaha has not listed yet."""
        return sum(1 for pool, _since in self._unconfirmed.values() if pool == pool_name)

    # -- worker contract -------------------------------------------------------

    def worker_env(self, pool: NodePool, shape: LaunchShape) -> dict[str, str]:
        from canfar_workload.ray_auth import worker_auth_env
        from canfar_workload.settings import _default_ray_version

        config = self.config
        heap, store = ray_memory_split(shape.ram_gb)
        resources = {
            k: v for k, v in pool.ray_resources().items() if k not in {"CPU", "GPU", "memory"}
        }
        heartbeat = os.environ.get("RAY_MANAGER_HEARTBEAT_PATH") or str(
            config.dir / "manager-heartbeat"
        )
        env: dict[str, str] = {
            "RAY_CLUSTER_ID": self.cluster,
            "RAY_HEAD_IP": manager_pod_ip(),
            "RAY_HEAD_PORT": os.environ.get("RAY_HEAD_PORT", "6379"),
            "RAY_VERSION_EXPECTED": os.environ.get("RAY_VERSION_EXPECTED")
            or _default_ray_version(),
            "RAY_WORKER_CPUS": str(shape.cores),
            "RAY_WORKER_GPUS": str(pool.gpus),
            "RAY_WORKER_MEMORY_BYTES": str(heap),
            "RAY_WORKER_OBJECT_STORE_BYTES": str(store),
            "RAY_WORKER_RESOURCES": ",".join(f"{k}:{_num(v)}" for k, v in resources.items()),
            "RAY_WORKER_LABELS": ",".join(f"{k}:{v}" for k, v in pool.ray_labels().items()),
            "RAY_NODE_TYPE_NAME": pool.name,
            "RAY_NODE_REGISTRY_DIR": str(self.nodes_dir),
            "RAY_SPILL_DIR": f"{os.environ.get('SCRATCH', '/scratch')}/ray/{self.cluster}",
            "RAY_MANAGER_HEARTBEAT_PATH": heartbeat,
            "RAY_MANAGER_HEARTBEAT_TIMEOUT_SECONDS": str(config.heartbeat_timeout_seconds),
            "RAY_GCS_RECONNECT_TIMEOUT_S": str(config.gcs_reconnect_timeout_s),
            **worker_auth_env(),
        }
        for key in (
            "RAY_NODE_MANAGER_PORT",
            "RAY_OBJECT_MANAGER_PORT",
            "RAY_RUNTIME_ENV_AGENT_PORT",
            "RAY_DASHBOARD_AGENT_GRPC_PORT",
            "RAY_MIN_WORKER_PORT",
            "RAY_MAX_WORKER_PORT",
        ):
            val = os.environ.get(key)
            if val:
                env[key] = val
        bad = [k for k, v in env.items() if "$" in v or " " in v]
        if bad:
            raise ValueError(f"worker env values may not contain '$' or spaces: {bad}")
        return env

    # -- status --------------------------------------------------------------

    def status_payload(self) -> dict[str, Any]:
        now = self.clock()
        pools: dict[str, Any] = {}
        for name, pool in self.config.pools.items():
            mine = [w for w in self.workers.values() if w.pool == name]
            st = self.pool_state(name)
            shapes = pool.shapes()
            pending = [w for w in mine if w.status == "Pending"]
            pools[name] = {
                "image": expand_image(pool.image),
                "image_name": pool.image,
                "shape": shapes[min(st.level, len(shapes) - 1)].describe(),
                "shapes": [s.describe() for s in shapes],
                "resource": pool_resource_name(name),
                "min_workers": pool.min_workers,
                "max_workers": pool.max_workers,
                "max_pending": pool.max_pending,
                "running": sum(1 for w in mine if w.status == "Running" and w.ip),
                "starting": sum(1 for w in mine if w.status == "Running" and not w.ip),
                "pending": len(pending),
                "pending_ages_s": sorted(int(w.age_s or 0) for w in pending),
                "unconfirmed": self.unconfirmed(name),
                "backoff_s": max(0, int(st.backoff_until - now)),
                **st.to_dict(),
            }
        return {
            "cluster": self.cluster,
            "updated_at": round(now, 1),
            "autoscaler_version": self.config.autoscaler_version,
            "list_error": self.list_error,
            "pools": pools,
            "workers": [w.__dict__ for w in self.workers.values()],
            "events": self.state.events[-_EVENTS_KEPT:],
            "errors": self.state.errors[-_ERRORS_KEPT:],
        }

    def write_status(self, *, force: bool = False) -> None:
        payload = self.status_payload()
        body = json.dumps(
            {k: v for k, v in payload.items() if k != "updated_at"}, sort_keys=True, default=str
        )
        now = self.clock()
        last_at, last_body = self._last_written
        if not force and body == last_body and now - last_at < _STATUS_WRITE_EVERY_S:
            return
        try:
            from canfar_lab.utils.json_utils import atomic_write_text

            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.status_path, json.dumps(payload, indent=1, default=str))
            self._last_written = (now, body)
        except OSError as exc:
            logger.warning("cannot write %s: %s", self.status_path, exc)


_VERSION_MISMATCH = re.compile(
    r"Ray version mismatch: installed=(?P<have>\S*) expected=(?P<want>\S+)"
)
_NO_ENTRYPOINT = re.compile(
    re.escape(WORKER_ENTRYPOINT) + r".*(no such file|not found|permission denied)"
    r"|(no such file|not found|permission denied).*" + re.escape(WORKER_ENTRYPOINT),
    re.IGNORECASE,
)


def not_a_worker_image(detail: str) -> str | None:
    """Why a failed worker's *detail* shows its image cannot run Ray, or ``None``.

    Only failures that the same image repeats every time count: a missing
    worker script, or Ray missing or at another version than the cluster's.
    """
    match = _VERSION_MISMATCH.search(detail)
    if match:
        have, want = match.group("have"), match.group("want")
        if not have:
            return f"Ray is not installed in its ASTROAI_RAY_VENV (the cluster runs Ray {want})"
        return f"it has Ray {have} and the cluster runs Ray {want}"
    if _NO_ENTRYPOINT.search(detail):
        return f"it has no {WORKER_ENTRYPOINT}"
    return None


def _num(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _load_config_from(
    provider_config: dict[str, Any], cluster_name: str
) -> Callable[[], ClusterConfig]:
    path = provider_config.get("cluster_config_path")
    inline = provider_config.get("cluster")

    def load() -> ClusterConfig:
        if path:
            with contextlib.suppress(OSError, ValueError):
                data = json.loads(Path(path).read_text(encoding="utf-8"))
                return ClusterConfig.from_dict(data, strict=False)
        if isinstance(inline, dict):
            return ClusterConfig.from_dict(inline, strict=False)
        raise RuntimeError(f"no cluster config for {cluster_name} (path={path!r})")

    return load


class CanfarNodeProvider(_BatchingBase):  # type: ignore[misc,valid-type]
    """Ray ``BatchingNodeProvider`` whose nodes are CANFAR headless sessions."""

    def __init__(self, provider_config: dict[str, Any], cluster_name: str) -> None:
        if _BatchingBase is object:  # pragma: no cover - guard for Ray-less envs
            raise RuntimeError(
                "The CANFAR autoscaler needs Ray installed. "
                f"BatchingNodeProvider import failed: {_RAY_IMPORT_ERROR!r}"
            )
        merged = dict(provider_config or {})
        nested = merged.get("config")
        if isinstance(nested, dict):
            merged = {**merged, **nested}
        super().__init__(merged, cluster_name)
        self.cluster_name = cluster_name
        self.v2 = int(merged.get("autoscaler_version") or 1) == 2 or (
            os.environ.get("RAY_enable_autoscaler_v2") == "1"  # noqa: SIM112 — Ray's own name
        )
        self.scaler = PoolScaler(
            cluster_name,
            _load_config_from(merged, cluster_name),
            ops=merged.get("_ops"),
        )

    # BatchingNodeProvider contract ------------------------------------------------

    def get_node_data(self) -> dict[str, Any]:
        workers = self.scaler.refresh()
        data: dict[str, Any] = {
            HEAD_NODE_ID: NodeData(
                kind=NODE_KIND_HEAD, type=HEAD_TYPE, ip=manager_pod_ip(), status=STATUS_UP_TO_DATE
            )
        }
        for sid, worker in workers.items():
            if worker.status == "Running" and worker.ip:
                status = STATUS_UP_TO_DATE
            elif worker.status == "Running":
                status = "waiting-for-ray"
            else:
                age = int(worker.age_s or 0)
                status = f"skaha-{worker.status.lower()}-{age}s"
            data[sid] = NodeData(
                kind=NODE_KIND_WORKER, type=worker.pool, ip=worker.ip, status=status
            )
        return data

    def submit_scale_request(self, scale_request: Any) -> None:
        self.scaler.reconcile(
            dict(scale_request.desired_num_workers), set(scale_request.workers_to_delete)
        )

    # Autoscaler v2 (NodeProviderAdapter) -------------------------------------------

    def node_tags(self, node_id: str) -> dict[str, str]:
        tags = dict(super().node_tags(node_id))
        tags.setdefault(TAG_RAY_NODE_NAME, node_id)
        request = self.scaler.launch_requests.get(node_id)
        if request:
            tags[TAG_RAY_LAUNCH_REQUEST] = request
        return tags

    def is_running(self, node_id: str) -> bool:
        if node_id == HEAD_NODE_ID:
            return True
        worker = self.scaler.workers.get(node_id)
        return bool(worker and worker.status == "Running")

    def is_terminated(self, node_id: str) -> bool:
        return node_id != HEAD_NODE_ID and node_id not in self.scaler.workers

    def create_node(self, node_config: dict[str, Any], tags: dict[str, str], count: int) -> Any:
        if not self.v2:
            return super().create_node(node_config, tags, count)
        pool = tags.get(TAG_RAY_USER_NODE_TYPE, "")
        if not self.scaler.workers:
            self.scaler.refresh()
        started = self.scaler.launch(pool, count, request_id=tags.get(TAG_RAY_LAUNCH_REQUEST))
        if len(started) < count:
            raise RuntimeError(
                f"launched {len(started)} of {count} {pool} worker(s); "
                f"see {self.scaler.status_path}"
            )
        return {sid: {} for sid in started}

    def terminate_nodes(self, node_ids: list[str]) -> Any:
        if not self.v2:
            for node_id in node_ids:
                self.terminate_node(node_id)
            return None
        self.scaler.delete(set(node_ids), "terminated by autoscaler v2")
        return None

    def safe_to_scale(self) -> bool:
        # Never scale on a stale view: a failed listing would look like 0 workers.
        return self.scaler.list_error is None


def gc_autoscaler_sessions(
    ops: CanfarOps, cluster_name: str | None = None, *, include_live: bool = False
) -> list[str]:
    """Delete finished ``ray-as-*`` sessions (Failed/Error/Completed/Succeeded).

    The manager runs this at start and on each status poll (review item F9/F14
    cleanup: when a manager dies its workers exit as Failed). With
    ``include_live`` it deletes every worker of the cluster (``cluster stop``).
    Only names the provider makes (:func:`is_worker_name`) are touched, never a
    session that merely starts with ``ray-as-``. Returns the deleted session IDs.
    """
    prefix = autoscaler_worker_prefix(cluster_name) if cluster_name else WORKER_PREFIX
    try:
        rows = ops.list_headless_sessions(name_prefix=prefix)
    except Exception as exc:  # noqa: BLE001
        logger.error("autoscaler GC: list failed (%s)", exc)
        return []
    deleted: list[str] = []
    for row in rows:
        status = str(row.get("status") or "Unknown")
        sid = str(row.get("id") or "").strip()
        if not sid or status == "Terminating":
            continue
        if not is_worker_name(str(row.get("name") or ""), cluster_name):
            continue
        if status in TERMINAL_STATUSES or include_live:
            try:
                _destroy_session_with_retries(ops, sid)
                deleted.append(sid)
            except Exception as exc:  # noqa: BLE001
                logger.error("autoscaler GC: destroy %s failed (%s)", sid, exc)
    return deleted


def destroy_autoscaler_workers(
    ops: CanfarOps | None = None, *, cluster_name: str | None = None
) -> list[str]:
    """Delete every ``ray-as-*`` session (of one cluster when named)."""
    return gc_autoscaler_sessions(ops or CanfarOps(), cluster_name, include_live=True)


# Teardown after the manager is deleted. A worker create the autoscaler sent
# just before can still become a session some seconds later, so one sweep is
# not enough: sweep until no new worker has appeared for SWEEP_QUIET_S.
SWEEP_QUIET_S = 30.0
SWEEP_POLL_S = 5.0
SWEEP_LIMIT_S = 240.0
MANAGER_GONE_LIMIT_S = 120.0
_sweep_clock = time.monotonic
_sweep_sleep = time.sleep


def wait_manager_gone(ops: CanfarOps, session_id: str) -> bool:
    """Poll until the deleted manager is no longer Running/Pending (bounded)."""
    start = _sweep_clock()
    while True:
        try:
            row = ops.find_manager()
        except Exception as exc:  # noqa: BLE001 — a failed listing is not "gone"
            logger.warning("waiting for the manager to go: list failed (%s)", exc)
        else:
            if row is None or str(row.get("id") or "") != session_id:
                return True
        if _sweep_clock() - start >= MANAGER_GONE_LIMIT_S:
            return False
        _sweep_sleep(SWEEP_POLL_S)


def sweep_workers_until_quiet(ops: CanfarOps, cluster_name: str | None = None) -> list[str]:
    """Delete the cluster's workers until none has appeared for ``SWEEP_QUIET_S``.

    Call only once the manager is gone, or its autoscaler replaces what this
    deletes. Same scope as :func:`destroy_autoscaler_workers`. Bounded by
    ``SWEEP_LIMIT_S``; returns every deleted session ID.
    """
    deleted: list[str] = []
    start = last_found = _sweep_clock()
    while True:
        found = gc_autoscaler_sessions(ops, cluster_name, include_live=True)
        now = _sweep_clock()
        if found:
            deleted.extend(found)
            last_found = now
        if now - last_found >= SWEEP_QUIET_S or now - start >= SWEEP_LIMIT_S:
            return deleted
        _sweep_sleep(SWEEP_POLL_S)


_DESTROY_RETRIES = 3
_DESTROY_RETRY_SLEEP_S = 0.5


def _destroy_session_with_retries(ops: CanfarOps, session_id: str) -> None:
    """Retry Skaha destroy; raise if the session still looks non-terminal."""
    last_ok = False
    for attempt in range(1, _DESTROY_RETRIES + 1):
        last_ok = bool(ops.destroy(session_id))
        if last_ok:
            return
        if attempt < _DESTROY_RETRIES:
            time.sleep(_DESTROY_RETRY_SLEEP_S)
    status = "Unknown"
    with contextlib.suppress(Exception):
        status = ops.session_status(session_id)
    if status in TERMINAL_STATUSES or status == "Unknown":
        return
    raise RuntimeError(
        f"Failed to destroy session {session_id} after {_DESTROY_RETRIES} attempts "
        f"(status={status}, destroy_ok={last_ok})"
    )


def session_age_seconds(row: dict[str, Any], *, now: float | None = None) -> float | None:
    """Age of a Skaha session row: start/creation time, else the ms in its name."""
    now = time.time() if now is None else now
    for key in ("startTime", "starttime", "creationTime", "created", "createdAt", "startDate"):
        raw = row.get(key)
        if raw in (None, ""):
            continue
        parsed = _parse_time_to_epoch(raw)
        if parsed is not None:
            return max(0.0, now - parsed)
    name = str(row.get("name") or "")
    matches = re.findall(r"(?<!\d)(\d{12,})(?!\d)", name)
    if matches:
        ms = int(matches[-1])
        epoch = ms / 1000.0 if ms > 10_000_000_000 else float(ms)
        return max(0.0, now - epoch)
    return None


def _parse_time_to_epoch(raw: Any) -> float | None:
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val / 1000.0 if val > 10_000_000_000 else val
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        return _parse_time_to_epoch(int(text))
    try:
        from datetime import datetime

        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def read_autoscaler_status(config: ClusterConfig | None = None) -> dict[str, Any] | None:
    """The provider's last ``autoscaler-status.json`` for the active cluster."""
    from canfar_workload.cluster_config import load_cluster_config

    config = config or load_cluster_config()
    if config is None:
        return None
    try:
        return json.loads(config.status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# --- one-pool YAML from flags (older ray-head-start.sh, `autoscaler write-config`) ---


def write_autoscaling_config(
    *,
    path: str | Path,
    cluster_name: str,
    worker_count: int,
    max_workers: int,
    cores: int = 1,
    ram_gb: int = 4,
    gpus: int = 0,
    worker_image: str | None = None,
    ray_version: str | None = None,
    ray_head_port: int = 6379,
    heartbeat_path: str | None = None,
    spill_dir: str | None = None,
    idle_timeout_minutes: int | None = None,
    flexible: bool = False,
) -> Path:
    """Write a one-pool autoscaler YAML (pool ``cpu``) with the config inline.

    Kept for managers started from the old ``ray-manager.env``; new clusters
    write ``cluster.json`` and the YAML with :func:`save_cluster_config`.
    ``ray_head_port``/``heartbeat_path``/``spill_dir`` now come from the
    manager env at launch time and are accepted for compatibility.
    """
    del ray_head_port, heartbeat_path, spill_dir
    from canfar_workload.cluster_config import autoscaling_yaml_text, safe_cluster_name

    idle = (
        idle_timeout_minutes
        if idle_timeout_minutes is not None
        else int(os.environ.get("RAY_AUTOSCALING_IDLE_TIMEOUT_MINUTES", "5"))
    )
    pool = NodePool(
        name="cpu",
        image=worker_image or "ray-worker",
        flexible=flexible,
        cores=max(1, cores),
        ram_gb=max(1, ram_gb),
        gpus=gpus,
        min_workers=min(worker_count, max_workers),
        max_workers=max_workers,
        pending_minutes=int(os.environ.get("RAY_AUTOSCALING_PENDING_TIMEOUT_MINUTES", "15")),
    )
    # The provider validates the config; RAY_CLUSTER_ID may be mgr-<session>.
    config = ClusterConfig(
        name=safe_cluster_name(cluster_name), idle_timeout_minutes=max(1, idle), pools={"cpu": pool}
    )
    config.validate()
    text = autoscaling_yaml_text(config, ray_version=ray_version)
    doc = json.loads(text.split("\n", 1)[1])
    doc["provider"]["config"].pop("cluster_config_path", None)
    doc["provider"]["config"]["cluster"] = config.to_dict()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        text.split("\n", 1)[0] + "\n" + json.dumps(doc, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return target


# --- legacy ~/.config/canfar/lab/ray-manager.env (managers from older CLIs) ---


def manager_autoscaling_env_path() -> Path:
    return Path.home() / ".config" / "canfar" / "lab" / "ray-manager.env"


def write_manager_autoscaling_env(
    *,
    enabled: bool = True,
    min_workers: int = 0,
    max_workers: int = 8,
    cores: int = 1,
    ram_gb: int = 4,
    gpus: int = 0,
    idle_timeout_minutes: int = 5,
) -> Path:
    """Write the legacy ``~/.config/canfar/lab/ray-manager.env`` (one fixed pool).

    Skaha will not pass ``-e`` into a contributed session. The manager sources
    this file at start. ``enabled=False`` deletes the file.
    """
    path = manager_autoscaling_env_path()
    if not enabled:
        path.unlink(missing_ok=True)
        return path
    from canfar_lab.utils.json_utils import atomic_write_text

    lines = [
        "RAY_AUTOSCALING_ENABLED=1",
        f"RAY_AUTOSCALING_MIN_WORKERS={int(min_workers)}",
        f"RAY_AUTOSCALING_MAX_WORKERS={int(max_workers)}",
        f"RAY_AUTOSCALING_CORES={int(cores)}",
        f"RAY_AUTOSCALING_RAM_GB={int(ram_gb)}",
        f"RAY_AUTOSCALING_GPUS={int(gpus)}",
        f"RAY_AUTOSCALING_IDLE_TIMEOUT_MINUTES={int(idle_timeout_minutes)}",
    ]
    # Manager image ships stock canfar_workload; point PYTHONPATH at a
    # checked-out tree on /arc so create_node hard-cap / idle fixes load.
    # CANFAR_LAB_PYTHONPATH is merged by `canfar lab env export` (profile boot).
    workload_src = (os.environ.get("ASTROAI_WORKLOAD_SRC") or "").strip()
    if workload_src:
        src_path = f"{workload_src.rstrip('/')}/src"
        lines.append(f"PYTHONPATH={src_path}")
        lines.append(f"CANFAR_LAB_PYTHONPATH={src_path}")
        lines.append(f"ASTROAI_WORKLOAD_SRC={workload_src.rstrip('/')}")
    lines.append("")
    atomic_write_text(path, "\n".join(lines))
    return path


def read_manager_autoscaling_env(path: Path | None = None) -> dict[str, int] | None:
    """Parse the manager autoscaling env file into comparable ints.

    Returns ``None`` when the file is missing or unreadable.
    """
    path = path or manager_autoscaling_env_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    raw: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        raw[key.strip()] = val.strip()
    keys = {
        "min_workers": "RAY_AUTOSCALING_MIN_WORKERS",
        "max_workers": "RAY_AUTOSCALING_MAX_WORKERS",
        "cores": "RAY_AUTOSCALING_CORES",
        "ram_gb": "RAY_AUTOSCALING_RAM_GB",
        "gpus": "RAY_AUTOSCALING_GPUS",
        "idle_timeout_minutes": "RAY_AUTOSCALING_IDLE_TIMEOUT_MINUTES",
    }
    out: dict[str, int] = {}
    for dest, env_key in keys.items():
        if env_key not in raw:
            return None
        try:
            out[dest] = int(raw[env_key])
        except ValueError:
            return None
    return out

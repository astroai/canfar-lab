"""Job arrays: one manifest of independent units, run as sessions, Ray tasks or a batch.

``canfar lab array run MANIFEST --on sessions|ray|batch`` (``fanout`` is the
old name, kept one release as a hidden alias). This module holds the
manifest and the ``--on sessions`` backend: one headless session per unit,
at most ``max_active`` at once, retries, and a ledger on /arc so a run can be
stopped and resumed from any session. It generalises cfhtcast's
``archive_supervisor.py``. ``--on ray`` is :mod:`canfar_workload.array_ray`,
``--on batch`` is :mod:`canfar_workload.array_batch`; both keep an
append-only ledger (:mod:`canfar_workload.array_ledger`) that stays cheap
past 100k units.

Manifest (YAML or JSON)::

    name: cfhtcastw3             # job name (letters, digits): sessions are fo-<name>-<unit>-a<n>
    image: improc                # short AstroAI name or a full image reference
    cmd: bash
    args: /arc/projects/cfht/run_unit.sh {unit}
    env: {OMP_NUM_THREADS: "4"}
    shape: {flexible: true, cores: 4, ram_gb: 16}   # a NodePool shape
    max_active: 8
    retries: 2
    done_marker: /arc/projects/cfht/out/{unit}/DONE   # optional
    units: [w3-001, w3-002, {id: w3-003, args: /arc/.../special.sh w3-003}]
    # or generated:   units: {count: 100000, format: "t{:06d}"}   (start: 0)
    # or from a file: units_file: units.txt   (one id per line; relative to the manifest)

    ray:                         # --on ray only (all optional)
      num_cpus: 1                # per unit
      memory_gb: 2               # per unit, reserved in Ray
      max_in_flight: 1000        # tasks submitted at once; the rest wait in the driver
      lost_retries: 3            # reruns after a lost worker; apart from `retries`
      resources: {pool_cpu_io: 1}
      timeout_s: 600
    batch:                       # --on batch only (all optional)
      replicas: 16               # 1-256 replicas in one batch session
      maxfail: 0.25              # stop the batch when this fraction of replicas failed
      parallel: 4                # units run at once in each replica
      timeout_s: 3600

``{unit}`` is replaced in ``args``, ``env`` values and ``done_marker``.
``image`` and ``shape`` apply to sessions and batch replicas; Ray tasks run
on the cluster's workers (``canfar lab cluster start``, pool images).
``max_active`` is for sessions only. Ray and batch need ``cmd``.

A session that leaves Skaha's listing between polls is looked up by ID; a
unit whose session Skaha no longer knows at all is retried after
``_VANISH_GRACE_S``, since nothing says whether it finished. Set
``done_marker`` when a unit must not run twice.
Skaha splits ``args`` on spaces and rejects ``$``; put logic in a script on
/arc and pass the unit as an argument.

Launch shapes come from :class:`canfar_workload.pools.NodePool`: flexible
first; a fixed shape that stays Pending past ``pending_minutes`` is deleted
and relaunched with the next shape (not counted as an attempt).

Ledger: ``<ledger>/ledger.json`` (atomic rewrite every step) and
``<ledger>/events.jsonl``. A unit is ``queued``, ``launching``, ``pending``,
``running``, ``done`` or ``failed``. Re-running the same manifest with the same
ledger resumes: done units are skipped, live sessions are re-attached by ID.
A unit is saved as ``launching`` (with its session name) before Skaha is
asked, so a supervisor killed mid-launch is resolved by name on resume instead
of launching the unit twice.

One supervisor per ledger: ``array run`` holds ``<ledger>/supervisor.lock``
(:class:`SupervisorLease`: host, PID and a timestamp renewed every step and
between Skaha calls of a long one) and a
second ``array run`` on the same ledger, from any session, is refused until
the first one exits or stops renewing it.

``cancel`` writes ``<ledger>/CANCEL``, deletes every live ``fo-<name>-*``
session (tracked or not) and requeues the units; a supervisor still running
sees the flag, deletes what it launched and stops. ``array run`` clears it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from canfar_workload.pools import LaunchShape, NodePool

logger = logging.getLogger(__name__)

SESSION_PREFIX = "fo-"
BACKENDS = ("sessions", "ray", "batch")
SUCCESS = {"Succeeded", "Completed"}
FAILURE = {"Failed", "Error"}
_UNIT_RE = re.compile(r"[^a-z0-9-]+")
# No "-": sessions are fo-<name>-<unit>-a<n>, so a hyphenated name ("a-b") would
# share a prefix with another fanout ("a") and cancel could delete its sessions.
_JOB_RE = re.compile(r"^[a-z][a-z0-9]{0,23}$")
_EVENTS_KEPT = 2000
# A "launching" unit whose session is not listed after this long is requeued.
_LAUNCH_GRACE_S = 120
# A tracked session Skaha no longer knows at all (not listed, no record by ID)
# is a failed attempt only after this long: one listing can miss a session.
_VANISH_GRACE_S = 120
_GONE = {"Terminating"} | SUCCESS | FAILURE


@dataclass
class Unit:
    id: str
    args: str | None = None
    env: dict[str, str] = field(default_factory=dict)


@dataclass
class Manifest:
    name: str
    image: str
    units: list[Unit]
    cmd: str | None = None
    args: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    shape: dict[str, Any] = field(default_factory=lambda: {"flexible": True})
    max_active: int = 4
    retries: int = 1
    done_marker: str | None = None
    ray: dict[str, Any] = field(default_factory=dict)
    batch: dict[str, Any] = field(default_factory=dict)

    def validate(self, on: str = "sessions") -> None:
        """Check the manifest for backend *on* (``sessions``, ``ray`` or ``batch``)."""
        if on not in BACKENDS:
            raise ValueError(f"--on {on}: one of {', '.join(BACKENDS)}")
        if not _JOB_RE.match(self.name):
            raise ValueError(
                f"array name {self.name!r}: 1-24 lowercase letters or digits, "
                "starting with a letter"
            )
        if self.max_active < 1 or self.retries < 0:
            raise ValueError("max_active must be >= 1 and retries >= 0")
        ids = [u.id for u in self.units]
        if len(ids) != len(set(ids)):
            raise ValueError("unit ids must be unique")
        if on == "ray":
            self._validate_ray()
            return
        if on == "batch":
            self._validate_batch()
        else:
            self._validate_sessions(ids)
        for unit in self.units:
            args = self.unit_args(unit) or ""
            if "$" in args or any("$" in v for v in self.unit_env(unit).values()):
                raise ValueError(
                    f"unit {unit.id}: Skaha rejects '$' in args/env "
                    "(HTTP 400 'Illegal group reference'); use a script on /arc"
                )
        self.pool().validate()

    def _validate_ray(self) -> None:
        from canfar_workload.array_ray import RayArrayOptions

        if not self.cmd:
            raise ValueError("--on ray runs `cmd args` per unit: the manifest needs cmd")
        RayArrayOptions.from_spec({"ray": self.ray, "retries": self.retries})

    def _validate_batch(self) -> None:
        if not self.cmd:
            raise ValueError("--on batch runs `cmd args` per unit: the manifest needs cmd")
        unknown = set(self.batch) - {"replicas", "maxfail", "parallel", "timeout_s"}
        if unknown:
            raise ValueError(f"unknown keys in batch: {sorted(unknown)}")
        replicas = int(self.batch.get("replicas", 1))
        if not 1 <= replicas <= 256:
            raise ValueError("batch.replicas must be 1 to 256")
        maxfail = self.batch.get("maxfail")
        if maxfail is not None and not 0 <= float(maxfail) <= 1:
            raise ValueError("batch.maxfail must be 0 to 1")
        if int(self.batch.get("parallel", 1)) < 1:
            raise ValueError("batch.parallel must be >= 1")

    def _validate_sessions(self, ids: list[str]) -> None:
        names: dict[str, str] = {}
        for uid in ids:
            other = names.setdefault(session_name(self.name, uid, 1), uid)
            if other != uid:
                raise ValueError(
                    f"units {other!r} and {uid!r} get the same session name; "
                    "make unit ids differ in their first 28 letters/digits"
                )

    def pool(self) -> NodePool:
        data = {"max_workers": self.max_active, **self.shape}
        return NodePool.from_dict("fanout", data)

    def shapes(self) -> list[LaunchShape]:
        return self.pool().shapes()

    def unit_args(self, unit: Unit) -> str | None:
        raw = unit.args if unit.args is not None else self.args
        return raw.replace("{unit}", unit.id) if raw else raw

    def unit_env(self, unit: Unit) -> dict[str, str]:
        env = {**self.env, **unit.env}
        return {k: str(v).replace("{unit}", unit.id) for k, v in env.items()}

    def marker(self, unit: Unit) -> Path | None:
        return Path(self.done_marker.replace("{unit}", unit.id)) if self.done_marker else None


def _generated_units(path: Path, spec: Any, units_file: Any) -> list[Any]:
    if units_file is not None:
        if spec:
            raise ValueError(f"{path}: give units or units_file, not both")
        file = Path(str(units_file)).expanduser()
        if not file.is_absolute():
            file = path.parent / file
        return [ln.strip() for ln in file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if isinstance(spec, dict):
        extra = set(spec) - {"count", "format", "start"}
        if extra or "count" not in spec:
            raise ValueError(f"{path}: units as a mapping takes count, format, start")
        fmt = str(spec.get("format") or "u{}")
        start = int(spec.get("start", 0))
        return [fmt.format(i) for i in range(start, start + int(spec["count"]))]
    return list(spec or [])


def load_manifest(path: Path, on: str = "sessions") -> Manifest:
    """Read and validate a manifest for backend *on* (see the module docstring)."""
    import yaml

    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping")
    known = set(Manifest.__dataclass_fields__) | {"units_file"}
    unknown = set(data) - known
    if unknown:
        raise ValueError(f"{path}: unknown keys {sorted(unknown)}")
    units: list[Unit] = []
    raw_units = _generated_units(path, data.pop("units", None), data.pop("units_file", None))
    for item in raw_units:
        if isinstance(item, dict):
            units.append(
                Unit(
                    id=str(item["id"]),
                    args=item.get("args"),
                    env={k: str(v) for k, v in (item.get("env") or {}).items()},
                )
            )
        else:
            units.append(Unit(id=str(item)))
    if not units:
        raise ValueError(f"{path}: no units")
    data.setdefault("name", path.stem.lower())
    manifest = Manifest(units=units, **data)
    manifest.env = {k: str(v) for k, v in manifest.env.items()}
    manifest.ray = dict(manifest.ray or {})
    manifest.batch = dict(manifest.batch or {})
    manifest.validate(on)
    return manifest


def session_name(job: str, unit_id: str, attempt: int) -> str:
    slug = _UNIT_RE.sub("-", unit_id.lower()).strip("-")[:28] or "u"
    return f"{SESSION_PREFIX}{job}-{slug}-a{attempt}"


@dataclass
class UnitState:
    status: str = "queued"  # queued | launching | pending | running | done | failed
    attempts: int = 0
    session_id: str | None = None
    session_name: str | None = None
    shape_level: int = 0
    launched_at: float | None = None
    finished_at: float | None = None
    last_error: str | None = None
    # Launches Skaha refused (4xx) in a row; past ``retries`` the unit fails.
    refused: int = 0
    # When its session was first missing from Skaha (None while it is seen).
    missing_since: float | None = None


class Ledger:
    """Unit states on /arc; rewritten atomically after every step."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.path = root / "ledger.json"
        self.events_path = root / "events.jsonl"
        self.units: dict[str, UnitState] = {}
        self.meta: dict[str, Any] = {}

    def load(self) -> Ledger:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return self
        self.meta = dict(data.get("meta") or {})
        known = set(UnitState.__dataclass_fields__)
        for uid, raw in (data.get("units") or {}).items():
            self.units[uid] = UnitState(**{k: v for k, v in raw.items() if k in known})
        return self

    def save(self) -> None:
        from canfar_lab.utils.json_utils import atomic_write_text

        self.root.mkdir(parents=True, exist_ok=True)
        body = {"meta": self.meta, "units": {k: asdict(v) for k, v in self.units.items()}}
        atomic_write_text(self.path, json.dumps(body, indent=1, sort_keys=True))

    def event(self, unit: str, kind: str, **extra: Any) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"t": round(time.time(), 1), "unit": unit, "event": kind, **extra})
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    @property
    def cancel_path(self) -> Path:
        return self.root / "CANCEL"

    def request_cancel(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.cancel_path.write_text(f"{time.time():.0f}\n", encoding="utf-8")

    def clear_cancel(self) -> None:
        self.cancel_path.unlink(missing_ok=True)

    def cancel_requested(self) -> bool:
        return self.cancel_path.exists()

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for st in self.units.values():
            out[st.status] = out.get(st.status, 0) + 1
        return out


class FanoutBusy(RuntimeError):
    """Another supervisor holds this ledger."""


_RENEW_RETRY_S = 0.2


class SupervisorLease:
    """``<ledger>/supervisor.lock``: the one supervisor allowed to run a ledger.

    The file holds host, PID, a random token and a timestamp the holder
    renews every step and between Skaha calls in a long step. Another
    supervisor takes it over only when it is older than *stale_after_s*, or
    when its holder ran on this host and its PID is gone.

    ``/arc`` is NFS, where flock is unreliable and only rename and link are
    atomic, so no step ever overwrites the file in place:

    - a lease is published whole: written to a private temp file, then
      ``link``-ed to the lock path, which fails if any lease is there;
    - renew moves the lock aside (``rename``: one mover wins), checks the
      token in what it moved, then publishes a fresh lease the same way. A
      lease that turns out to be someone else's is put back, and a lock that
      appeared meanwhile wins: either way this supervisor stops;
    - release removes the lease only if what it moved aside is its own.

    So a renew can lose the lease but never overwrite another supervisor's.
    What it cannot prevent: a holder frozen longer than *stale_after_s* (a
    suspended pod) that wakes in the middle of a Skaha call finishes that one
    call before its next renew tells it to stop. Staleness compares the
    holder's clock with the reader's, so hosts must agree on the time to
    well within *stale_after_s* (NTP on CANFAR).
    """

    def __init__(
        self,
        root: Path,
        *,
        stale_after_s: float,
        renew_every_s: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = root / "supervisor.lock"
        self.stale_after_s = stale_after_s
        self.renew_every_s = (
            renew_every_s if renew_every_s is not None else max(1.0, stale_after_s / 10)
        )
        self.clock = clock
        self.token = uuid.uuid4().hex
        self.held = False
        self._renewed_at = 0.0

    def _body(self) -> bytes:
        return json.dumps(
            {
                "host": socket.gethostname(),
                "pid": os.getpid(),
                "token": self.token,
                "ts": time.time(),
            }
        ).encode("utf-8")

    def _private(self, kind: str) -> Path:
        return self.path.with_name(
            f".{self.path.name}.{kind}.{socket.gethostname()}.{os.getpid()}.{uuid.uuid4().hex}"
        )

    @staticmethod
    def _read(path: Path) -> dict[str, Any] | None:
        try:
            fd = os.open(str(path), os.O_RDONLY)
        except OSError:
            return None
        try:
            chunks: list[bytes] = []
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)
        except OSError:
            return None
        finally:
            os.close(fd)
        try:
            data = json.loads(b"".join(chunks).decode("utf-8"))
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _holder(self) -> dict[str, Any] | None:
        return self._read(self.path)

    def _publish(self) -> bool:
        """Put a fresh lease at the lock path if none is there (atomic)."""
        tmp = self._private("new")
        fd = os.open(str(tmp), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            os.write(fd, self._body())
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            os.link(tmp, self.path)
            linked = True
        except OSError:
            # NFS: a retransmitted link can fail after the first one worked.
            try:
                linked = os.stat(tmp).st_nlink == 2
            except OSError:
                linked = False
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        return linked

    def _move_aside(self) -> Path | None:
        """Rename the lock to a private name; ``None`` when there is none."""
        aside = self._private("aside")
        for attempt in range(3):
            try:
                os.rename(self.path, aside)
                return aside
            except OSError:
                with contextlib.suppress(OSError):
                    os.stat(aside)
                    return aside  # NFS: the rename worked, its reply was lost
            if attempt < 2:
                # A stale-breaker may be about to put a fresh lease back.
                time.sleep(_RENEW_RETRY_S)
        return None

    def _put_back(self, aside: Path) -> None:
        with contextlib.suppress(OSError):
            os.link(aside, self.path)  # fails if a newer lease is already there
        with contextlib.suppress(OSError):
            os.unlink(aside)

    def _stale(self, holder: dict[str, Any] | None) -> bool:
        if holder is None:
            # Unreadable: garbage, or a holder from a version that wrote in place.
            try:
                return time.time() - self.path.stat().st_mtime > 5
            except OSError:
                return True
        try:
            age = time.time() - float(holder.get("ts") or 0)
        except (TypeError, ValueError):
            return True
        if age > self.stale_after_s:
            return True
        if holder.get("host") == socket.gethostname():
            from canfar_lab.core.pathlock import _pid_alive

            return not _pid_alive(int(holder.get("pid") or 0))
        return False

    def _busy(self, holder: dict[str, Any] | None, what: str) -> FanoutBusy:
        holder = holder or {}
        return FanoutBusy(f"{what} ({holder.get('host', '?')} pid {holder.get('pid', '?')})")

    def acquire(self) -> None:
        from canfar_lab.core.pathlock import _break_stale, _snapshot

        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(5):
            if self._publish():
                self.held = True
                self._renewed_at = self.clock()
                return
            judged = _snapshot(self.path)
            holder = self._holder()
            if not self._stale(holder):
                holder = holder or {}
                age = int(time.time() - float(holder.get("ts") or time.time()))
                raise FanoutBusy(
                    f"another `array run` is already supervising {self.path.parent} "
                    f"({holder.get('host', '?')} pid {holder.get('pid', '?')}, "
                    f"seen {age}s ago). Stop it first, or wait {int(self.stale_after_s)}s "
                    "after it stopped."
                )
            _break_stale(self.path, judged)
        raise FanoutBusy(f"could not take {self.path}")

    def _lost(self, holder: dict[str, Any] | None) -> FanoutBusy:
        self.held = False
        return self._busy(
            holder or self._holder(),
            f"{self.path} was taken over by another supervisor; stopping this one",
        )

    def renew(self) -> None:
        """Refresh the lease; raise :class:`FanoutBusy` if it was taken."""
        if not self.held:
            raise self._lost(None)
        aside = self._move_aside()
        if aside is None:
            raise self._lost(None)
        moved = self._read(aside)
        if (moved or {}).get("token") != self.token:
            self._put_back(aside)
            raise self._lost(moved)
        published = self._publish()
        with contextlib.suppress(OSError):
            os.unlink(aside)
        if not published:
            raise self._lost(None)
        self._renewed_at = self.clock()

    def renew_if_due(self) -> None:
        """Renew when ``renew_every_s`` has passed: call it between slow calls."""
        if self.clock() - self._renewed_at >= self.renew_every_s:
            self.renew()

    def release(self) -> None:
        if not self.held:
            return
        self.held = False
        aside = self._move_aside()
        if aside is None:
            return
        if (self._read(aside) or {}).get("token") == self.token:
            with contextlib.suppress(OSError):
                os.unlink(aside)
        else:
            self._put_back(aside)


class Fanout:
    """One supervisor step at a time; :meth:`run` loops until all units finish."""

    def __init__(
        self,
        manifest: Manifest,
        ledger: Ledger,
        ops: Any,
        *,
        clock: Callable[[], float] = time.time,
        image_resolver: Callable[[str], str] | None = None,
        lease: SupervisorLease | None = None,
    ) -> None:
        self.m = manifest
        self.ledger = ledger
        self.ops = ops
        self.clock = clock
        self.lease = lease
        if image_resolver is None:
            from canfar_workload.cluster_config import expand_image

            image_resolver = expand_image
        self.image = image_resolver(manifest.image)
        for unit in manifest.units:
            ledger.units.setdefault(unit.id, UnitState())
        ledger.meta.update(
            {"name": manifest.name, "image": self.image, "total": len(manifest.units)}
        )

    # -- one step -------------------------------------------------------------------

    def cancelled(self) -> bool:
        return self.ledger.cancel_requested()

    def _keepalive(self) -> None:
        """Renew the lease when due, between Skaha calls of a long step.

        Raises :class:`FanoutBusy` when another supervisor took the ledger:
        the step stops there without saving over that supervisor's ledger
        (each launch was saved before Skaha was asked).
        """
        if self.lease is not None:
            self.lease.renew_if_due()

    def step(self) -> dict[str, int]:
        now = self.clock()
        if self.cancelled():
            self._stop_for_cancel()
            return self.ledger.counts()
        units = {u.id: u for u in self.m.units}
        try:
            rows = self._list()
        except Exception as exc:  # noqa: BLE001 — keep state, try again next step
            logger.warning("fanout: Skaha listing failed: %s", exc)
            return self.ledger.counts()
        self._keepalive()
        by_id = {str(r.get("id")): r for r in rows if r.get("id")}
        by_name = {
            str(r.get("name")): r
            for r in rows
            if r.get("id") and str(r.get("status") or "") not in {"Terminating"}
        }

        for uid, st in self.ledger.units.items():
            unit = units.get(uid)
            if unit is None or st.status in {"done", "failed"}:
                continue
            self._keepalive()
            marker = self.m.marker(unit)
            if st.status == "queued" and marker is not None and marker.exists():
                self._finish(uid, st, "done", now, note="done marker present")
                continue
            if st.status == "launching" and not self._resolve_launching(uid, st, by_name, now):
                continue
            if st.status not in {"pending", "running"}:
                continue
            row = by_id.get(st.session_id or "")
            if row is None:
                if marker is not None and marker.exists():
                    self._finish(uid, st, "done", now, note="session gone, marker present")
                    continue
                # Not listed: it may have finished and left the listing between
                # polls. Skaha's record by ID says how it ended, if it has one.
                row = self._lookup(st.session_id)
                if row is None:
                    st.missing_since = st.missing_since or now
                    if now - st.missing_since >= _VANISH_GRACE_S:
                        self._attempt_failed(
                            uid,
                            st,
                            now,
                            "session disappeared from Skaha; how it ended is unknown "
                            "(set done_marker so a finished unit is recognised)",
                        )
                    continue
            st.missing_since = None
            status = str(row.get("status") or "")
            if status in SUCCESS:
                if marker is not None and not marker.exists():
                    self._attempt_failed(uid, st, now, f"{status} but no done marker {marker}")
                else:
                    self._finish(uid, st, "done", now)
                self._delete(st.session_id)
            elif status in FAILURE:
                self._attempt_failed(uid, st, now, self._failure_detail(row))
                self._delete(st.session_id)
            elif status == "Running":
                if st.status != "running":
                    st.status = "running"
                    self.ledger.event(uid, "running", session=st.session_id)
            elif status == "Pending":
                self._check_pending(uid, st, now)

        live = {"launching", "pending", "running"}
        active = sum(1 for s in self.ledger.units.values() if s.status in live)
        pending = sum(1 for s in self.ledger.units.values() if s.status in {"launching", "pending"})
        pool = self.m.pool()
        for unit in self.m.units:
            if active >= self.m.max_active:
                break
            st = self.ledger.units[unit.id]
            if st.status != "queued":
                continue
            if pending >= max(pool.max_pending, 1) and not self.m.shapes()[0].flexible:
                break  # fixed shapes: do not stack more Pending requests
            if self.cancelled():
                break
            self._keepalive()
            if not self._launch(unit, st, now):
                break  # Skaha is refusing or failing: do not try every unit now
            active += 1
            pending += 1
        self.ledger.meta["updated_at"] = round(now, 1)
        self.ledger.save()
        return self.ledger.counts()

    def finished(self) -> bool:
        return all(s.status in {"done", "failed"} for s in self.ledger.units.values())

    def run(
        self,
        *,
        poll_s: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        on_step: Callable[[dict[str, int]], None] | None = None,
        lease: SupervisorLease | None = None,
    ) -> dict[str, int]:
        if lease is not None:
            self.lease = lease
        while True:
            if self.lease is not None:
                self.lease.renew()
            counts = self.step()
            if on_step:
                on_step(counts)
            if self.finished() or self.cancelled():
                return counts
            sleep(poll_s)

    def cancel(self) -> list[str]:
        """Stop this fanout: flag it, delete its live sessions, requeue units.

        Deletes every live ``fo-<name>-*`` session, including ones a running
        supervisor launched but has not saved yet. That supervisor sees the
        flag on its next step and stops; ``array run`` clears the flag.
        """
        self.ledger.request_cancel()
        deleted = self._stop_for_cancel()
        try:
            rows = self._list()
        except Exception as exc:  # noqa: BLE001
            logger.warning("fanout cancel: Skaha listing failed: %s", exc)
            rows = []
        for row in rows:
            sid = str(row.get("id") or "")
            if sid and sid not in deleted and str(row.get("status") or "") not in _GONE:
                self._delete(sid)
                deleted.append(sid)
        return deleted

    def _stop_for_cancel(self) -> list[str]:
        deleted: list[str] = []
        for uid, st in self.ledger.units.items():
            if st.status not in {"launching", "pending", "running"}:
                continue
            if st.session_id:
                self._delete(st.session_id)
                deleted.append(st.session_id)
            if st.status != "launching":
                st.attempts = max(0, st.attempts - 1)  # cancelled, not failed
            st.status, st.session_id = "queued", None
            self.ledger.event(uid, "cancelled")
        self.ledger.save()
        return deleted

    # -- helpers --------------------------------------------------------------------

    def _list(self) -> list[dict[str, Any]]:
        return self.ops.list_headless_sessions(name_prefix=f"{SESSION_PREFIX}{self.m.name}-")

    def _resolve_launching(
        self, uid: str, st: UnitState, by_name: dict[str, dict[str, Any]], now: float
    ) -> bool:
        """A launch the last supervisor did not finish: adopt it by name or requeue.

        Returns True when the unit now has a session to follow.
        """
        row = by_name.get(st.session_name or "")
        if row is not None:
            st.status = "pending"
            st.session_id = str(row.get("id"))
            st.attempts += 1
            self.ledger.event(uid, "adopted", session=st.session_id, name=st.session_name)
            return True
        if now - (st.launched_at or 0) >= _LAUNCH_GRACE_S:
            st.status = "queued"
            self.ledger.event(uid, "launch-lost", name=st.session_name)
        return False

    def _launch(self, unit: Unit, st: UnitState, now: float) -> bool:
        shapes = self.m.shapes()
        shape = shapes[min(st.shape_level, len(shapes) - 1)]
        name = session_name(self.m.name, unit.id, st.attempts + 1)
        # Write-ahead: if this process dies after Skaha accepts the create, the
        # next supervisor finds the session by this name instead of relaunching.
        st.status, st.session_name, st.launched_at = "launching", name, now
        self.ledger.save()
        try:
            launches = self.ops.create_headless(
                name=name,
                image=self.image,
                cores=None if shape.flexible else shape.cores,
                ram=None if shape.flexible else shape.ram_gb,
                gpu=self.m.pool().gpus or None,
                cmd=self.m.cmd,
                args=self.m.unit_args(unit),
                env=self.m.unit_env(unit) or None,
                replicas=1,
            )
        except Exception as exc:  # noqa: BLE001
            st.status = "queued"
            st.last_error = str(exc)[:500]
            self.ledger.event(unit.id, "launch-error", error=st.last_error)
            logger.warning("fanout: launch %s failed: %s", name, exc)
            if getattr(exc, "refused", False):
                st.refused += 1
                if st.refused > self.m.retries:
                    self._finish(unit.id, st, "failed", now, note="Skaha refused the launch")
            return False
        if not launches:
            st.status = "queued"
            st.last_error = "Skaha returned no session"
            return False
        st.status = "pending"
        st.refused = 0
        st.attempts += 1
        st.session_id = launches[0].session_id
        st.session_name = name
        st.launched_at = now
        self.ledger.event(
            unit.id, "launched", session=st.session_id, attempt=st.attempts, shape=shape.describe()
        )
        self.ledger.save()
        return True

    def _check_pending(self, uid: str, st: UnitState, now: float) -> None:
        shapes = self.m.shapes()
        level = min(st.shape_level, len(shapes) - 1)
        shape = shapes[level]
        age = now - (st.launched_at or now)
        if age <= shape.pending_minutes * 60 or level + 1 >= len(shapes):
            return
        self._delete(st.session_id)
        self.ledger.event(
            uid,
            "pending-timeout",
            session=st.session_id,
            shape=shape.describe(),
            next=shapes[level + 1].describe(),
        )
        st.shape_level = level + 1
        st.status, st.session_id = "queued", None
        st.attempts = max(0, st.attempts - 1)  # a Pending timeout is not a failed attempt

    def _lookup(self, sid: str | None) -> dict[str, Any] | None:
        """Skaha's record of one session by ID, or None when it has none."""
        if not sid:
            return None
        try:
            info = self.ops.session_info(sid)
        except Exception as exc:  # noqa: BLE001 — unknown, like a missing record
            logger.info("fanout: no record of %s: %s", sid, exc)
            return None
        return info if isinstance(info, dict) and info.get("status") else None

    def _attempt_failed(self, uid: str, st: UnitState, now: float, detail: str) -> None:
        st.missing_since = None
        st.last_error = detail[:500]
        self.ledger.event(uid, "attempt-failed", session=st.session_id, error=st.last_error)
        if st.attempts > self.m.retries:
            self._finish(uid, st, "failed", now)
        else:
            st.status, st.session_id = "queued", None

    def _finish(self, uid: str, st: UnitState, status: str, now: float, note: str = "") -> None:
        st.status = status
        st.finished_at = now
        self.ledger.event(uid, status, session=st.session_id, note=note or None)

    def _failure_detail(self, row: dict[str, Any]) -> str:
        for key in ("statusMessage", "message", "reason", "exitCode"):
            if row.get(key) not in (None, ""):
                return f"{row.get('status')}: {row[key]}"
        try:
            tail = (self.ops.session_logs(str(row.get("id"))) or "").strip().splitlines()[-5:]
        except Exception:  # noqa: BLE001
            tail = []
        return f"{row.get('status')}: " + (" | ".join(tail) if tail else "no detail")

    def _delete(self, sid: str | None) -> None:
        if not sid:
            return
        try:
            self.ops.destroy(sid)
        except Exception as exc:  # noqa: BLE001
            logger.warning("fanout: delete %s failed: %s", sid, exc)


def default_ledger_dir(name: str, on: str = "sessions") -> Path:
    """``~/.canfar/lab/array/<name>`` (``.../<name>-<on>`` for ray and batch).

    A sessions run started under the old ``fanout`` name keeps its ledger in
    ``~/.canfar/lab/fanout/<name>``; that one is used while it exists.
    """
    base = Path.home() / ".canfar" / "lab"
    if on != "sessions":
        return base / "array" / f"{name}-{on}"
    legacy = base / "fanout" / name
    if (legacy / "ledger.json").exists() and not (base / "array" / name).exists():
        return legacy
    return base / "array" / name

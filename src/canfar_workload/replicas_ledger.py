"""A unit ledger that stays cheap past 100k units: append-only events + snapshots.

``canfar lab run -n`` and :func:`canfar_workload.replicas_ray.ray_map` keep
their progress here. (``canfar lab fanout`` keeps the per-session
:class:`canfar_workload.fanout.Ledger`, which it rewrites every step; that is
fine for the hundreds of sessions Skaha will run at once, not for 100k Ray
tasks.)

Layout of ``<root>``::

    spec.json               the run, as JSON: replicas + command, or a manifest's units
    logs/<unit>.log         each unit's output (the last attempt; at most 1 MB)
    snapshot.json           folded unit states + the byte offset it covers per events file
    events-<writer>.jsonl   one JSON line per unit transition, appended by one writer
    metrics.jsonl           driver samples (nodes, CPUs, in flight), optional
    CANCEL                  stop flag

Every writer (a Ray driver; a later driver resuming the run) appends to its
own events file, so writers never contend for a file and no step rewrites anything
large. A reader folds ``snapshot.json`` and then every events file from the
offset the snapshot recorded for it. Only whole lines are read: a line still
being appended (or torn by a killed writer) is picked up on the next read.

Folding rules, so the events files can be merged in any order:

- ``done`` is final: nothing moves a unit out of it;
- ``failed`` is final for this run, except that :meth:`EventLedger.requeue_failed`
  (``run -n N --retry-failed``) writes a snapshot with those units queued;
- otherwise the latest event of a unit wins (``t``, then file order).

Event line: ``{"t": 1733500000.1, "u": "<unit>", "e": "<event>", ...}`` where
``e`` is ``start``, ``done``, ``fail`` (a failed attempt; the unit may run
again), ``failed`` (out of retries), ``lost`` (the Ray worker or node
died under it; separate budget from ``retries``), ``cancel`` (stopped by
``jobs stop``; the attempt is given back) or ``skip`` (done marker
present). Optional fields: ``a`` attempt, ``l`` lost count, ``n`` node,
``d`` seconds in the command, ``q`` seconds from submit to result, ``x``
error text, ``r`` a small JSON result.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import tempfile
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Stdlib only: this module is shipped to a Ray head and workers that may not
# have canfar-lab installed (see canfar_workload.replicas_runtime).

SNAPSHOT = "snapshot.json"
_EVENTS_RE = re.compile(r"^events-([A-Za-z0-9_.-]+)\.jsonl$")
_TERMINAL = {"done", "failed"}
# Event name -> unit status it leaves behind.
_STATUS_OF = {
    "start": "running",
    "done": "done",
    "skip": "done",
    "fail": "queued",
    "lost": "queued",
    "failed": "failed",
    "requeue": "queued",
    "cancel": "queued",
}


@dataclass
class UnitRecord:
    """What the ledger knows of one unit. Kept small: there may be 100k."""

    status: str = "queued"  # queued | running | done | failed
    attempts: int = 0  # command attempts that started
    lost: int = 0  # attempts lost to a dead worker
    t: float = 0.0  # time of the event that set ``status``
    error: str | None = None
    node: str | None = None
    result: Any = None

    def to_row(self) -> list[Any]:
        row: list[Any] = [self.status, self.attempts, self.lost, round(self.t, 3)]
        if self.error or self.node or self.result is not None:
            row += [self.error, self.node, self.result]
        return row

    @classmethod
    def from_row(cls, row: list[Any]) -> UnitRecord:
        rec = cls(status=row[0], attempts=int(row[1]), lost=int(row[2]), t=float(row[3]))
        if len(row) > 4:
            rec.error, rec.node, rec.result = row[4], row[5], row[6]
        return rec


def atomic_write_text(path: Path, text: str) -> None:
    """Write *text* via a sibling temp file and rename, so readers never see it torn."""
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_bytes(path: Path, data: bytes, *, sync: bool = True) -> None:
    """Write *data* via a sibling temp file and rename (fsync first when *sync*)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            if sync:
                fh.flush()
                os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# -- the run spec: a manifest normalised to JSON, read by drivers and workers ----


def load_spec(root: Path) -> dict[str, Any]:
    """``<root>/spec.json``, written by the client from the manifest."""
    return json.loads((root / "spec.json").read_text(encoding="utf-8"))


def spec_units(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """The units in run order: a manifest's list, or replicas ``0`` .. ``N-1``."""
    if spec.get("replicas") and not spec.get("units"):
        return [{"id": str(i)} for i in range(int(spec["replicas"]))]
    return [u if isinstance(u, dict) else {"id": str(u)} for u in spec.get("units") or []]


def unit_args(spec: dict[str, Any], unit: dict[str, Any]) -> str | None:
    raw = unit.get("args") if unit.get("args") is not None else spec.get("args")
    return str(raw).replace("{unit}", unit["id"]) if raw else None


def unit_env(spec: dict[str, Any], unit: dict[str, Any]) -> dict[str, str]:
    """The unit's environment. A replica also gets what a CANFAR batch replica gets.

    ``CANFAR_REPLICA_INDEX`` (0-based) and ``CANFAR_REPLICA_COUNT``, plus the
    older 1-based ``REPLICA_ID`` and ``REPLICA_COUNT``, so a script written for
    ``canfar create batch`` (and the ``canfar.helpers.distributed`` helpers)
    runs unchanged.
    """
    env = {**(spec.get("env") or {}), **(unit.get("env") or {})}
    out = {str(k): str(v).replace("{unit}", unit["id"]) for k, v in env.items()}
    if spec.get("replicas") and not spec.get("units"):
        count = str(int(spec["replicas"]))
        out.update(
            CANFAR_REPLICA_INDEX=unit["id"],
            CANFAR_REPLICA_COUNT=count,
            REPLICA_ID=str(int(unit["id"]) + 1),
            REPLICA_COUNT=count,
        )
    return out


def unit_argv(spec: dict[str, Any], unit: dict[str, Any]) -> list[str]:
    """The command of one unit: ``cmd`` then ``args`` split like a shell would."""
    import shlex

    argv = shlex.split(spec.get("cmd") or "")
    args = unit_args(spec, unit)
    if args:
        argv += shlex.split(args)
    if not argv:
        raise ValueError("the manifest needs cmd (and args) to run units outside sessions")
    return argv


def unit_marker(spec: dict[str, Any], unit: dict[str, Any]) -> Path | None:
    marker = spec.get("done_marker")
    return Path(str(marker).replace("{unit}", unit["id"])) if marker else None


LOGS_DIR = "logs"
MAX_LOG_BYTES = 1 << 20


def unit_log(root: Path, uid: str) -> Path:
    """Where the unit's output goes: ``<root>/logs/<unit>.log``."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", uid) or "_"
    return Path(root) / LOGS_DIR / f"{safe}.log"


def run_command(
    argv: list[str],
    env: dict[str, str],
    timeout: float | None = None,
    *,
    cwd: str | None = None,
    log: str | Path | None = None,
) -> dict[str, Any]:
    """Run one unit's command here. Returns rc, start/end times and the output's tail.

    *cwd* is used when it exists on this node (a folder on /arc); otherwise
    the command runs where the worker is (the Ray job's working_dir copy).
    *log* receives the output (its last :data:`MAX_LOG_BYTES`).
    """
    import subprocess

    t0 = time.time()
    where = cwd if cwd and os.path.isdir(cwd) else None
    try:
        proc = subprocess.Popen(  # noqa: S603 — the run's own command
            argv,
            env={**os.environ, **env},
            cwd=where,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
    except OSError as exc:
        out, rc = str(exc).encode(), 127
    else:
        try:
            out, _ = proc.communicate(timeout=timeout)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            proc.kill()
            out, _ = proc.communicate()
            rc, out = -9, (out or b"") + f"\ntimed out after {timeout}s".encode()
    out = out or b""
    if log:
        with contextlib.suppress(OSError):
            atomic_write_bytes(Path(log), out[-MAX_LOG_BYTES:], sync=False)
    tail = out.decode("utf-8", "replace").strip().splitlines()[-5:]
    return {"rc": rc, "t0": t0, "t1": time.time(), "tail": " | ".join(tail)[-500:]}


def writer_id(prefix: str) -> str:
    """A writer name unique to this process: ``<prefix>-<host>-<pid>``."""
    host = re.sub(r"[^A-Za-z0-9_.-]+", "-", socket.gethostname())[:40] or "host"
    return f"{prefix}-{host}-{os.getpid()}"


@dataclass
class EventLedger:
    """Read side (fold) and write side (append) of a replica run's ledger."""

    root: Path
    units: dict[str, UnitRecord] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)
    offsets: dict[str, int] = field(default_factory=dict)
    _fh: Any = None
    _writer: str | None = None
    _only: set[str] | None = None

    def __post_init__(self) -> None:
        self.root = Path(self.root)

    # -- read -------------------------------------------------------------------

    @property
    def snapshot_path(self) -> Path:
        return self.root / SNAPSHOT

    def events_files(self) -> list[Path]:
        try:
            names = sorted(p.name for p in self.root.iterdir() if _EVENTS_RE.match(p.name))
        except FileNotFoundError:
            return []
        return [self.root / n for n in names]

    def load(self, unit_ids: Iterable[str] = (), *, only: bool = False) -> EventLedger:
        """Fold the snapshot and every events file; *unit_ids* start as queued.

        With *only*, units not in *unit_ids* are left out: a run folder reused
        with fewer replicas does not count the old run's extra ones.
        """
        unit_ids = list(unit_ids)
        self.units = {}
        self.offsets = {}
        self._only = set(unit_ids) if only else None
        try:
            data = json.loads(self.snapshot_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        self.meta = dict(data.get("meta") or {})
        self.offsets = {str(k): int(v) for k, v in (data.get("offsets") or {}).items()}
        for uid, row in (data.get("units") or {}).items():
            if self._only is None or uid in self._only:
                self.units[uid] = UnitRecord.from_row(row)
        for uid in unit_ids:
            self.units.setdefault(uid, UnitRecord())
        self.refresh()
        return self

    def refresh(self) -> int:
        """Apply events appended since the last fold. Returns how many."""
        n = 0
        for path in self.events_files():
            start = self.offsets.get(path.name, 0)
            try:
                with path.open("rb") as fh:
                    fh.seek(start)
                    chunk = fh.read()
            except FileNotFoundError:
                continue
            end = chunk.rfind(b"\n")
            if end < 0:
                continue
            for raw in chunk[: end + 1].splitlines():
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue  # a torn line from a killed writer
                if isinstance(ev, dict):
                    self.apply(ev)
                    n += 1
            self.offsets[path.name] = start + end + 1
        return n

    def apply(self, ev: dict[str, Any]) -> None:
        uid = str(ev.get("u") or "")
        kind = str(ev.get("e") or "")
        status = _STATUS_OF.get(kind)
        if not uid or status is None:
            return
        if self._only is not None and uid not in self._only:
            return
        rec = self.units.setdefault(uid, UnitRecord())
        t = float(ev.get("t") or 0.0)
        if kind == "requeue":
            if rec.status == "failed":
                rec.status, rec.attempts, rec.lost, rec.error, rec.t = "queued", 0, 0, None, t
            return
        if rec.status in _TERMINAL:
            return
        if kind == "start":
            rec.attempts = max(rec.attempts, int(ev.get("a") or rec.attempts + 1))
        elif kind in {"lost", "cancel"} and "a" in ev:
            rec.attempts = int(ev["a"])  # a lost or cancelled attempt is given back
        if "l" in ev:
            rec.lost = max(rec.lost, int(ev["l"]))
        if t < rec.t and status not in _TERMINAL:
            return  # an older event from another writer; a newer one already applied
        rec.status, rec.t = status, t
        if "x" in ev:
            rec.error = str(ev["x"])[:500] if ev["x"] else None
        if "n" in ev:
            rec.node = ev["n"]
        if "r" in ev:
            rec.result = ev["r"]

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for rec in self.units.values():
            out[rec.status] = out.get(rec.status, 0) + 1
        return out

    def pending(self, order: Iterable[str]) -> list[str]:
        """Unit ids in *order* that are not done or failed."""
        return [u for u in order if self.units.get(u, UnitRecord()).status not in _TERMINAL]

    # -- write ------------------------------------------------------------------

    def open_writer(self, name: str) -> None:
        """Append from now on to ``events-<name>.jsonl`` (one writer per file)."""
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            raise ValueError(f"writer name {name!r}: letters, digits, _ . - only")
        self.root.mkdir(parents=True, exist_ok=True)
        self.close()
        self._writer = name
        self._fh = (self.root / f"events-{name}.jsonl").open("a", encoding="utf-8")

    def write(self, uid: str, kind: str, *, flush: bool = True, **extra: Any) -> dict[str, Any]:
        """Append one event (and apply it here). Fields that are None are left out."""
        if self._fh is None:
            raise RuntimeError("open_writer() first")
        ev: dict[str, Any] = {"t": round(time.time(), 3), "u": uid, "e": kind}
        ev.update({k: v for k, v in extra.items() if v is not None})
        self._fh.write(json.dumps(ev, separators=(",", ":"), default=str) + "\n")
        if flush:
            self._fh.flush()
        self.apply(ev)
        return ev

    def flush(self) -> None:
        if self._fh is not None:
            self._fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(self._fh.fileno())

    def close(self) -> None:
        if self._fh is not None:
            with contextlib.suppress(OSError):
                self._fh.close()
        self._fh = None

    def snapshot(self) -> None:
        """Write ``snapshot.json``: every unit's state and the offsets it covers.

        Call it after :meth:`refresh` (and :meth:`flush` of this writer), so
        what it records is what was folded. Atomic (temp file + rename).
        """
        self.flush()
        self.refresh()
        self.root.mkdir(parents=True, exist_ok=True)
        self.meta["snapshot_at"] = round(time.time(), 3)
        body = {
            "meta": self.meta,
            "offsets": self.offsets,
            "units": {uid: rec.to_row() for uid, rec in self.units.items()},
        }
        atomic_write_text(self.snapshot_path, json.dumps(body, separators=(",", ":")))

    def requeue_failed(self) -> int:
        """Put failed units back in the queue (a fresh retry budget). Returns how many."""
        failed = [uid for uid, rec in self.units.items() if rec.status == "failed"]
        for uid in failed:
            self.apply({"t": time.time(), "u": uid, "e": "requeue"})
        if failed:
            self.snapshot()
        return len(failed)

    # -- cancel flag --------------------------------------------------------------

    @property
    def cancel_path(self) -> Path:
        return self.root / "CANCEL"

    def request_cancel(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.cancel_path.write_text(f"{time.time():.3f}\n", encoding="utf-8")

    def clear_cancel(self, before: float | None = None) -> None:
        """Remove the stop flag; with *before*, only one written before that time."""
        if before is not None:
            try:
                asked = float(self.cancel_path.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                asked = 0.0
            if asked >= before:
                return
        self.cancel_path.unlink(missing_ok=True)

    def cancel_requested(self) -> bool:
        return self.cancel_path.exists()

    # -- metrics ------------------------------------------------------------------

    def metric(self, **values: Any) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"t": round(time.time(), 3), **values}, separators=(",", ":"))
        with (self.root / "metrics.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def metrics(self) -> Iterator[dict[str, Any]]:
        path = self.root / "metrics.jsonl"
        if not path.exists():
            return
        with path.open(encoding="utf-8") as fh:
            for line in fh:
                with contextlib.suppress(ValueError):
                    yield json.loads(line)

    def events(self) -> Iterator[dict[str, Any]]:
        """Every event in every file (for reports; not folded)."""
        for path in self.events_files():
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    if line.endswith("\n"):
                        with contextlib.suppress(ValueError):
                            yield json.loads(line)

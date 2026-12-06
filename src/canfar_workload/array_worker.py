"""One batch replica of ``canfar lab array run --on batch``: run my stripe of units.

A CANFAR batch session runs this in every replica::

    python3 -m canfar_workload.array_worker --ledger DIR --plan plan-<run>.json

(``canfar lab array worker`` is the same thing.) The replica takes the units
of the plan at positions ``index, index + count, ...`` where index and count
come from ``CANFAR_REPLICA_INDEX`` / ``CANFAR_REPLICA_COUNT``. The plan is
the list of units that were not done when the batch was launched, frozen, so
replicas that start at different times agree on the stripes. A unit that is
done by the time its turn comes (an earlier batch, a done marker) is skipped.

Each replica appends to its own ``events-r<index>-<host>-<pid>.jsonl``, so
replicas never write the same file. A failed command runs again here up to
the manifest's ``retries``. A replica that is preempted (SIGTERM) records the
units it was running as ``lost`` and exits; Kubernetes may restart it, and a
restart re-reads the ledger and carries on with what is not done. Batch has
no per-replica retry of its own: units a dead replica never reached stay
queued until the next ``array run --on batch``.

Stdlib only, like :mod:`canfar_workload.array_ledger`: the client copies both
next to the ledger and points ``PYTHONPATH`` at them, so any image with
``python3`` can be a replica.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

try:
    from canfar_workload.array_ledger import (
        EventLedger,
        load_spec,
        run_command,
        spec_units,
        stop_live,
        unit_argv,
        unit_env,
        unit_marker,
        writer_id,
    )
except ImportError:  # pragma: no cover - flat copy
    from array_ledger import (  # type: ignore[no-redef]
        EventLedger,
        load_spec,
        run_command,
        spec_units,
        stop_live,
        unit_argv,
        unit_env,
        unit_marker,
        writer_id,
    )


def stripe(plan: list[str], index: int, count: int) -> list[str]:
    if count < 1 or not 0 <= index < count:
        raise ValueError(f"replica index {index} of {count}")
    return plan[index::count]


def run_stripe(
    root: Path,
    plan: list[str],
    *,
    index: int,
    count: int,
    parallel: int | None = None,
    stop: threading.Event | None = None,
) -> dict[str, int]:
    """Run this replica's units; return counts of what this replica did."""
    spec = load_spec(root)
    by_id = {u["id"]: u for u in spec_units(spec)}
    retries = int(spec.get("retries", 1))
    timeout = (spec.get("batch") or {}).get("timeout_s")
    parallel = parallel or int((spec.get("batch") or {}).get("parallel") or 1)
    mine = [u for u in stripe(plan, index, count) if u in by_id]
    led = EventLedger(root).load()
    led.open_writer(writer_id(f"r{index}"))
    stop = stop or threading.Event()
    done = {"done": 0, "failed": 0, "skipped": 0, "lost": 0}
    lock = threading.Lock()

    def one(uid: str) -> None:
        unit = by_id[uid]
        marker = unit_marker(spec, unit)
        with lock:
            led.refresh()
            rec = led.units.get(uid)
            if rec is not None and rec.status in {"done", "failed"}:
                done["skipped"] += 1
                return
            if marker is not None and marker.exists():
                led.write(uid, "skip")
                done["skipped"] += 1
                return
            attempt = (rec.attempts if rec else 0) + 1
        while not stop.is_set():
            with lock:
                led.write(uid, "start", a=attempt, n=os.environ.get("HOSTNAME"))
            out = run_command(unit_argv(spec, unit), unit_env(spec, unit), timeout)
            if stop.is_set():
                with lock:
                    rec = led.units.get(uid)
                    led.write(
                        uid,
                        "lost",
                        a=attempt - 1,
                        l=(rec.lost if rec else 0) + 1,
                        x="replica stopped (preempted or cancelled)",
                    )
                    done["lost"] += 1
                return
            rc, tail = out["rc"], out["tail"]
            if rc == 0 and marker is not None and not marker.exists():
                rc, tail = 2, f"exited 0 but wrote no done marker {marker}"
            d = round(out["t1"] - out["t0"], 3)
            with lock:
                if rc == 0:
                    led.write(uid, "done", d=d)
                    done["done"] += 1
                    return
                final = attempt > retries
                led.write(uid, "failed" if final else "fail", d=d, x=f"rc {rc}: {tail}")
                if final:
                    done["failed"] += 1
                    return
            attempt += 1

    try:
        with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
            todo = list(mine)
            running: set[Future[None]] = set()
            while todo or running:
                while todo and len(running) < parallel and not stop.is_set():
                    if led.cancel_requested():
                        stop.set()
                        break
                    running.add(pool.submit(one, todo.pop(0)))
                if stop.is_set():
                    todo.clear()
                if running:
                    finished, running = wait(running, timeout=5, return_when=FIRST_COMPLETED)
                    for fut in finished:
                        fut.result()
    finally:
        led.flush()
        led.close()
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="canfar lab array: one batch replica")
    parser.add_argument("--ledger", required=True)
    parser.add_argument("--plan", required=True, help="plan file in the ledger dir")
    parser.add_argument("--index", type=int, default=None)
    parser.add_argument("--count", type=int, default=None)
    parser.add_argument("--parallel", type=int, default=None)
    ns = parser.parse_args(argv)
    index = ns.index if ns.index is not None else int(os.environ.get("CANFAR_REPLICA_INDEX", "0"))
    count = ns.count if ns.count is not None else int(os.environ.get("CANFAR_REPLICA_COUNT", "1"))
    root = Path(ns.ledger)
    plan_path = Path(ns.plan) if os.path.isabs(ns.plan) else root / ns.plan
    plan = json.loads(plan_path.read_text(encoding="utf-8"))["units"]

    stop = threading.Event()

    def on_term(signum: int, _frame: Any) -> None:
        print(f"replica {index}: signal {signum}; stopping", flush=True)
        stop.set()
        stop_live()

    signal.signal(signal.SIGTERM, on_term)
    t0 = time.time()
    print(f"replica {index}/{count}: {len(stripe(plan, index, count))} units", flush=True)
    counts = run_stripe(root, plan, index=index, count=count, parallel=ns.parallel, stop=stop)
    print(f"replica {index}/{count}: {counts} in {time.time() - t0:.0f}s", flush=True)
    if stop.is_set() and counts.get("lost"):
        return 143
    return 1 if counts.get("failed") else 0


if __name__ == "__main__":
    sys.exit(main())

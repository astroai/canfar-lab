"""Test 1a: many small tasks with plain ``@ray.remote`` and a bounded window.

The short example for people who write Python. The whole pattern is::

    @ray.remote(num_cpus=1)
    def task(unit):
        return work(unit)

    pending, results = [], []
    for unit in units:
        if len(pending) >= WINDOW:                     # never more than WINDOW in flight
            done, pending = ray.wait(pending, num_returns=1)
            results += ray.get(done)
        pending.append(task.remote(unit))
    results += ray.get(pending)

Everything else in this file is measurement: submit and finish time of each
task, and the cluster's nodes every 5 s.

    python t1_remote.py                      # 400 units on a local Ray
    canfar lab run t1_remote.py -- --canfar --root /arc/projects/<p>/ray-demo   # 100k
"""

from __future__ import annotations

import json
import time

import common
from work import work

WINDOW = 2000


def main() -> None:
    args = common.parser(__doc__.splitlines()[0]).parse_args()
    n = args.n or (100_000 if args.canfar else 400)
    root = common.root_dir(args)
    out = root / f"t1-remote{args.tag}"
    out.mkdir(parents=True, exist_ok=True)
    ray = common.connect(args)

    @ray.remote(num_cpus=1, max_retries=3)  # Ray reruns tasks lost with a worker
    def task(unit: str) -> dict:
        t0 = time.time()
        res = work(unit)
        res["t_start"], res["t_end"] = t0, time.time()
        return res

    units = [f"t{i:06d}" for i in range(n)]
    submitted: dict[object, tuple[str, float]] = {}
    pending: list[object] = []
    t_begin = time.time()
    first = None
    with (
        (out / "tasks.jsonl").open("w") as fh,
        common.NodeSampler(out / "nodes.jsonl", extra=lambda: {"in_flight": len(pending)}),
    ):

        def collect(refs: list[object]) -> None:
            nonlocal first
            now = time.time()
            for ref, res in zip(refs, ray.get(refs), strict=True):
                unit, t_sub = submitted.pop(ref)
                first = first or now
                res.update(t_submit=round(t_sub, 4), t_result=round(now, 4))
                fh.write(json.dumps(res) + "\n")

        def drain() -> None:
            nonlocal pending
            done, pending = ray.wait(pending, num_returns=1)  # block for one
            more, pending = ray.wait(pending, num_returns=len(pending), timeout=0)  # + all ready
            collect(done + more)

        for unit in units:
            if len(pending) >= WINDOW:
                drain()
            ref = task.remote(unit)
            submitted[ref] = (unit, time.time())
            pending.append(ref)
        while pending:
            drain()
    t_end = time.time()
    summary = {
        "test": "t1-remote",
        "units": n,
        "window": WINDOW,
        "wall_s": round(t_end - t_begin, 2),
        "first_result_s": round((first or t_end) - t_begin, 2),
        "tasks_per_s": round(n / (t_end - t_begin), 1),
        "where": "canfar" if args.canfar else "local",
    }
    common.write_json(out / "summary.json", summary)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()

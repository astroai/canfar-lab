"""Test 1b: the same tasks through canfar-lab's ``ray_array`` (ledger, retries, resume).

``ray_array`` adds what the bare loop in ``t1_remote.py`` leaves out: an
append-only ledger on /arc (stop it and run it again: done units are
skipped), retries for failures, a separate budget for work lost with a
worker, and node/throughput samples in ``<ledger>/metrics.jsonl``.

    python t1_array.py                       # 400 units on a local Ray
    canfar lab run t1_array.py -- --canfar --root /arc/projects/<p>/ray-demo   # 100k

The CLI does the same for a command, with the driver as a Ray job
(``python prepare.py`` prints the exact commands)::

    canfar lab array run -n 400 python3 work.py --out runs/out/t1ray
"""

from __future__ import annotations

import json
import time

import common
from work import work

from canfar_workload.array_ray import ray_array


def main() -> None:
    args = common.parser(__doc__.splitlines()[0]).parse_args()
    n = args.n or (100_000 if args.canfar else 400)
    root = common.root_dir(args)
    ledger = root / f"t1-array{args.tag}"
    common.connect(args)
    units = [f"t{i:06d}" for i in range(n)]
    t0 = time.time()
    counts = ray_array(
        work,
        units,
        ledger=ledger,
        max_in_flight=2000,
        num_cpus=1,
        retries=1,
        lost_retries=3,
        metrics_every_s=5,
        on_progress=lambda c: print(time.strftime("%H:%M:%S"), c, flush=True),
    )
    summary = {
        "test": "t1-array",
        "units": n,
        "wall_s": round(time.time() - t0, 2),
        "counts": counts,
        "where": "canfar" if args.canfar else "local",
    }
    common.write_json(ledger / "summary.json", summary)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()

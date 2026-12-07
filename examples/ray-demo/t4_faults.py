"""Test 4: lose a worker mid-run, watch the work come back, then watch the cluster empty.

``run`` (the driver) runs N two-second tasks through ``ray_map`` and
samples nodes every 5 s. A task lost with its worker comes back as a
``lost`` event in the ledger and runs again (its own budget,
``lost_retries``, apart from ``retries``). After the last task it keeps
sampling until no worker is left (the autoscaler's idle timeout) or
``--watch`` seconds pass.

``kill`` (from your own session, on CANFAR) deletes ONE worker session of
YOUR demo cluster: only a session named ``ray-as-<your cluster>-...`` that
the cluster's autoscaler started. It never touches any other session.

    # locally: a 3-node Ray on this machine; one node is removed mid-run
    python t4_faults.py run

    # on CANFAR: start the driver, wait for workers, then kill one
    canfar lab run t4_faults.py -- run --canfar --root /arc/projects/<p>/ray-demo --watch 900
    python t4_faults.py kill --root /arc/projects/<p>/ray-demo     # in another terminal
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import common


def two_seconds(unit: str) -> dict:
    import socket

    t0 = time.time()
    x = 0.0
    while time.time() - t0 < 2.0:
        x += sum(i * i for i in range(2000))
    return {"host": socket.gethostname(), "d": round(time.time() - t0, 3)}


def run(args, root: Path) -> None:
    from canfar_workload.replicas_ray import ray_map

    out = root / "t4"
    out.mkdir(parents=True, exist_ok=True)
    n = args.n or (3000 if args.canfar else 240)
    local_cluster = None
    if args.canfar:
        ray = common.connect(args)
    else:
        import ray
        from ray.cluster_utils import Cluster

        local_cluster = Cluster(
            initialize_head=True,
            head_node_args={"num_cpus": 0, "include_dashboard": False},
        )
        for _ in range(3):
            local_cluster.add_node(num_cpus=2)
        ray.init(address=local_cluster.address, log_to_driver=False)
        local_cluster.wait_for_nodes()
    ledger = root / f"t4-ledger{args.tag}"
    units = [f"f{i:05d}" for i in range(n)]
    kill_at = None

    def local_kill() -> None:
        """Locally: remove one worker node once a third of the work is done."""
        nonlocal kill_at
        from canfar_workload.replicas_ledger import EventLedger

        while True:
            time.sleep(1)
            led = EventLedger(ledger).load()
            if led.counts().get("done", 0) >= n // 3:
                break
        victim = local_cluster.list_all_nodes()[1]
        kill_at = time.time()
        local_cluster.remove_node(victim, allow_graceful=False)
        common.write_json(out / "kill.json", {"t": kill_at, "what": "local raylet removed"})
        print(time.strftime("%H:%M:%S"), "removed one worker node", flush=True)

    if local_cluster is not None:
        threading.Thread(target=local_kill, daemon=True).start()
    t0 = time.time()
    with common.NodeSampler(out / "nodes.jsonl", every_s=5):
        counts = ray_map(
            two_seconds,
            units,
            ledger=ledger,
            num_cpus=1,
            retries=0,
            lost_retries=3,
            max_in_flight=500,
            on_progress=lambda c: print(time.strftime("%H:%M:%S"), c, flush=True),
        )
        t_done = time.time()
        # Scale-down: keep sampling until the autoscaler has removed every worker.
        deadline = t_done + (args.watch if args.canfar else 0)
        while time.time() < deadline:
            alive = [
                x for x in ray.nodes() if x.get("Alive") and (x.get("Resources") or {}).get("CPU")
            ]
            if not alive:
                break
            time.sleep(10)
        t_empty = time.time() if args.canfar else None
    from canfar_workload.replicas_ledger import EventLedger

    events = list(EventLedger(ledger).events())
    lost = [e for e in events if e.get("e") == "lost"]
    summary = {
        "test": "t4-faults",
        "units": n,
        "counts": counts,
        "wall_s": round(t_done - t0, 1),
        "lost_events": len(lost),
        "units_lost": len({e["u"] for e in lost}),
        "lost_errors": sorted({str(e.get("x", ""))[:80] for e in lost})[:5],
        "workers_empty_after_s": round(t_empty - t_done, 1) if t_empty else None,
        "where": "canfar" if args.canfar else "local (3-node Ray on one machine)",
    }
    common.write_json(out / "summary.json", summary)
    print(json.dumps(summary))
    if local_cluster is not None:
        ray.shutdown()
        local_cluster.shutdown()


def kill(args, root: Path) -> None:
    """Delete one Running worker session of this user's demo cluster (and nothing else)."""
    from canfar_workload.autoscaler import autoscaler_worker_prefix, is_worker_name
    from canfar_workload.canfar_ops import CanfarOps
    from canfar_workload.cluster_config import active_cluster_name

    cluster = args.cluster or active_cluster_name()
    if not cluster:
        raise SystemExit("no active cluster here; pass --cluster NAME")
    ops = CanfarOps()
    rows = ops.list_headless_sessions(name_prefix=autoscaler_worker_prefix(cluster))
    mine = [
        r
        for r in rows
        if is_worker_name(str(r.get("name")), cluster) and str(r.get("status")) == "Running"
    ]
    if not mine:
        raise SystemExit(f"cluster {cluster} has no Running worker session to kill")
    victim = sorted(mine, key=lambda r: str(r.get("startTime") or ""))[0]
    print(f"deleting worker {victim['name']} ({victim['id']}) of cluster {cluster}")
    if not args.yes and input("type the session id to confirm: ").strip() != str(victim["id"]):
        raise SystemExit("not confirmed; nothing deleted")
    ops.destroy(str(victim["id"]))
    common.write_json(
        root / "t4" / "kill.json",
        {
            "t": time.time(),
            "what": "worker session deleted",
            "cluster": cluster,
            "session": victim["id"],
            "name": victim["name"],
        },
    )


def main() -> None:
    p = common.parser(__doc__.splitlines()[0])
    p.add_argument("action", choices=["run", "kill"])
    p.add_argument("--watch", type=float, default=900, help="run: s to wait for scale-down")
    p.add_argument("--cluster", default=None, help="kill: cluster name (default: active)")
    p.add_argument("--yes", action="store_true", help="kill: do not ask to confirm")
    args = p.parse_args()
    root = common.root_dir(args)
    (run if args.action == "run" else kill)(args, root)


if __name__ == "__main__":
    main()

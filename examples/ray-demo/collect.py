"""Collect every demo's measurements under ``--root`` into ``<root>/results``.

Writes ``summary.json`` (one block per test), CSV tables, PNG plots and a
self-contained ``report.html``. Missing tests are skipped, so run it after
any subset.

    python collect.py --root runs

Per-task overhead, the number the comparison turns on, is reported three ways
(seconds, medians over tasks):

- ``start_latency``: submit until the work starts. For Ray tasks of the
  first wave (before the cluster is full); for sessions, launch request until
  the command starts in the session.
- ``return_latency``: work ends until the driver (or supervisor) knows. For
  sessions this includes the supervisor's poll interval.
- ``overhead_per_task``: CPU-seconds the cluster had and did not spend in
  the work, per task: ``(sum over samples of CPUs * dt - sum of work) / N``.
  It includes scale-up and the tail, so it is a whole-run figure.
"""

from __future__ import annotations

import base64
import contextlib
import csv
import html
import json
import statistics as st
from pathlib import Path
from typing import Any

import common


def _jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text().splitlines():
        with contextlib.suppress(ValueError):
            rows.append(json.loads(line))
    return rows


def _csv(path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with path.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def _med(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(st.median(xs), 3) if xs else None


def _cpu_seconds(nodes: list[dict], t0: float, t1: float) -> float:
    """Integral of worker CPUs over [t0, t1] from node samples (step function)."""
    pts = sorted((r["t"], r.get("cpus", 0)) for r in nodes)
    if not pts:
        return 0.0
    # Hold the first sample back to t0 and the last one out to t1.
    pts = [(min(t0, pts[0][0]), pts[0][1]), *pts, (max(t1, pts[-1][0]), pts[-1][1])]
    total = 0.0
    for (ta, ca), (tb, _) in zip(pts, pts[1:], strict=False):
        a, b = max(ta, t0), min(tb, t1)
        if b > a:
            total += ca * (b - a)
    return total


def _rate(times: list[float], t0: float, bins: int = 60) -> list[dict]:
    if not times:
        return []
    span = max(times) - t0
    width = max(span / bins, 1.0)
    counts: dict[int, int] = {}
    for t in times:
        counts[int((t - t0) // width)] = counts.get(int((t - t0) // width), 0) + 1
    return [
        {"t_s": round((i + 0.5) * width, 1), "tasks_per_s": round(c / width, 2)}
        for i, c in sorted(counts.items())
    ]


# -- test 1 -------------------------------------------------------------------------


def t1_remote(root: Path) -> dict | None:
    d = root / "t1-remote"
    tasks = _jsonl(d / "tasks.jsonl")
    if not tasks:
        return None
    nodes = _jsonl(d / "nodes.jsonl")
    t0 = min(t["t_submit"] for t in tasks)
    t1 = max(t["t_result"] for t in tasks)
    cpus_first = nodes[0]["cpus"] if nodes else 1
    first_wave = sorted(tasks, key=lambda t: t["t_submit"])[: max(int(cpus_first), 1)]
    work = sum(t["d"] for t in tasks)
    return {
        "mode": "Python @ray.remote, bounded window",
        "units": len(tasks),
        "wall_s": round(t1 - t0, 1),
        "first_result_s": round(min(t["t_result"] for t in tasks) - t0, 2),
        "tasks_per_s": round(len(tasks) / (t1 - t0), 2),
        "work_s_median": _med([t["d"] for t in tasks]),
        "start_latency_s": _med([t["t_start"] - t["t_submit"] for t in first_wave]),
        "return_latency_s": _med([t["t_result"] - t["t_end"] for t in tasks]),
        "overhead_per_task_s": round((_cpu_seconds(nodes, t0, t1) - work) / len(tasks), 3)
        if nodes
        else None,
        "max_nodes": max((n["nodes"] for n in nodes), default=None),
        "max_cpus": max((n["cpus"] for n in nodes), default=None),
        "_rate": _rate([t["t_result"] for t in tasks], t0),
        "_nodes": [
            {"t_s": round(n["t"] - t0, 1), "workers": n["workers"], "cpus": n["cpus"]}
            for n in nodes
        ],
    }


def _outputs(out_dir: Path) -> dict[str, dict]:
    """work.py's output per unit: t_start (process start), d (work seconds)."""
    rows: dict[str, dict] = {}
    if out_dir.exists():
        for p in out_dir.glob("*.json"):
            with contextlib.suppress(ValueError, KeyError):
                r = json.loads(p.read_text())
                rows[p.stem] = {"t_start": float(r["t_start"]), "d": float(r["d"])}
    return rows


def _peak(rows: list[dict]) -> int | None:
    """Most units running at once, from their (t_start, t_start + d) intervals."""
    edges = sorted([(r["t_start"], 1) for r in rows] + [(r["t_start"] + r["d"], -1) for r in rows])
    peak = now = 0
    for _, step in edges:
        now += step
        peak = max(peak, now)
    return peak or None


def t1_outputs(root: Path, name: str, mode: str) -> dict | None:
    """A run known only by its outputs and when it was submitted (a CANFAR batch)."""
    stamp = root / "out" / f"{name}.submitted"
    rows = list(_outputs(root / "out" / name).values())
    if not rows or not stamp.exists():
        return None
    t0 = float(stamp.read_text().split()[0])
    ends = [r["t_start"] + r["d"] for r in rows]
    t1 = max(ends)
    return {
        "mode": mode,
        "units": len(rows),
        "wall_s": round(t1 - t0, 1),
        "first_result_s": round(min(ends) - t0, 2),
        "tasks_per_s": round(len(rows) / (t1 - t0), 3),
        "work_s_median": _med([r["d"] for r in rows]),
        "start_latency_s": round(min(r["t_start"] for r in rows) - t0, 2),
        "peak_running": _peak(rows),
        "_rate": _rate(ends, t0),
    }


def t1_ledger(root: Path, name: str, mode: str, out_dir: Path | None = None) -> dict | None:
    """A ray_array / canfar lab array run from its ledger events (+ command outputs)."""
    from canfar_workload.array_ledger import EventLedger

    led_dir = root / name
    if not (led_dir / "events-driver.jsonl").exists():
        return None
    led = EventLedger(led_dir)
    events = [e for e in led.events() if e.get("u")]
    starts = {e["u"]: e["t"] for e in events if e["e"] == "start"}
    done = [e for e in events if e["e"] == "done" and "q" in e]
    if not done:
        return None
    nodes = list(led.metrics())
    t0 = min(starts.values())
    t1 = max(e["t"] for e in done)
    cpus_first = next((n["cpus"] for n in nodes if n.get("cpus")), 1)
    first = sorted(done, key=lambda e: e["t"] - e["q"])[: max(int(cpus_first), 1)]
    # For command units the ledger's d is the whole process; the command's
    # own work time is in its output JSON.
    inner: dict[str, float] = {}
    if out_dir and out_dir.exists():
        for p in out_dir.glob("*.json"):
            with contextlib.suppress(ValueError, KeyError):
                inner[p.stem] = json.loads(p.read_text())["d"]
    work = sum(inner.get(e["u"], e["d"]) for e in done)
    res = {
        "mode": mode,
        "units": len(done),
        "wall_s": round(t1 - t0, 1),
        "first_result_s": round(min(e["t"] for e in done) - t0, 2),
        "tasks_per_s": round(len(done) / (t1 - t0), 2),
        "work_s_median": _med([inner.get(e["u"], e["d"]) for e in done]),
        "start_latency_s": _med([e["w"] for e in first]),
        "return_latency_s": _med([e["q"] - e["w"] - e["d"] for e in done]),
        "overhead_per_task_s": round((_cpu_seconds(nodes, t0, t1) - work) / len(done), 3)
        if nodes
        else None,
        "max_nodes": max((n["nodes"] for n in nodes), default=None),
        "max_cpus": max((n["cpus"] for n in nodes), default=None),
        "lost": sum(1 for e in events if e["e"] == "lost"),
        "_rate": _rate([e["t"] for e in done], t0),
        "_nodes": [
            {"t_s": round(n["t"] - t0, 1), "workers": n.get("workers"), "cpus": n.get("cpus")}
            for n in nodes
        ],
    }
    if inner:
        res["process_s_median"] = _med([e["d"] for e in done])
    if out_dir:
        res["peak_running"] = _peak(list(_outputs(out_dir).values()))
    return res


def t1_sessions(root: Path) -> dict | None:
    """``canfar lab fanout``: one session per unit (its ledger.json + each unit's output)."""
    for led_path in [
        root / "t1-h2h-sessions" / "ledger.json",
        Path.home() / ".canfar/lab/fanout/t1h2hsess/ledger.json",
    ]:
        if led_path.exists():
            break
    else:
        return None
    units = json.loads(led_path.read_text())["units"]
    out = root / "out" / "t1h2hsess"
    rows = []
    for uid, s in units.items():
        p = out / f"{uid}.json"
        if s.get("status") != "done" or not p.exists() or not s.get("launched_at"):
            continue
        r = json.loads(p.read_text())
        rows.append(
            {
                "unit": uid,
                "launched": s["launched_at"],
                "finished": s["finished_at"],
                "t_start": r["t_start"],
                "d": r["d"],
                "attempts": s.get("attempts"),
            }
        )
    if not rows:
        return None
    t0 = min(r["launched"] for r in rows)
    t1 = max(r["finished"] for r in rows)
    return {
        "mode": "canfar lab fanout (one headless session per unit)",
        "units": len(rows),
        "wall_s": round(t1 - t0, 1),
        "first_result_s": round(min(r["finished"] for r in rows) - t0, 2),
        "tasks_per_s": round(len(rows) / (t1 - t0), 3),
        "work_s_median": _med([r["d"] for r in rows]),
        "start_latency_s": _med([r["t_start"] - r["launched"] for r in rows]),
        "return_latency_s": _med([r["finished"] - (r["t_start"] + r["d"]) for r in rows]),
        "overhead_per_task_s": _med([r["finished"] - r["launched"] - r["d"] for r in rows]),
        "peak_running": _peak(rows),
        "_rate": _rate([r["finished"] for r in rows], t0),
    }


# -- tests 2-4 ----------------------------------------------------------------------


def t2(root: Path) -> dict | None:
    hdu = root / "t2" / "hdu"
    rows = [json.loads(p.read_text()) for p in sorted(hdu.glob("*[0-9].json"))]
    if not rows:
        return None
    summ = (
        json.loads((root / "t2" / "summary.json").read_text())
        if (root / "t2" / "summary.json").exists()
        else {}
    )
    per_exp: dict[str, list[dict]] = {}
    for r in rows:
        per_exp.setdefault(r["product"], []).append(r)
    exps = [
        {
            "product": p,
            "filter": rs[0].get("filter"),
            "exptime": rs[0].get("exptime"),
            "ccds": len(rs),
            "fwhm_median": _med([r["fwhm_arcsec"] for r in rs if r.get("fwhm_arcsec")]),
            "fwhm_min": round(min(r["fwhm_arcsec"] for r in rs if r.get("fwhm_arcsec")), 3),
            "fwhm_max": round(max(r["fwhm_arcsec"] for r in rs if r.get("fwhm_arcsec")), 3),
            "ell_median": _med([r["ellipticity"] for r in rs if r.get("ellipticity") is not None]),
        }
        for p, rs in sorted(per_exp.items())
    ]
    return {
        "exposures": len(per_exp),
        "ccd_tasks": len(rows),
        "wall_s": summ.get("wall_s"),
        "seed": summ.get("seed"),
        "where": summ.get("where"),
        "s_fetch_median": _med([r["s_fetch"] for r in rows]),
        "s_cosmics_median": _med([r["s_cr"] for r in rows]),
        "s_sep_median": _med([r["s_sep"] for r in rows]),
        "s_psf_median": _med([r["s_psf"] for r in rows]),
        "s_task_median": _med([r["s_total"] for r in rows]),
        "mb_per_ccd_median": _med([r["mb"] for r in rows]),
        "exposures_table": exps,
        "_hdu": rows,
    }


def t3(root: Path) -> dict | None:
    d = root / "t3"
    if not d.exists():
        return None
    out: dict[str, Any] = {}
    if (d / "gaia_summary.json").exists():
        out["gaia"] = json.loads((d / "gaia_summary.json").read_text())
        with (d / "gaia_offsets.csv").open() as fh:
            out["gaia"]["_offsets"] = list(csv.DictReader(fh))
    synth = sorted(d.glob("synthetic_*.json"))
    if synth:
        out["synthetic"] = [json.loads(p.read_text()) for p in synth]
    return out or None


def t4(root: Path) -> dict | None:
    d = root / "t4"
    if not (d / "summary.json").exists():
        return None
    summ = json.loads((d / "summary.json").read_text())
    nodes = _jsonl(d / "nodes.jsonl")
    kill = json.loads((d / "kill.json").read_text()) if (d / "kill.json").exists() else None
    from canfar_workload.array_ledger import EventLedger

    events = [e for e in EventLedger(root / "t4-ledger").events() if e.get("u")]
    done = [e["t"] for e in events if e["e"] == "done"]
    t0 = min((e["t"] for e in events), default=0)
    summ["_rate"] = _rate(done, t0)
    summ["_nodes"] = [
        {"t_s": round(n["t"] - t0, 1), "workers": n["workers"], "cpus": n["cpus"]} for n in nodes
    ]
    summ["kill_at_s"] = round(kill["t"] - t0, 1) if kill else None
    summ["_lost"] = [
        {"t_s": round(e["t"] - t0, 1), "unit": e["u"], "error": e.get("x")}
        for e in events
        if e["e"] == "lost"
    ]
    return summ


# -- plots and report ---------------------------------------------------------------


def plots(res: dict, out: Path) -> dict[str, Path]:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    paths: dict[str, Path] = {}
    modes = [m for m in res.get("t1", {}).values() if m]
    if modes:
        fig, (a1, a2) = plt.subplots(1, 2, figsize=(11, 3.6))
        for m in modes:
            a1.plot(
                [r["t_s"] for r in m["_rate"]],
                [r["tasks_per_s"] for r in m["_rate"]],
                label=m["mode"],
                lw=1.6,
            )
            if m.get("_nodes"):
                a2.step(
                    [r["t_s"] for r in m["_nodes"]],
                    [r["cpus"] for r in m["_nodes"]],
                    where="post",
                    label=m["mode"],
                    lw=1.6,
                )
        a1.set(xlabel="seconds since first submit", ylabel="tasks finished / s", title="Throughput")
        a2.set(xlabel="seconds since first submit", ylabel="worker CPUs", title="Cluster size")
        a2.set_ylim(
            0,
            max((r["cpus"] or 0) for m in modes for r in m.get("_nodes") or [{"cpus": 1}]) * 1.15
            + 1,
        )
        for a in (a1, a2):
            a.grid(alpha=0.3)
            a.spines[["top", "right"]].set_visible(False)
        a1.legend(fontsize=7, frameon=False)
        fig.tight_layout()
        paths["t1"] = out / "t1_throughput.png"
        fig.savefig(paths["t1"], dpi=110)
        plt.close(fig)
    t4r = res.get("t4")
    if t4r and t4r.get("_rate"):
        fig, ax = plt.subplots(figsize=(11, 3.2))
        ax.plot(
            [r["t_s"] for r in t4r["_rate"]],
            [r["tasks_per_s"] for r in t4r["_rate"]],
            label="tasks finished / s",
            lw=1.6,
        )
        ax2 = ax.twinx()
        ax2.step(
            [r["t_s"] for r in t4r["_nodes"]],
            [r["workers"] for r in t4r["_nodes"]],
            where="post",
            color="0.4",
            lw=1.2,
            label="worker nodes",
        )
        if t4r.get("kill_at_s") is not None:
            ax.axvline(t4r["kill_at_s"], color="crimson", ls="--", lw=1)
            ax.text(
                t4r["kill_at_s"],
                ax.get_ylim()[1] * 0.92,
                " worker killed",
                color="crimson",
                fontsize=8,
            )
        ax.set(
            xlabel="seconds since start",
            ylabel="tasks / s",
            title="Losing a worker mid-run, then scaling down",
        )
        ax2.set_ylabel("worker nodes")
        ax2.set_ylim(0, max(r["workers"] or 0 for r in t4r["_nodes"]) + 1)
        ax.spines[["top"]].set_visible(False)
        fig.tight_layout()
        paths["t4"] = out / "t4_faults.png"
        fig.savefig(paths["t4"], dpi=110)
        plt.close(fig)
    return paths


def _table(rows: list[dict], keys: list[str]) -> str:
    head = "".join(f"<th>{html.escape(k)}</th>" for k in keys)
    body = "".join(
        "<tr>" + "".join(f"<td>{html.escape(str(r.get(k, '')))}</td>" for k in keys) + "</tr>"
        for r in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _img(path: Path) -> str:
    data = base64.b64encode(path.read_bytes()).decode()
    return f'<img alt="{path.stem}" src="data:image/png;base64,{data}">'


def _headline(t1: dict) -> str:
    """The head-to-head in one sentence: total time for the same replicas, each way."""
    ray = t1.get("h2h_ray")
    if not (ray and ray.get("wall_s")):
        return ""
    parts = [f"<b>{ray['wall_s']:.0f} s</b> on Ray ({ray.get('peak_running') or '?'} at once)"]
    for key, what in (("batch", "as a CANFAR batch"), ("sessions", "as one session each")):
        other = t1.get(key)
        if other and other.get("wall_s"):
            parts.append(
                f"<b>{other['wall_s']:.0f} s</b> {what} ({other.get('peak_running') or '?'} "
                f"at once, {other['wall_s'] / ray['wall_s']:.1f}&times;)"
            )
    if len(parts) == 1:
        return ""
    return f"<p class=headline>The same {ray['units']} replicas: " + "; ".join(parts) + ".</p>"


def report(res: dict, pngs: dict[str, Path], root: Path, out: Path) -> Path:
    parts = [
        "<h1>Ray on CANFAR: measured</h1>",
        f"<p class=meta>Collected from <code>{html.escape(str(root))}</code></p>",
    ]
    modes = [m for m in res.get("t1", {}).values() if m]
    if modes:
        keys = [
            "mode",
            "units",
            "wall_s",
            "first_result_s",
            "tasks_per_s",
            "work_s_median",
            "start_latency_s",
            "return_latency_s",
            "overhead_per_task_s",
            "max_cpus",
        ]
        parts += ["<h2>1. Many small tasks</h2>", _headline(res["t1"]), _table(modes, keys)]
        if "t1" in pngs:
            parts.append(_img(pngs["t1"]))
    if res.get("t2"):
        t = res["t2"]
        parts += [
            "<h2>2. MegaCam, one task per CCD</h2>",
            f"<p>{t['exposures']} exposures, {t['ccd_tasks']} CCD tasks, wall {t['wall_s']} s. "
            f"Median per CCD: fetch {t['s_fetch_median']} s, "
            f"cosmic rays {t['s_cosmics_median']} s, "
            f"sources {t['s_sep_median']} s, PSF {t['s_psf_median']} s.</p>",
            _table(t["exposures_table"], list(t["exposures_table"][0])),
        ]
        for p in sorted((root / "t2" / "maps").glob("*.png"))[:12]:
            parts.append(_img(p))
    if res.get("t3"):
        t = res["t3"]
        parts.append("<h2>3. Crossmatch with xmatcher</h2>")
        if t.get("gaia"):
            g = t["gaia"]
            parts += [
                f"<p>MegaCam x Gaia DR3: {g['partitions']} HEALPix partitions, "
                f"{g['ccds']} CCDs, wall {g['wall_s']} s.</p>",
                _table(g["_offsets"], list(g["_offsets"][0]) if g["_offsets"] else []),
            ]
        if t.get("synthetic"):
            parts.append(
                _table(
                    t["synthetic"],
                    [
                        "n_per_side",
                        "tasks",
                        "wall_s",
                        "matched",
                        "recall",
                        "pairs_per_s",
                        "task_s_median",
                        "where",
                    ],
                )
            )
    if res.get("t4"):
        t = res["t4"]
        parts += [
            "<h2>4. Fault tolerance</h2>",
            f"<p>{t['units']} units; {t['lost_events']} task(s) lost with the worker, "
            f"all rerun: {t['counts']}. Workers gone {t.get('workers_empty_after_s')} s "
            "after the last task.</p>",
        ]
        if "t4" in pngs:
            parts.append(_img(pngs["t4"]))
    style = (
        "body{font:15px/1.5 system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem;"
        "color:#1b1b1f}table{border-collapse:collapse;margin:.8rem 0;font-size:13px}"
        "td,th{border-bottom:1px solid #ddd;padding:4px 8px;text-align:right}"
        "td:first-child,th:first-child{text-align:left}img{max-width:100%;margin:.5rem 0}"
        ".meta{color:#666}"
    )
    page = (
        f"<!DOCTYPE html><html><head><meta charset=utf-8><title>Ray on CANFAR: measured</title>"
        f"<style>{style}</style></head><body>{''.join(parts)}</body></html>"
    )
    path = out / "report.html"
    path.write_text(page)
    return path


def main() -> None:
    args = common.parser(__doc__.splitlines()[0]).parse_args()
    root = common.root_dir(args)
    out = root / "results"
    out.mkdir(parents=True, exist_ok=True)
    res: dict[str, Any] = {
        "t1": {
            "remote": t1_remote(root),
            "array_api": t1_ledger(root, "t1-array", "ray_array (Python API)"),
            "array_cli": t1_ledger(
                root,
                "t1-cli",
                "canfar lab array (CLI, one process per unit)",
                out_dir=root / "out" / "t1ray",
            ),
            "h2h_ray": t1_ledger(
                root,
                "t1-h2h-ray",
                "canfar lab array run -n N (Ray tasks)",
                out_dir=root / "out" / "t1h2hray",
            ),
            "batch": t1_outputs(root, "t1h2hbatch", "canfar create batch --replicas N"),
            "sessions": t1_sessions(root),
        },
        "t2": t2(root),
        "t3": t3(root),
        "t4": t4(root),
    }
    for key, m in res["t1"].items():
        if m:
            _csv(out / f"t1_{key}_rate.csv", m["_rate"])
            _csv(out / f"t1_{key}_nodes.csv", m.get("_nodes") or [])
    if res["t2"]:
        _csv(out / "t2_ccd.csv", res["t2"]["_hdu"])
        _csv(out / "t2_exposures.csv", res["t2"]["exposures_table"])
    if res["t3"] and res["t3"].get("gaia"):
        _csv(out / "t3_gaia_offsets.csv", res["t3"]["gaia"]["_offsets"])
    if res["t4"]:
        _csv(out / "t4_rate.csv", res["t4"]["_rate"])
        _csv(out / "t4_nodes.csv", res["t4"]["_nodes"])
        _csv(out / "t4_lost.csv", res["t4"]["_lost"])
    # Flat tables for a results page (one CSV per chart or table).
    modes = [
        {"key": k, **{x: v for x, v in m.items() if not x.startswith("_")}}
        for k, m in res["t1"].items()
        if m
    ]
    _csv(out / "t1_modes.csv", modes)
    _csv(
        out / "t1_rate_long.csv",
        [{"key": k, **r} for k, m in res["t1"].items() if m for r in m["_rate"]],
    )
    if res["t3"] and res["t3"].get("synthetic"):
        _csv(
            out / "t3_synthetic.csv",
            [
                {
                    **{k: v for k, v in r.items() if k not in ("counts", "engines")},
                    "done": r["counts"].get("done", 0),
                    "engines": " ".join(r["engines"]),
                }
                for r in res["t3"]["synthetic"]
            ],
        )
    if res["t4"]:
        _csv(
            out / "t4_summary.csv",
            [
                {
                    k: res["t4"][k]
                    for k in (
                        "units",
                        "wall_s",
                        "lost_events",
                        "units_lost",
                        "workers_empty_after_s",
                        "kill_at_s",
                        "where",
                    )
                }
                | {
                    "done": res["t4"]["counts"].get("done", 0),
                    "failed": res["t4"]["counts"].get("failed", 0),
                }
            ],
        )
    pngs = plots(res, out)
    common.write_json(out / "summary_full.json", res)

    def strip(o: Any) -> Any:
        if isinstance(o, dict):
            return {k: strip(v) for k, v in o.items() if not k.startswith("_")}
        if isinstance(o, list):
            return [strip(v) for v in o]
        return o

    common.write_json(out / "summary.json", strip(res))
    page = report(res, pngs, root, out)
    print(json.dumps(strip(res)["t1"], indent=1))
    print(f"wrote {out}/summary.json, CSVs, plots and {page}")


if __name__ == "__main__":
    main()

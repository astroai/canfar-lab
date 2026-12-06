"""Test 3: distributed crossmatch with xmatcher, one Ray task per HEALPix partition.

(a) ``gaia``: the MegaCam catalogues from test 2 against Gaia DR3. Sources
    are grouped by HEALPix pixel (order 7, NESTED, ~0.46 deg); each task
    fetches Gaia DR3 for its pixel from the ESA archive (anonymous TAP),
    caches it under ``<root>/cache/gaia/``, moves Gaia to the exposure's epoch
    with its proper motions, and crossmatches within 1 arcsec. Gather: the
    astrometric offset (median dRA cos(Dec), dDec, in mas) per CCD.
(b) ``synthetic``: N x N sources over the whole sky, generated inside the
    tasks (nothing is read or shipped). Each task owns one HEALPix pixel:
    catalogue A is uniform in the pixel, catalogue B is 80 % of A moved by
    0.1 arcsec plus 20 % new sources; xmatcher matches within 0.5 arcsec.
    Pairs whose two members fall in different pixels are not found; with a
    0.1 arcsec jitter that is a few per million, reported as recall.

    python t3_xmatch.py gaia                 # after t2_megacam.py
    python t3_xmatch.py synthetic            # 10^6 x 10^6 locally
    canfar lab run t3_xmatch.py -- synthetic --canfar --root /arc/...   # 10^8 x 10^8

On CANFAR the workers need xmatcher: the script asks Ray for it
(runtime_env pip). Without it a task falls back to astropy's matcher and
says so in its result.
"""

from __future__ import annotations

import csv
import io
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

import common

GAIA_TAP = "https://gea.esac.esa.int/tap-server/tap/sync"
UA = {"User-Agent": "canfar-lab-ray-demo"}
GAIA_ORDER = 7


def _match(a_ra, a_dec, b_ra, b_dec, radius_arcsec: float, find: str = "best"):
    """Matches within the radius: (index A, index B, sep arcsec, engine).

    ``find="best"``: the nearest B for each A; ``"all"``: every pair (xmatcher only).
    """
    import numpy as np

    try:
        import polars as pl
        from xmatcher import CrossMatch

        left = pl.DataFrame({"ia": np.arange(len(a_ra)), "ra": a_ra, "dec": a_dec})
        right = pl.DataFrame({"ib": np.arange(len(b_ra)), "ra": b_ra, "dec": b_dec})
        out = CrossMatch().crossmatch(left, right, radius_arcsec=radius_arcsec, find=find)
        return (
            out["ia"].to_numpy(),
            out["ib"].to_numpy(),
            out["sep_arcsec"].to_numpy(),
            "xmatcher",
        )
    except ImportError:
        import astropy.units as u
        from astropy.coordinates import SkyCoord

        ca, cb = SkyCoord(a_ra * u.deg, a_dec * u.deg), SkyCoord(b_ra * u.deg, b_dec * u.deg)
        idx, sep, _ = ca.match_to_catalog_sky(cb)
        ok = sep.arcsec < radius_arcsec
        return np.nonzero(ok)[0], idx[ok], sep.arcsec[ok], "astropy"


# -- (a) MegaCam x Gaia DR3 ---------------------------------------------------------


def gaia_pixel(pix: int, cache: Path):
    """Gaia DR3 sources of one order-7 pixel (cached parquet)."""
    import healpy as hp
    import numpy as np
    import polars as pl

    path = cache / f"o{GAIA_ORDER}-{pix}.parquet"
    if path.exists():
        return pl.read_parquet(path)
    nside = hp.order2nside(GAIA_ORDER)
    ra0, dec0 = hp.pix2ang(nside, pix, nest=True, lonlat=True)
    corners = hp.boundaries(nside, pix, step=1, nest=True)
    cra, cdec = hp.vec2ang(corners.T, lonlat=True)
    cos = np.sin(np.radians(dec0)) * np.sin(np.radians(cdec)) + np.cos(np.radians(dec0)) * np.cos(
        np.radians(cdec)
    ) * np.cos(np.radians(cra - ra0))
    radius = float(np.degrees(np.arccos(np.clip(cos, -1, 1))).max()) * 1.02
    query = (
        "SELECT source_id, ra, dec, pmra, pmdec, phot_g_mean_mag FROM gaiadr3.gaia_source "
        f"WHERE 1=CONTAINS(POINT('ICRS',ra,dec), CIRCLE('ICRS',{ra0},{dec0},{radius}))"
    )
    qs = urllib.parse.urlencode(
        {"REQUEST": "doQuery", "LANG": "ADQL", "FORMAT": "csv", "QUERY": query}
    )
    for attempt in range(4):
        try:
            req = urllib.request.Request(f"{GAIA_TAP}?{qs}", headers=UA)
            with urllib.request.urlopen(req, timeout=600) as resp:  # noqa: S310
                text = resp.read().decode()
            break
        except Exception:  # noqa: BLE001
            if attempt == 3:
                raise
            time.sleep(5 * 2**attempt)
    rows = list(csv.DictReader(io.StringIO(text)))

    def col(name: str):
        return np.array([float(r[name]) if r[name] else np.nan for r in rows])

    df = pl.DataFrame(
        {
            "source_id": [int(r["source_id"]) for r in rows],
            "ra": col("ra"),
            "dec": col("dec"),
            "pmra": col("pmra"),
            "pmdec": col("pmdec"),
            "g": col("phot_g_mean_mag"),
        }
    )
    keep = hp.ang2pix(nside, df["ra"].to_numpy(), df["dec"].to_numpy(), nest=True, lonlat=True)
    df = df.filter(pl.Series(keep == pix))
    cache.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    df.write_parquet(tmp)
    tmp.replace(path)
    return df


def gaia_task(payload: dict) -> dict:
    """Crossmatch one pixel's MegaCam sources with Gaia; offsets per CCD (mas)."""
    import numpy as np

    t0 = time.time()
    gaia = gaia_pixel(payload["pix"], Path(payload["cache"]))
    t_fetch = time.time()
    ra, dec = np.array(payload["ra"]), np.array(payload["dec"])
    years = np.array(payload["epoch"]) - 2016.0
    out: dict[str, list[float]] = {}
    engine = "none"
    if len(gaia):
        g_ra = gaia["ra"].to_numpy()
        g_dec = gaia["dec"].to_numpy()
        pmra = np.nan_to_num(gaia["pmra"].to_numpy())
        pmdec = np.nan_to_num(gaia["pmdec"].to_numpy())
        # Gaia to the (median) exposure epoch: mas/yr * years, pmra already has cos(dec).
        dt = float(np.median(years))
        g_dec_e = g_dec + pmdec * dt / 3.6e6
        g_ra_e = g_ra + pmra * dt / 3.6e6 / np.cos(np.radians(g_dec))
        units_all = np.array(payload["unit"])
        for u in np.unique(units_all):
            m = units_all == u
            res, engine = _ccd_offset(ra[m], dec[m], g_ra_e, g_dec_e)
            if res:
                out[str(u)] = res
    return {
        "pix": payload["pix"],
        "n_mc": len(ra),
        "n_gaia": len(gaia),
        "engine": engine,
        "s_fetch": round(t_fetch - t0, 2),
        "s_match": round(time.time() - t_fetch, 2),
        "ccd": out,
    }


def _ccd_offset(ra, dec, g_ra, g_dec, search: float = 15.0, keep: float = 1.0):
    """One CCD's offset from Gaia (mas), robust to a WCS that is arcseconds off.

    Every pair within *search* arcsec votes in a 0.5 arcsec grid of
    (dRA cos Dec, dDec); the peak is the CCD's shift. Pairs within *keep*
    arcsec of the peak give the median offset and its scatter.
    Returns ``[n, dra_mas, ddec_mas, rms_mas]`` (or None) and the engine.
    """
    import numpy as np

    if len(ra) < 5:
        return None, "none"
    ia, ib, _, engine = _match(ra, dec, g_ra, g_dec, search, find="all")
    if len(ia) < 5:
        return None, engine
    dra = (ra[ia] - g_ra[ib]) * np.cos(np.radians(dec[ia])) * 3600.0
    ddec = (dec[ia] - g_dec[ib]) * 3600.0
    edges = np.arange(-search, search + 0.5, 0.5)
    hist, _, _ = np.histogram2d(dra, ddec, bins=[edges, edges])
    i, j = np.unravel_index(np.argmax(hist), hist.shape)
    px, py = edges[i] + 0.25, edges[j] + 0.25
    near = np.hypot(dra - px, ddec - py) < keep
    if near.sum() < 5:
        return None, engine
    mx, my = np.median(dra[near]), np.median(ddec[near])
    rms = float(np.sqrt(np.mean((dra[near] - mx) ** 2 + (ddec[near] - my) ** 2)))
    return [int(near.sum()), float(mx * 1000), float(my * 1000), rms * 1000], engine


def run_gaia(args, root: Path) -> None:
    import healpy as hp
    import numpy as np

    from canfar_workload.array_ray import ray_array, results

    hdu = root / "t2" / "hdu"
    meta = {p.stem: json.loads(p.read_text()) for p in hdu.glob("*[0-9].json")}
    if not meta:
        raise SystemExit("no MegaCam catalogues: run t2_megacam.py first")
    parts: dict[int, dict] = {}
    nside = hp.order2nside(GAIA_ORDER)
    for unit, m in meta.items():
        cat = json.loads((hdu / f"{unit}.cat.json").read_text())
        ra, dec = np.array(cat["ra"]), np.array(cat["dec"])
        snr = np.array(cat["flux"]) / np.maximum(np.array(cat["fluxerr"]), 1e-9)
        good = (np.array(cat["flag"]) == 0) & (snr > 20)
        pix = hp.ang2pix(nside, ra[good], dec[good], nest=True, lonlat=True)
        epoch = 2000.0 + (float(m.get("mjd") or 51544.5 + 365.25 * 8) - 51544.5) / 365.25
        for p in np.unique(pix):
            sel = pix == p
            part = parts.setdefault(int(p), {"ra": [], "dec": [], "unit": [], "epoch": []})
            part["ra"] += ra[good][sel].tolist()
            part["dec"] += dec[good][sel].tolist()
            part["unit"] += [unit] * int(sel.sum())
            part["epoch"] += [epoch] * int(sel.sum())
    ids = [f"p{p}" for p in sorted(parts)]
    print(f"{len(meta)} CCD catalogues -> {len(ids)} HEALPix order-{GAIA_ORDER} partitions")
    cache = root / "cache" / "gaia"
    ledger = root / f"t3-gaia{args.tag}"
    t0 = time.time()
    counts = ray_array(
        gaia_task,
        ids,
        ledger=ledger,
        payload=lambda u: {"pix": int(u[1:]), "cache": str(cache), **parts[int(u[1:])]},
        num_cpus=1,
        retries=2,
        max_in_flight=64,  # be gentle with the Gaia archive
        on_progress=lambda c: print(time.strftime("%H:%M:%S"), c, flush=True),
    )
    # Gather: per CCD, the match-weighted mean of the partition medians.
    per_ccd: dict[str, list[float]] = {}
    for res in results(ledger).values():
        for unit, (n, dra, ddec, rms) in (res or {}).get("ccd", {}).items():
            acc = per_ccd.setdefault(unit, [0, 0.0, 0.0, 0.0])
            acc[0] += n
            acc[1] += n * dra
            acc[2] += n * ddec
            acc[3] += n * rms
    rows = [
        {
            "unit": u,
            "product": u.rsplit("-", 1)[0],
            "ccd": meta[u].get("ccd"),
            "n_match": n,
            "dra_mas": round(sx / n, 1),
            "ddec_mas": round(sy / n, 1),
            "rms_mas": round(sr / n, 1),
        }
        for u, (n, sx, sy, sr) in sorted(per_ccd.items())
        if n
    ]
    out = root / "t3" / "gaia_offsets.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0]) if rows else ["unit"])
        w.writeheader()
        w.writerows(rows)
    summary = {
        "test": "t3-gaia",
        "partitions": len(ids),
        "ccds": len(rows),
        "counts": counts,
        "wall_s": round(time.time() - t0, 1),
        "where": "canfar" if args.canfar else "local",
        "engines": sorted({(r or {}).get("engine") for r in results(ledger).values()}),
    }
    common.write_json(root / "t3" / "gaia_summary.json", summary)
    print(json.dumps(summary))


# -- (b) synthetic N x N ------------------------------------------------------------


def _uniform_in_pixel(rng, order: int, pix: int, n: int):
    """*n* points uniform on the sphere inside NESTED pixel *pix* of *order*."""
    import healpy as hp

    fine = 29
    lo = pix * 4 ** (fine - order)
    sub = lo + rng.integers(0, 4 ** (fine - order), n, dtype="int64")
    return hp.pix2ang(hp.order2nside(fine), sub, nest=True, lonlat=True)


def synth_task(payload: dict) -> dict:
    import numpy as np

    t0 = time.time()
    order, pix, n = payload["order"], payload["pix"], payload["n"]
    rng = np.random.default_rng([payload["seed"], pix])
    a_ra, a_dec = _uniform_in_pixel(rng, order, pix, n)
    keep = rng.random(n) < 0.8
    j = 0.1 / 3600.0
    b_dec_true = a_dec[keep] + rng.normal(0, j, keep.sum())
    b_ra_true = a_ra[keep] + rng.normal(0, j, keep.sum()) / np.cos(np.radians(a_dec[keep]))
    extra_ra, extra_dec = _uniform_in_pixel(rng, order, pix, n - int(keep.sum()))
    b_ra = np.concatenate([b_ra_true, extra_ra])
    b_dec = np.concatenate([b_dec_true, extra_dec])
    truth_a = np.nonzero(keep)[0]  # B row i (i < len(truth_a)) is A row truth_a[i]
    t_gen = time.time()
    ia, ib, _, engine = _match(a_ra, a_dec, b_ra, b_dec, 0.5)
    t_match = time.time()
    true_pair = (ib < len(truth_a)) & (truth_a[np.minimum(ib, len(truth_a) - 1)] == ia)
    return {
        "pix": pix,
        "n_a": n,
        "n_b": len(b_ra),
        "matched": len(ia),
        "true": int(true_pair.sum()),
        "expected": len(truth_a),
        "engine": engine,
        "s_gen": round(t_gen - t0, 3),
        "s_match": round(t_match - t_gen, 3),
    }


def run_synthetic(args, root: Path) -> None:
    import healpy as hp

    from canfar_workload.array_ray import ray_array, results

    total = args.n or (100_000_000 if args.canfar else 1_000_000)
    order = 3 if total >= 50_000_000 else 1
    npix = hp.order2npix(order)
    per = total // npix
    ids = [f"p{p}" for p in range(npix)]
    print(f"{total:,} x {total:,}: {npix} order-{order} pixels, {per:,} per side each")
    ledger = root / f"t3-synth-{total}{args.tag}"
    t0 = time.time()
    counts = ray_array(
        synth_task,
        ids,
        ledger=ledger,
        payload=lambda u: {"order": order, "pix": int(u[1:]), "n": per, "seed": 2026},
        num_cpus=1,
        memory_gb=4 if per > 200_000 else 1,
        retries=1,
        max_in_flight=1000,
        on_progress=lambda c: print(time.strftime("%H:%M:%S"), c, flush=True),
    )
    wall = time.time() - t0
    res = [r for r in results(ledger).values() if r]
    matched = sum(r["matched"] for r in res)
    true = sum(r["true"] for r in res)
    expected = sum(r["expected"] for r in res)
    summary = {
        "test": "t3-synthetic",
        "n_per_side": per * npix,
        "tasks": npix,
        "order": order,
        "counts": counts,
        "wall_s": round(wall, 1),
        "matched": matched,
        "recall": round(true / max(expected, 1), 6),
        "pairs_per_s": round(matched / max(wall, 1e-9)),
        "task_s_median": sorted(r["s_gen"] + r["s_match"] for r in res)[len(res) // 2]
        if res
        else None,
        "engines": sorted({r["engine"] for r in res}),
        "where": "canfar" if args.canfar else "local",
    }
    common.write_json(root / "t3" / f"synthetic_{per * npix}.json", summary)
    print(json.dumps(summary))


def main() -> None:
    p = common.parser(__doc__.splitlines()[0])
    p.add_argument("which", choices=["gaia", "synthetic"])
    args = p.parse_args()
    root = common.root_dir(args)
    runtime_env = {"pip": ["xmatcher==0.7.2"]} if args.canfar else None
    if runtime_env:
        import ray

        ray.init(address="auto", runtime_env=runtime_env, log_to_driver=False)
    else:
        common.connect(args)
    if args.which == "gaia":
        run_gaia(args, root)
    else:
        run_synthetic(args, root)


if __name__ == "__main__":
    main()

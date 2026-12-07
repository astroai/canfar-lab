"""Test 2: CFHT MegaCam, one Ray task per CCD.

1. Pick public, Elixir-processed MegaPrime exposures at random from the CADC
   archive (TAP, anonymous), reproducibly: a fixed query, then a seeded draw.
2. One task per CCD extension. Each fetches only its own extension through
   the CADC data service cutout (``...fits.fz?cutout=[N]``, about 10 MB),
   then runs astroscrappy (cosmic rays), sep (background and sources) and a
   PSF estimate (FWHM and ellipticity of bright unsaturated stars).
3. Outputs are idempotent: ``<root>/t2/hdu/<product>-<ext>.json`` (and the
   source catalogue next to it) is the unit's result; a unit whose result
   exists is skipped. Gather writes a seeing map per exposure.

    python t2_megacam.py                     # 2 exposures, 6 CCDs each, local
    python t2_megacam.py --exposures 10      # 10 exposures, every CCD
    canfar lab run t2_megacam.py -- --canfar --root /arc/projects/<p>/ray-demo
"""

from __future__ import annotations

import io
import json
import time
import urllib.parse
import urllib.request
from pathlib import Path

import common

CADC = "https://ws.cadc-ccda.hia-iha.nrc-cnrc.gc.ca"
TAP = f"{CADC}/argus/sync"
DATA = f"{CADC}/data/pub/CFHT"
UA = {"User-Agent": "canfar-lab-ray-demo"}
# Public (released) processed MegaPrime science exposures of 60 s or more.
POOL_QUERY = """
SELECT TOP {pool} p.productID, o.observationID, p.energy_bandpassName AS filter,
       p.time_exposure AS exptime, o.target_name
FROM caom2.Observation o JOIN caom2.Plane p ON o.obsID = p.obsID
WHERE o.collection = 'CFHT' AND o.instrument_name = 'MegaPrime'
  AND o.type = 'OBJECT' AND p.calibrationLevel = 2
  AND p.dataRelease < '{release}' AND p.time_exposure >= 60
  AND o.observationID >= '{start}'
ORDER BY o.observationID
"""


def _get(url: str, *, timeout: float = 300, tries: int = 4) -> bytes:
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return resp.read()
        except Exception as exc:  # noqa: BLE001 — retried; the last one raises
            code = getattr(exc, "code", None)
            if attempt == tries - 1 or (code is not None and 400 <= int(code) < 500):
                raise
            time.sleep(2 * 2**attempt)
    raise AssertionError("unreachable")


def tap(query: str) -> list[dict[str, str]]:
    import csv

    qs = urllib.parse.urlencode({"LANG": "ADQL", "FORMAT": "csv", "QUERY": query})
    text = _get(f"{TAP}?{qs}").decode()
    return list(csv.DictReader(io.StringIO(text)))


def select_exposures(n: int, seed: int, *, pool: int = 2000) -> list[dict[str, str]]:
    """*n* exposures drawn with *seed* from a fixed pool of public processed ones."""
    import numpy as np

    rows = tap(POOL_QUERY.format(pool=pool, release="2016-01-01", start="1000000"))
    rows = [r for r in rows if r["productID"].endswith("p")]
    rng = np.random.default_rng(seed)
    pick = rng.choice(len(rows), size=min(n, len(rows)), replace=False)
    return [rows[i] for i in sorted(pick)]


def extensions(product: str) -> list[int]:
    """Image extensions of a MegaPrime product, from its headers (no pixels).

    ``?fhead=true`` returns every header as text; compressed CCDs are
    ``XTENSION= 'BINTABLE'`` (tile compression), plain ones ``'IMAGE'``.
    """
    import re

    text = _get(f"{DATA}/{product}.fits.fz?fhead=true").decode("latin-1")
    n = len(re.findall(r"XTENSION= '(?:BINTABLE|IMAGE)", text))
    return list(range(1, n + 1))


def process_hdu(unit: str, root: str) -> dict:
    """Fetch one CCD, find cosmic rays, background, sources and the PSF. Idempotent."""
    import astroscrappy
    import numpy as np
    import sep
    from astropy.io import fits
    from astropy.wcs import WCS

    product, ext = unit.rsplit("-", 1)
    out = Path(root) / "t2" / "hdu"
    out.mkdir(parents=True, exist_ok=True)
    result_path = out / f"{unit}.json"
    if result_path.exists():
        return json.loads(result_path.read_text())
    t = {"t0": time.time()}
    raw = _get(f"{DATA}/{product}.fits.fz?cutout=%5B{int(ext)}%5D")  # [N], URL-encoded
    t["fetch"] = time.time()
    with fits.open(io.BytesIO(raw)) as hdul:
        hdu = next(h for h in hdul if h.data is not None)
        hdr = hdu.header.copy()
        x0, x1, y0, y1 = (int(v) for v in hdr["DATASEC"].strip("[]").replace(":", ",").split(","))
        data = np.ascontiguousarray(hdu.data[y0 - 1 : y1, x0 - 1 : x1], dtype="float32")
    sat = float(hdr.get("SATURATE", 65000))
    gain = float(hdr.get("GAIN", 1.6))
    crmask, clean = astroscrappy.detect_cosmics(
        data,
        gain=gain,
        readnoise=float(hdr.get("RDNOISE", 5.0)),
        sigclip=5.0,
        satlevel=sat,
        niter=2,
        sepmed=True,
        cleantype="medmask",
    )
    t["cr"] = time.time()
    sep.set_extract_pixstack(2_000_000)
    clean = np.ascontiguousarray(clean, dtype="float32")
    bkg = sep.Background(clean, bw=128, bh=128)
    sub = clean - bkg
    obj = sep.extract(sub, 5.0, err=bkg.globalrms, minarea=8)
    t["sep"] = time.time()
    scale = abs(float(hdr.get("PIXSCAL1", 0.187)))
    stars = (obj["flag"] == 0) & (obj["peak"] < 0.5 * sat) & (obj["peak"] > 30 * bkg.globalrms)
    stars &= (obj["a"] > 0) & (obj["b"] / np.maximum(obj["a"], 1e-6) > 0.5)
    a, b = obj["a"][stars], obj["b"][stars]
    fwhm_px = 2.0 * np.sqrt(np.log(2.0) * (a**2 + b**2))
    r50, rflag = sep.flux_radius(sub, obj["x"][stars], obj["y"][stars], 6.0 * a, 0.5, subpix=5)
    ok = rflag == 0
    t["psf"] = time.time()
    # Source catalogue with sky positions (the processed frames carry a WCS).
    wcs = WCS(hdr)
    ra, dec = wcs.all_pix2world(obj["x"] + x0 - 1, obj["y"] + y0 - 1, 0)
    flux, fluxerr, _ = sep.sum_circle(sub, obj["x"], obj["y"], 5.0, err=bkg.globalrms, gain=gain)
    cat = {
        "ra": ra.tolist(),
        "dec": dec.tolist(),
        "x": obj["x"].tolist(),
        "y": obj["y"].tolist(),
        "flux": flux.tolist(),
        "fluxerr": fluxerr.tolist(),
        "flag": obj["flag"].tolist(),
        "star": stars.tolist(),
    }
    (out / f"{unit}.cat.json").write_text(json.dumps(cat))
    det = hdr.get("DETSEC", "")
    res = {
        "unit": unit,
        "product": product,
        "ext": int(ext),
        "ccd": hdr.get("EXTNAME"),
        "detsec": det,
        "filter": hdr.get("FILTER"),
        "exptime": hdr.get("EXPTIME"),
        "airmass": hdr.get("AIRMASS"),
        "mjd": hdr.get("MJD-OBS"),
        "ra": float(np.median(ra)),
        "dec": float(np.median(dec)),
        "sky": float(bkg.globalback),
        "sky_rms": float(bkg.globalrms),
        "n_cr_px": int(crmask.sum()),
        "n_src": int(len(obj)),
        "n_star": int(stars.sum()),
        "fwhm_arcsec": float(np.median(fwhm_px) * scale) if stars.any() else None,
        "fwhm_r50_arcsec": float(np.median(2 * r50[ok]) * scale) if ok.any() else None,
        "ellipticity": float(np.median(1 - b / a)) if stars.any() else None,
        "mb": round(len(raw) / 1e6, 2),
        "s_fetch": round(t["fetch"] - t["t0"], 2),
        "s_cr": round(t["cr"] - t["fetch"], 2),
        "s_sep": round(t["sep"] - t["cr"], 2),
        "s_psf": round(t["psf"] - t["sep"], 2),
        "s_total": round(time.time() - t["t0"], 2),
    }
    tmp = result_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(res))
    tmp.replace(result_path)
    return res


def seeing_maps(root: Path, results: list[dict]) -> list[Path]:
    """One focal-plane map per exposure: each CCD at its DETSEC, coloured by FWHM."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    paths = []
    by_exp: dict[str, list[dict]] = {}
    for r in results:
        by_exp.setdefault(r["product"], []).append(r)
    vals = [r["fwhm_arcsec"] for r in results if r.get("fwhm_arcsec")]
    lo, hi = (min(vals), max(vals)) if vals else (0.5, 1.5)
    cmap = plt.get_cmap("viridis")
    for product, rows in sorted(by_exp.items()):
        fig, ax = plt.subplots(figsize=(6.4, 5.6))
        for r in rows:
            try:
                x0, x1, y0, y1 = (
                    int(v) for v in r["detsec"].strip("[]").replace(":", ",").split(",")
                )
            except ValueError:
                continue
            f = r.get("fwhm_arcsec")
            color = cmap((f - lo) / max(hi - lo, 1e-6)) if f else (0.85, 0.85, 0.85)
            ax.add_patch(
                Rectangle(
                    (min(x0, x1), min(y0, y1)),
                    abs(x1 - x0),
                    abs(y1 - y0),
                    facecolor=color,
                    edgecolor="white",
                    lw=0.8,
                )
            )
            if f:
                ax.text(
                    (x0 + x1) / 2,
                    (y0 + y1) / 2,
                    f"{f:.2f}",
                    ha="center",
                    va="center",
                    fontsize=7,
                    color="white" if (f - lo) / max(hi - lo, 1e-6) < 0.6 else "black",
                )
        ax.autoscale_view()
        ax.set_aspect("equal")
        ax.set_xticks([])
        ax.set_yticks([])
        first = rows[0]
        ax.set_title(
            f"{product}  {first.get('filter')}  {float(first.get('exptime') or 0):.0f} s  "
            f"FWHM (arcsec) per CCD",
            fontsize=9,
        )
        sm = plt.cm.ScalarMappable(cmap=cmap, norm=plt.Normalize(lo, hi))
        fig.colorbar(sm, ax=ax, shrink=0.8, label="FWHM (arcsec)")
        path = root / "t2" / "maps" / f"{product}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        fig.savefig(path, dpi=110, bbox_inches="tight")
        plt.close(fig)
        paths.append(path)
    return paths


def main() -> None:
    p = common.parser(__doc__.splitlines()[0])
    p.add_argument("--exposures", type=int, default=None, help="how many exposures (10)")
    p.add_argument("--seed", type=int, default=2026)
    p.add_argument("--ccds", type=int, default=None, help="first N CCDs of each (all)")
    args = p.parse_args()
    root = common.root_dir(args)
    n_exp = args.exposures or (10 if args.canfar else 2)
    ccds = args.ccds or (None if args.canfar or args.exposures else 6)
    sel_path = root / "t2" / f"selection-{args.seed}-{n_exp}.json"
    if sel_path.exists():
        selection = json.loads(sel_path.read_text())
    else:
        selection = select_exposures(n_exp, args.seed)
        for row in selection:
            row["extensions"] = extensions(row["productID"])
        common.write_json(sel_path, selection)
    units = [
        f"{row['productID']}-{ext:02d}"
        for row in selection
        for ext in row["extensions"][: ccds or None]
    ]
    print(f"{len(selection)} exposures, {len(units)} CCD tasks (seed {args.seed})")
    common.connect(args)
    from canfar_workload.array_ray import ray_array, results

    ledger = root / f"t2-ledger{args.tag}"
    t0 = time.time()
    counts = ray_array(
        lambda u: process_hdu(u, str(root)),
        units,
        ledger=ledger,
        num_cpus=1,
        memory_gb=2,
        max_in_flight=500,
        retries=2,
        done=lambda u: (root / "t2" / "hdu" / f"{u}.json").exists(),
        on_progress=lambda c: print(time.strftime("%H:%M:%S"), c, flush=True),
    )
    wall = time.time() - t0
    rows = []
    for u in units:
        path = root / "t2" / "hdu" / f"{u}.json"
        if path.exists():
            rows.append(json.loads(path.read_text()))
    maps = seeing_maps(root, rows)
    summary = {
        "test": "t2-megacam",
        "exposures": len(selection),
        "ccd_tasks": len(units),
        "counts": counts,
        "wall_s": round(wall, 1),
        "seed": args.seed,
        "where": "canfar" if args.canfar else "local",
        "maps": [str(m) for m in maps],
        "stored_results": len(results(ledger)),
    }
    common.write_json(root / "t2" / "summary.json", summary)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()

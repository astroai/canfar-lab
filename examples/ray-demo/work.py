"""The unit of work for test 1: 0.5 to 2 s of numpy/astropy image work.

Each unit builds a small synthetic star field (seeded by the unit id, so a
unit always gets the same field and the same duration), then repeatedly
convolves it, sigma-clips it and finds peaks until its duration is used up.
The duration is drawn from U(0.5, 2) s per unit.

Python::

    from work import work
    work("t000042")          # -> {"unit": ..., "d": 1.23, "peaks": 17, ...}

Command: give the unit, or let a replica take it from ``CANFAR_REPLICA_INDEX``
(set by ``canfar lab array run --replicas N`` and by ``canfar create batch
--replicas N``, so the same command runs on both)::

    python3 work.py t000042 --out /arc/projects/me/ray-demo/out/t1
    canfar lab array run -n 256 python3 work.py --out /arc/projects/me/ray-demo/out/t1
    # each writes <out>/t000042.json, which is also the unit's done marker
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sys
import time
from pathlib import Path


def _seed(unit: str) -> int:
    return int.from_bytes(hashlib.sha256(unit.encode()).digest()[:4], "little")


def target_seconds(unit: str) -> float:
    import numpy as np

    return float(np.random.default_rng(_seed(unit)).uniform(0.5, 2.0))


def work(unit: str) -> dict:
    """Do this unit's image work; return a small summary (JSON-able)."""
    import numpy as np
    from astropy.convolution import Gaussian2DKernel, convolve_fft
    from astropy.stats import sigma_clipped_stats

    t0 = time.time()
    rng = np.random.default_rng(_seed(unit))
    target = rng.uniform(0.5, 2.0)
    size = 192
    img = rng.normal(100.0, 5.0, (size, size))
    yy, xx = np.mgrid[:size, :size]
    for _ in range(25):
        x, y, f = rng.uniform(5, size - 5), rng.uniform(5, size - 5), rng.uniform(50, 500)
        img += f * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 1.8**2))
    kernel = Gaussian2DKernel(1.5)
    loops = peaks = 0
    while time.time() - t0 < target:
        sm = convolve_fft(img, kernel, normalize_kernel=True)
        _, med, std = sigma_clipped_stats(sm, sigma=3.0, maxiters=3)
        peaks = int(np.count_nonzero(sm > med + 5 * std))
        img = np.roll(img, 1, axis=loops % 2)
        loops += 1
    return {
        "unit": unit,
        "d": round(time.time() - t0, 4),
        "target": round(float(target), 4),
        "loops": loops,
        "peaks": peaks,
        "host": socket.gethostname(),
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("unit", nargs="?", help="default: t<CANFAR_REPLICA_INDEX>, as t000042")
    p.add_argument("--out", type=Path, required=True, help="folder for <unit>.json")
    a = p.parse_args(argv)
    if a.unit is None:
        index = os.environ.get("CANFAR_REPLICA_INDEX")
        if index is None:
            p.error("give the unit, or run as a replica (CANFAR_REPLICA_INDEX)")
        a.unit = f"t{int(index):06d}"
    t_proc = time.time()
    out = work(a.unit)
    out["t_start"] = round(t_proc, 4)
    out["pid"] = os.getpid()
    a.out.mkdir(parents=True, exist_ok=True)
    tmp = a.out / f".{a.unit}.json.tmp"
    tmp.write_text(json.dumps(out))
    tmp.replace(a.out / f"{a.unit}.json")  # the done marker appears complete or not at all
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Write the manifests for test 1 under ``--root`` and copy ``work.py`` next to them.

``canfar lab array`` runs ``python3 <root>/work.py <unit> --out <root>/out/...``
per unit, so ``<root>`` must be a path every worker sees: /arc on CANFAR.

    python prepare.py                                  # small, in ./runs
    python prepare.py --canfar --root /arc/projects/<p>/ray-demo

Writes:

- ``t1-ray.yaml``: 100k units (400 small) for ``canfar lab array``: the scale run;
- ``t1-h2h-ray.yaml`` and ``t1-h2h-sessions.yaml``: the head-to-head. The
  same 1000 units (40 small), at most 50 running at once, as Ray tasks
  (``canfar lab array``) and as one headless session per unit, the way
  cloud_scheduler and condor-on-CANFAR run jobs (``canfar lab fanout``).
  Two names only so each writes its own outputs (``done_marker``).
"""

from __future__ import annotations

import shutil
from pathlib import Path

import common

TEMPLATE = """\
# Written by prepare.py. {what}
name: {name}
image: improc
cmd: python3
args: {root}/work.py {{unit}} --out {root}/out/{name}
done_marker: {root}/out/{name}/{{unit}}.json
retries: 1
units: {{count: {n}, format: "t{{:06d}}"}}
{extra}"""


def main() -> None:
    args = common.parser(__doc__.splitlines()[0]).parse_args()
    root = common.root_dir(args)
    big = args.canfar
    shutil.copyfile(Path(__file__).with_name("work.py"), root / "work.py")
    h2h = args.n or (1000 if big else 40)
    files = {
        "t1-ray.yaml": TEMPLATE.format(
            what="One Ray task per unit on your cluster (canfar lab array).",
            name="t1ray",
            root=root,
            n=args.n or (100_000 if big else 400),
            extra="ray: {num_cpus: 1, max_in_flight: 2000, lost_retries: 3}\n",
        ),
        "t1-h2h-ray.yaml": TEMPLATE.format(
            what="Head-to-head: Ray tasks, at most 50 at once (canfar lab array).",
            name="t1h2hray",
            root=root,
            n=h2h,
            extra="ray: {num_cpus: 1, max_in_flight: 50}\n",
        ),
        "t1-h2h-sessions.yaml": TEMPLATE.format(
            what="Head-to-head: one headless session per unit, at most 50 at once "
            "(canfar lab fanout).",
            name="t1h2hsess",
            root=root,
            n=h2h,
            extra="shape: {flexible: true}\nmax_active: 50\n",
        ),
    }
    for name, text in files.items():
        (root / name).write_text(text)
        print(root / name)


if __name__ == "__main__":
    main()

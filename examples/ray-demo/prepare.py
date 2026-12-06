"""Write the manifests for test 1 under ``--root`` and copy ``work.py`` next to them.

``canfar lab array`` runs ``python3 <root>/work.py <unit> --out <root>/out/...``
per unit, so ``<root>`` must be a path every worker sees: /arc on CANFAR.

    python prepare.py                                  # small, in ./runs
    python prepare.py --canfar --root /arc/projects/<p>/ray-demo

Writes:

- ``t1-ray.yaml``: 100k units (400 small) for ``--on ray``;
- ``t1-sessions.yaml``: the same work cut to 1k units (40 small) for
  ``--on sessions``, the head-to-head on per-task overhead;
- ``t1-batch.yaml``: 10k units (200 small) for ``--on batch``, once CANFAR runs
  batch sessions.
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
    files = {
        "t1-ray.yaml": TEMPLATE.format(
            what="One Ray task per unit on your cluster.",
            name="t1ray",
            root=root,
            n=args.n or (100_000 if big else 400),
            extra="ray: {num_cpus: 1, max_in_flight: 2000, lost_retries: 3}\n",
        ),
        "t1-sessions.yaml": TEMPLATE.format(
            what="One headless session per unit (the same work, fewer units).",
            name="t1sessions",
            root=root,
            n=1000 if big else 40,
            extra="shape: {flexible: true}\nmax_active: 50\n",
        ),
        "t1-batch.yaml": TEMPLATE.format(
            what="One batch session; replicas share the units.",
            name="t1batch",
            root=root,
            n=10_000 if big else 200,
            extra="shape: {flexible: false, cores: 4, ram_gb: 8}\n"
            "batch: {replicas: 20, parallel: 4}\n",
        ),
    }
    for name, text in files.items():
        (root / name).write_text(text)
        print(root / name)


if __name__ == "__main__":
    main()

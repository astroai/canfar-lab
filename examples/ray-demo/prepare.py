"""Set up test 1's command runs under ``--root`` and print the commands.

Every mode runs the same command, ``python3 <root>/work.py --out <root>/out/<mode>``,
with the unit taken from ``CANFAR_REPLICA_INDEX``, so ``<root>`` must be a
path every worker sees: /arc on CANFAR.

    python prepare.py                                  # small, in ./runs
    python prepare.py --canfar --root /arc/projects/<p>/ray-demo

Copies ``work.py`` to ``<root>`` and writes ``t1-h2h-sessions.yaml``, the
same replicas as one headless session each for ``canfar lab fanout``: the
stand-in for a CANFAR batch until batch sessions are deployed. Then prints:

- the 100k scale run: ``canfar lab array run -n 100000``;
- the head-to-head, the same 256 replicas (the most a batch takes) run three
  ways: ``canfar lab array run -n 256`` (Ray), ``canfar create batch
  --replicas 256`` (Kueue), ``canfar lab fanout`` (a session each).
"""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path

import common

# The image the Ray workers and the batch replicas run (Ray, astropy, numpy).
IMAGE = "images.canfar.net/astroai/improc:26.12"

FANOUT = """\
# Written by prepare.py. Head-to-head: one headless session per replica,
# at most 50 at once (canfar lab fanout), the stand-in for a CANFAR batch.
name: t1h2hsess
image: improc
cmd: python3
args: {work} {{unit}} --out {out}
done_marker: {out}/{{unit}}.json
retries: 1
units: {{count: {n}, format: "t{{:06d}}"}}
shape: {{flexible: true}}
max_active: 50
"""


def commands(root: Path, n_scale: int, n_h2h: int) -> list[str]:
    work = shlex.quote(str(root / "work.py"))
    out = root / "out"
    q = shlex.quote
    return [
        "# 1c. scale: one Ray task per replica",
        f"canfar lab array run -n {n_scale} --max-in-flight 2000 --no-logs "
        f"--ledger {q(str(root / 't1-cli'))} -- python3 {work} --out {q(str(out / 't1ray'))}",
        f"# 1d. the same {n_h2h} replicas, three ways",
        f"canfar lab array run -n {n_h2h} --ledger {q(str(root / 't1-h2h-ray'))} "
        f"-- python3 {work} --out {q(str(out / 't1h2hray'))}",
        f"date +%s.%N > {q(str(out / 't1h2hbatch.submitted'))}; "
        f"canfar create batch {IMAGE} --name t1h2hbatch --replicas {n_h2h} --cpu 1 --memory 4 "
        f"-- python3 {work} --out {q(str(out / 't1h2hbatch'))}",
        f"canfar lab fanout run {q(str(root / 't1-h2h-sessions.yaml'))} "
        f"--ledger {q(str(root / 't1-h2h-sessions'))} --poll 10",
    ]


def main() -> None:
    args = common.parser(__doc__.splitlines()[0]).parse_args()
    root = common.root_dir(args)
    big = args.canfar
    shutil.copyfile(Path(__file__).with_name("work.py"), root / "work.py")
    (root / "out").mkdir(exist_ok=True)
    n_h2h = args.n or (256 if big else 40)
    n_scale = 100_000 if big else 400
    (root / "t1-h2h-sessions.yaml").write_text(
        FANOUT.format(work=root / "work.py", out=root / "out" / "t1h2hsess", n=n_h2h)
    )
    print(f"wrote {root / 'work.py'} and {root / 't1-h2h-sessions.yaml'}\n")
    for line in commands(root, n_scale, n_h2h):
        print(line)


if __name__ == "__main__":
    main()

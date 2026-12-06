# Ray on CANFAR: a measured demo

Four tests that compare a per-user, autoscaled Ray cluster on CANFAR with one
headless session per job (and, once CANFAR has them, batch sessions). Every
script runs small on a laptop or a session (a local Ray) and full size on
CANFAR with `--canfar`. `collect.py` turns the outputs into JSON, CSV, plots
and a report page.

| Test | What it shows | Small (local) | Full (`--canfar`) |
|---|---|---|---|
| 1. Many small tasks | time to first result, tasks/s, nodes over time, per-task overhead; `@ray.remote`, `ray_array`, `array --on ray`, `array --on sessions` | 400 tasks | 100k tasks (1k as sessions) |
| 2. MegaCam per CCD | real image processing, one task per CCD, data fetched per extension | 2 exposures × 6 CCDs | 10 exposures × 36 CCDs |
| 3. Crossmatch (xmatcher) | HEALPix-partitioned crossmatch: MegaCam × Gaia DR3, and synthetic N × N | 10⁶ × 10⁶ | 10⁸ × 10⁸ |
| 4. Faults | a worker deleted mid-run; its tasks rerun; the cluster scales to 0 | node removed from a 3-node local Ray | a `ray-as-*` worker session deleted |

Only public data, read anonymously: CADC (TAP and the data service) and the
ESA Gaia archive.

## Where condor or batch is still the better tool

The point is to measure, not to sell. Ray is not the answer when:

- the workflow already speaks HTCondor, PanDA or Parsl (Rubin BPS does; Ray is
  not one of its back ends);
- each job is one hour-long executable: start-up is noise next to an hour,
  and a session or batch replica per job is simpler;
- the jobs need different software stacks: every Ray node of a cluster must
  run the same Ray and Python versions.

`canfar lab array` runs one manifest either way (`--on sessions|ray|batch`),
so the choice can follow the work.

## Run it small (local Ray)

```bash
pip install "canfar-lab>=0.10.3" "ray[default]==2.61.0" astropy sep astroscrappy healpy \
    polars matplotlib "xmatcher==0.7.2"
cd examples/ray-demo
python t1_remote.py                  # 1a: @ray.remote with a bounded window
python t1_array.py                   # 1b: the same through ray_array (ledger, retries)
python prepare.py                    # manifests for the CLI, in ./runs
canfar lab array run runs/t1-ray.yaml --on ray --local     # 1c: the CLI
python t2_megacam.py                 # 2: needs network (CADC)
python t3_xmatch.py gaia             # 3a: after test 2 (ESA Gaia archive)
python t3_xmatch.py synthetic        # 3b
python t4_faults.py run              # 4
python collect.py                    # runs/results/: summary.json, CSVs, plots, report.html
```

## Run it on CANFAR

In a CANFAR session (Studio or a notebook) with `canfar-lab` 0.10.3 or newer.
Work under a project folder on /arc: the head, the workers and the sessions
must all see it.

```bash
export DEMO=/arc/projects/<project>/ray-demo
git clone https://github.com/astroai/canfar-lab "$DEMO/src"     # or canfar lab clone
cd "$DEMO/src/examples/ray-demo"

# One pool of improc workers (Ray 2.61, astropy, sep, astroscrappy, healpy),
# 0 to 20 nodes, deleted after 3 idle minutes.
canfar lab cluster start --pool demo:cores=8,ram=32,max=20,image=improc --idle-timeout-minutes 3
canfar lab cluster status

# 1. Many small tasks
canfar lab run t1_remote.py -- --canfar --root "$DEMO"
canfar lab run t1_array.py  -- --canfar --root "$DEMO"
python prepare.py --canfar --root "$DEMO"
canfar lab array run "$DEMO/t1-ray.yaml" --on ray --ledger "$DEMO/t1-cli"
canfar lab array run "$DEMO/t1-sessions.yaml" --ledger "$DEMO/t1-sessions" --poll 10

# 2. MegaCam: 10 random public exposures (seed 2026), one task per CCD
canfar lab run t2_megacam.py -- --canfar --root "$DEMO"
#    hundreds of exposures: add --exposures 300

# 3. Crossmatch
canfar lab run t3_xmatch.py -- gaia --canfar --root "$DEMO"
canfar lab run t3_xmatch.py -- synthetic --canfar --root "$DEMO"

# 4. Faults: start the run, wait until workers are busy, then delete one of
#    YOUR cluster's workers (it asks you to type the session id)
canfar lab run t4_faults.py -- run --canfar --root "$DEMO" --watch 900 &
python t4_faults.py kill --root "$DEMO"

python collect.py --root "$DEMO"     # $DEMO/results/
canfar lab cluster stop
```

When CANFAR runs batch sessions (opencadc/science-platform#1261 deployed, and a
canfar client with opencadc/canfar#376):

```bash
canfar lab array run "$DEMO/t1-batch.yaml" --on batch --ledger "$DEMO/t1-batch"
```

Until then it stops at once with a message saying which side is missing.

## What each number means

- **time to first result**: first submit until the first task's result is
  back at the driver (includes adding the first worker on CANFAR).
- **tasks/s**: units finished per second over the whole run, and per time bin
  in the plots.
- **start latency**: submit until the work starts, for the first wave of
  tasks; for sessions, the launch request until the command starts.
- **return latency**: work ends until the driver knows (for sessions, this
  includes the supervisor's poll interval).
- **overhead per task**: CPU-seconds the cluster had and did not spend in the
  work, divided by the number of tasks (it includes scale-up and the tail).
  For sessions, the median of (finished − launched − work).

## Files

| File | What it is |
|---|---|
| `common.py` | `--canfar`, `--root`, `--n`; Ray connection; node sampler |
| `work.py` | the 0.5-2 s numpy/astropy unit of test 1 (function and command) |
| `t1_remote.py` | `@ray.remote` with a bounded window: the short Python example |
| `t1_array.py` | the same through `canfar_workload.array_ray.ray_array` |
| `prepare.py` | manifests for `canfar lab array` (`--on ray`, `--on sessions`, `--on batch`) |
| `t2_megacam.py` | TAP selection (seeded), per-CCD cutouts, astroscrappy + sep + PSF, seeing maps |
| `t3_xmatch.py` | MegaCam × Gaia DR3 offsets per CCD; synthetic N × N on HEALPix pixels |
| `t4_faults.py` | lost-worker retry and scale-down; `kill` deletes one of your own workers |
| `collect.py` | `results/summary.json`, CSVs, PNGs, `report.html` |

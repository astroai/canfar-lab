# Ray on CANFAR: a measured demo

Four tests that compare a per-user, autoscaled Ray cluster on CANFAR with
one container per job: a CANFAR batch (`canfar create batch --replicas N`),
or one headless session each, the way cloud_scheduler and condor run work
there. The number that matters most is **how long the whole job takes**,
first submit to last result.

For the user it is the same command either way:

```bash
canfar create batch astroai/improc:26.12 --replicas 256 -- python3 work.py --out /arc/...  # containers
canfar lab array run -n 256                             -- python3 work.py --out /arc/...  # Ray
```

Both give each replica `CANFAR_REPLICA_INDEX` and `CANFAR_REPLICA_COUNT`.
`canfar lab array` starts your Ray cluster if you have none; the cluster
adds workers while replicas wait and removes them when idle. Every script runs small on a laptop or a session (a
local Ray) and full size on CANFAR with `--canfar`. `collect.py` turns the
outputs into JSON, CSV, plots and a report page.

| Test | What it shows | Small (local) | Full (`--canfar`) |
|---|---|---|---|
| 1. Many small tasks | total time, time to first result, tasks/s, most running at once, per-task overhead: the same replicas on Ray, as a CANFAR batch and as one session each; 100k on Ray | 40 head-to-head, 400 on Ray | 256 head-to-head, 100k on Ray |
| 2. MegaCam per CCD | real image processing, one task per CCD, data fetched per extension | 2 exposures × 6 CCDs | 10 exposures × 36 CCDs |
| 3. Crossmatch (xmatcher) | HEALPix-partitioned crossmatch: MegaCam × Gaia DR3, and synthetic N × N | 10⁶ × 10⁶ | 10⁸ × 10⁸ |
| 4. Faults | a worker deleted mid-run; its tasks rerun; the cluster scales to 0 | node removed from a 3-node local Ray | a `ray-as-*` worker session deleted |

Only public data, read anonymously: CADC (TAP and the data service) and the
ESA Gaia archive.

## What Ray adds over one container per job

- **Total time.** A task starts in a fraction of a second on a warm worker;
  a session per job pays scheduling and container start every time. For
  tasks of seconds, that start-up is most of the job.
- **Nothing to set up.** `canfar lab array run` starts the cluster if
  needed; pools scale with the queue (`max=auto`): workers are added while
  tasks wait and removed when idle, down to zero.
- **Python, not just commands.** `@ray.remote` or `ray_array(fn, units)`
  calls a function and gets its result back; tasks share data through
  Ray's object store instead of files.
- **Failures handled for you.** A task lost with its worker runs again on
  its own budget, apart from the job's `retries`; the ledger on `/arc`
  resumes a stopped run.
- **Same script.** A script written for `canfar create batch` runs
  unchanged under `canfar lab array run`, so trying Ray costs nothing.

One session per job is still fine for a workflow that already speaks
HTCondor, PanDA or Parsl (Rubin BPS), or for hour-long jobs whose start-up
is noise. A Ray cluster needs the same Ray and Python on every node.

## Run it small (local Ray)

```bash
pip install "canfar-lab>=0.10.3" "ray[default]==2.61.0" astropy sep astroscrappy healpy \
    polars matplotlib "xmatcher==0.7.2"
cd examples/ray-demo
python t1_remote.py                  # 1a: @ray.remote with a bounded window
python t1_array.py                   # 1b: the same through ray_array (ledger, retries)
python prepare.py                    # work.py in ./runs, and prints the commands
canfar lab array run -n 40 --local --ledger runs/t1-h2h-ray -- \
    python3 runs/work.py --out runs/out/t1h2hray                   # 1c: the CLI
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
# from 0 workers, deleted after 3 idle minutes, no maximum. (Without this,
# `canfar lab array run` starts a cluster with the default pools.)
canfar lab cluster start --pool demo:cores=8,ram=32,image=improc --idle-timeout-minutes 3

# 1. Many small tasks
canfar lab run t1_remote.py -- --canfar --root "$DEMO"
canfar lab run t1_array.py  -- --canfar --root "$DEMO"
python prepare.py --canfar --root "$DEMO"     # prints the commands below with your paths
W="$DEMO/work.py"; O="$DEMO/out"
canfar lab array run -n 100000 --max-in-flight 2000 --no-logs --ledger "$DEMO/t1-cli" \
    -- python3 "$W" --out "$O/t1ray"                                       # 100k
# the head-to-head: the same 256 replicas (a batch's most), three ways
canfar lab array run -n 256 --ledger "$DEMO/t1-h2h-ray" -- python3 "$W" --out "$O/t1h2hray"
# (batch needs a Science Platform release with batch sessions; until then
#  the fanout run below is the one-container-per-replica side)
date +%s.%N > "$O/t1h2hbatch.submitted"
canfar create batch images.canfar.net/astroai/improc:26.12 --name t1h2hbatch \
    --replicas 256 --cpu 1 --memory 4 -- python3 "$W" --out "$O/t1h2hbatch"
canfar lab fanout run "$DEMO/t1-h2h-sessions.yaml" --ledger "$DEMO/t1-h2h-sessions" --poll 10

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

## What each number means

- **total time** (wall): first submit until the last task's result is back.
  The headline number: shorter is better.
- **most at once**: the most replicas running at the same moment, from
  each replica's start and end; it shows how wide each way got.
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
| `work.py` | the 0.5-2 s numpy/astropy unit of test 1 (function, or command taking `CANFAR_REPLICA_INDEX`) |
| `t1_remote.py` | `@ray.remote` with a bounded window: the short Python example |
| `t1_array.py` | the same through `canfar_workload.array_ray.ray_array` |
| `prepare.py` | copies `work.py`, writes the `fanout` manifest, prints the test 1 commands |
| `t2_megacam.py` | TAP selection (seeded), per-CCD cutouts, astroscrappy + sep + PSF, seeing maps |
| `t3_xmatch.py` | MegaCam × Gaia DR3 offsets per CCD; synthetic N × N on HEALPix pixels |
| `t4_faults.py` | lost-worker retry and scale-down; `kill` deletes one of your own workers |
| `collect.py` | `results/summary.json`, CSVs, PNGs, `report.html` |

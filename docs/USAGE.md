# canfar lab usage

**`canfar lab`** (standalone `canfar-lab`) is the in-session CLI on AstroAI images
([CANFAR Science Platform](https://www.opencadc.org/canfar/)).

It does project environments (`init` / `save` / `resume`), the Ray cluster
(`cluster start` / `run`), agents, kernels, and session status.

| Tool | Role |
|------|------|
| [`canfar`](https://github.com/opencadc/canfar) | Auth, session lifecycle, `canfar data` |
| CADC clients (`cadcget`, `vcp`, …) | Archive and VOSpace I/O |
| [Session images](https://github.com/astroai/canfar-containers) | `images.canfar.net/astroai/*` only (`terminal`, `notebook`, `vscode`, `marimo`, Ray) — never `skaha/*` |

| Doc | Scope |
|-----|--------|
| **USAGE.md** (this file) | Where to work, storage, Ray, agents |
| [help.md](help.md) | Cheat sheet |
| [cli.md](cli.md) | Flags and every command |
| [config.md](config.md) | Optional `~/.canfar/lab/config.yaml` |

In a session: `canfar lab help` · `less /opt/astroai/USAGE.md` (image user guide).

Platform: [opencadc.github.io/canfar](https://opencadc.github.io/canfar/)

---

## Where you work

```mermaid
flowchart TB
  subgraph outside [Laptop or browser]
    SP[Science Portal]
    CF["canfar login / create / ps"]
  end
  subgraph session [AstroAI session]
    AL["canfar lab"]
    PM[pixi / uv]
    NB[Jupyter / marimo]
    CADC[vcp / cadcget / …]
    Ray[Ray jobs]
  end
  SP --> session
  CF --> session
  AL --> PM
  AL --> NB
  AL --> CADC
  AL --> Ray
```

| Where | What you do | Tools |
|-------|-------------|--------|
| **Laptop / browser** | Log in, start and stop sessions | Science Portal, or `canfar login` / `create` / `ps` |
| **Inside a session** | Code, notebooks, training, agents | `canfar lab`, Jupyter, pixi/uv, CADC clients |

### Notebook-first

1. [Science Portal](https://www.canfar.net/science-portal) → **CANFAR Studio**
   (`images.canfar.net/astroai/studio`), then the **JupyterLab** or **marimo** tab.
2. Jupyter: `/opt/astroai/notebooks/starter.ipynb`.
3. Marimo: `$WORK/notebooks/starter.py`.
4. `canfar lab status` for paths and quotas.
5. Keep results with `canfar data` or `vcp`. There is no `canfar lab` VOSpace wrapper.

---

## Install

```bash
pip install canfar-lab
canfar lab --help
```

Do not pass `--user`. On a CANFAR session that writes `/arc/home/.local`. If the image Python is not writable, `uv pip install --python /opt/canfar canfar-lab`. Upgrade with `pip install -U canfar-lab`. Images that already include the package ship `canfar-lab` on PATH (`/opt/canfar`).

From a checkout, `./scripts/ci.sh` is the development gate.

---

## Code propagation (sessions + jobs)

On CANFAR, **local code always lives under `$WORK`**, which defaults to
**`$SCRATCH/src`** (same as `$SRCDIR`). That tree survives container OOM
restarts but **dies with the session**. Never put project code in
`/arc/home` or `$HOME/.local`.

Workers and new pods **do not** see another pod's `/scratch`. Pick an
explicit propagation mode before `canfar lab run` / headless jobs:

| Mode | What moves | When to use | How |
|------|------------|-------------|-----|
| **1. GitHub push → pull** | Source only (deps via pixi/uv on install) | Default for WIP on your fork | Push to `origin` (sfabbro fork). On the job/session: `canfar lab clone <fork/repo> --update` (ff-only to latest origin tip) or `--ref <branch\|sha>` to pin. Print SHA is the receipt. |
| **2. `canfar lab save` / `resume`** | Your **session**: code (with uncommitted work), branches, lockfiles, agent chats, open tabs | Pick up where you left off in your next session | `canfar lab save`; next session `canfar lab resume`. Not for other pods: jobs still need mode 1 (see [Pick up where you left off](#pick-up-where-you-left-off)). |
| **3. VOSpace tarball** | Source **and** usually need deps inside or a matching save | Share a frozen tree without git, or headless cold start | Pack under `vos:$USER/astroai/<name>.tar.zst` (or `arc:`), unpack into `$WORK` on the worker. You own the layout; CLI does not auto-pack yet. |
| **4. Env save + VOSpace (2+3)** | Lockfiles + code tarball | Reproducible headless: same env + same source blob | `canfar lab save mylab --env-only --full` to home/project; upload code tarball to `vos:$USER/astroai/`; job restores both into `$WORK`. |

**Same-session Ray jobs:** `canfar lab run train.py` packages the script's
directory as Ray `working_dir` (local tree). Still push/save before the
session ends if you need the work later.

**Secure "latest fork" (mode 1):** always `git push origin` from the
interactive session, then on the consumer `canfar lab clone … --update`
(refuses dirty trees unless `--force`). Prefer `--ref <sha>` for pinned
science runs.

```bash
# Interactive session
cd "$WORK/torchsky"          # → /scratch/src/torchsky on CANFAR
git push -u origin HEAD
canfar lab save                 # this session, for your next one

# New session / headless prelude
canfar lab clone sfabbro/torchsky --update          # latest origin tip + SHA printed
# or: canfar lab clone sfabbro/torchsky --ref abc1234
pixi run python train.py
```

## First project

```bash
canfar lab init mylab
cd "$WORK/mylab"
pixi add numpy
pixi run python -c "import numpy; print(numpy.__version__)"
canfar lab save
```

Clone (needs `gh auth login` once):

```bash
canfar lab clone owner/repo
canfar lab clone owner/a owner/b
canfar lab clone --from-env mylab owner/repo
canfar lab clone owner/repo --update              # refresh existing checkout
canfar lab clone owner/repo --ref topic
canfar lab clone owner/repo --dir ~/src           # persist on /arc/home
canfar lab clone owner/repo --dir /arc/projects/mygroup
```

## Pick up where you left off

`$SCRATCH` is wiped when a session ends. A **snapshot** keeps what you need to
carry on, on `/arc`; **Resume** brings it all back in one step:

| Part | Saved | Resumed |
|------|-------|---------|
| Code | The code folder (`$SCRATCH/src`) with uncommitted and untracked work. Code already on `/arc` (`~/src`, a project folder) is not copied: each repo's remote, branch and HEAD are recorded, plus a `git bundle` of unpushed commits, the uncommitted diff and untracked files (each up to 50 MB, `CANFAR_LAB_SNAPSHOT_DIFF_MB`). | Unpacked, or cloned from the remote at the branch with the saved work on top. A folder that exists is kept (`--yes` moves it aside). |
| Environments | `pixi.lock`, `uv.lock`, `pyproject.toml`, `environment.yml`, `requirements*.txt` (not `.pixi` / `.venv`: `--full` keeps them). | `pixi install` / `uv sync` with `--install` or the Settings **Resume** button; otherwise the command is printed. |
| Chats | Chat (dsh) history, and the Terminal agents' conversations: Claude Code, Grok Build (Cursor), Codex, Pi, Oh My Pi, OpenClaw. Up to 200 MB (`CANFAR_LAB_SNAPSHOT_CHATS_MB`); caches and binaries are not kept. | Merged into this session; nothing is overwritten. `claude --resume`, `codex resume` … find them. |
| Tabs | Open Studio tabs and their files, and the JupyterLab workspace name. | Studio reopens them (`GET /api/session/tabs`). |

```bash
canfar lab save                      # snapshot named by date and time
canfar lab save before-refactor      # a name you choose
canfar lab resume                    # the newest snapshot
canfar lab resume --list             # what is there
canfar lab resume before-refactor --install
canfar lab save --to /arc/projects/GROUP/snapshots     # off your home quota
canfar lab resume --from /arc/projects/GROUP/snapshots
```

In Studio, **⚙ Settings** saves automatically every 30 minutes and when the
session ends, and a new session starts with **Pick up where you left off**:
one click resumes the newest snapshot (or, with "bring back my latest save",
it happens at start). Settings → Code → Snapshots also picks the snapshot
folder (or set `CANFAR_LAB_SNAPSHOTS_DIR`, or `snapshots_dir` in
`~/.canfar/lab/config.yaml`; see [config.md](config.md)).

Snapshots live in `~/.canfar/lab/snapshots/<name>/` by default. A save that would not fit
keeps branches and unpushed work instead of a full copy, and says so. Saves
after the first hard-link unchanged parts, so the save at session end is
usually quick. Automatic saves beyond the last 5 are pruned; yours never are.

Older environment-only saves (`~/.canfar/lab/saves/`) still resume with
`canfar lab resume NAME`; `canfar lab save NAME --env-only` makes one.

---

## Storage

| Tier | Env / path | Lifetime | Use for |
|------|------------|----------|---------|
| Source | `SRCDIR` (`$SCRATCH/src` on CANFAR; `WORK` is the same path) | Session (survives container OOM) | Code, pixi/uv projects |
| Scratch | `SCRATCH` (`/scratch`) | Session | Datasets, caches |
| Home | `/arc/home/<you>` | Persistent | Config, saves, certs |
| Projects | `/arc/projects/<group>` | Persistent | Shared data and team saves |

```bash
canfar lab status
canfar lab status --all
canfar lab clean --yes          # ~/.cache on home (not scratch caches)
canfar data …
vcp ./local.fits vos:…
```

---

## Ray cluster and jobs

Usual path: one autoscaling cluster per user, then jobs whose tasks ask for
what they need. Same as Studio **⚙ Settings → Cluster → Start a cluster**.

```bash
canfar lab cluster start                # head (a headless session); workers come on demand
canfar lab run --cpus 2 train.py        # submit and wait; prints the job's log at the end
canfar lab cluster status               # per pool: running / starting / pending, last error
canfar lab cluster stop -y              # deletes the workers and the manager
```

`cluster start` launches the **ray-manager** as a headless session (no
interactive-session slot) and waits until Ray is up (a new session usually
takes 1-3 minutes). It prints the Jobs address and the Ray Dashboard URL:
`http://<head pod IP>:8265`. That address works from your CANFAR sessions
only (pod network), not from your laptop. From a browser, open
`<your CANFAR Studio session URL>/ray/`: Studio proxies the dashboard and adds
the token (`~/.ray/auth_token`) for you. `--mode contributed` gives the manager a Skaha URL and
web UI instead, at the cost of an interactive slot.

`canfar lab run` names the job, prints when it is submitted and each status
change, and exits with the job's result. `--cpus 0` (the default) runs the
driver on the head; `--cpus 2` reserves two CPUs for it, so it runs on a
worker (the cluster adds one if none is free). Ctrl-C stops waiting; the job
keeps running (`canfar lab jobs logs <id>`, `canfar lab jobs stop <id>`).

Run `cluster start` again to change the cluster. Pool and idle-timeout
changes apply to the running cluster within seconds (Ray's autoscaler, v1 or
v2, re-reads the config every update) and `start` lists each one. Changing
the manager itself (`--mode`, `--autoscaler-version`,
`--gcs-reconnect-timeout`, its image or size) needs a new manager: `start`
names the setting and replaces it, but not while jobs are running unless
`--force`.

### Node pools

Your workloads share the cluster through typed pools; each pool is a Ray node
type with its own image, shape and maximum:

| Pool | Shape | Max | Image |
|------|-------|-----|-------|
| `cpu` | flexible 2c/8G | auto | `ray-worker` |
| `cpu-io` | flexible 4c/16G | auto | `improc` |
| `mem-xl` | fixed 8c/64G, flexible fallback | 2 | `ray-worker` |
| `gpu` | fixed 4c/16G + 1 GPU | 1 | `ray-worker` |

**No maximum to choose.** `auto` (the default for `cpu`, `cpu-io` and new
pools) means the pool has no ceiling of its own: workers are added while
tasks are waiting, a few at a time (`max_pending`), and removed when idle,
down to zero. CANFAR is the limit: a launch it refuses, or one that stays
Pending past the pool's budget, makes the pool back off and try again later.
Say what one task needs (`num_cpus`, `memory`), not how many machines. Give
`max=N` when you want a ceiling (a quota between your own workloads, or a
demo you want to keep small); `mem-xl` and `gpu` keep theirs.

**Worker images.** Any Ray-ready image runs a pool: `ray-worker` (Ray
only, the default), the science images `improc` and `specproc` (their venv
carries the cluster's exact Ray), or your own image as a full reference
(`image=images.canfar.net/<project>/<name>:<tag>`). Short names resolve to
`images.canfar.net/astroai/<name>:<tag>` with the cluster's tag. Workers start
with the command `/opt/astroai/bin/start-ray-worker.sh`, whatever the image's
own entrypoint, so a custom image needs that script (from canfar-containers
`ray/worker/start-worker.sh`), `ASTROAI_RAY_VENV` pointing at its Ray venv,
and the cluster's Ray version. In Studio, Settings → Cluster picks the image
for each pool and keeps it in the cluster's config, so **Start** reuses it.
`ray-worker-improc` is retired: a pool naming it now runs `improc` (`start`
says so). If a worker shows its image cannot run Ray (no worker script, no
Ray, or another Ray version), the pool stops launching and `cluster status`
says why; changing the pool's image or running `cluster start` again lifts it.

Flexible pods start in under a minute on a full platform; fixed requests can
wait for hours, so a fixed pool that stays Pending past its budget falls back
to a flexible pod. Workers advertise `memory` and `object_store_memory` from
the pool's RAM (capped by the pod's limit). Pin tasks with the pool's
resource:

```python
import ray

ray.init()


@ray.remote(num_cpus=4, resources={"pool_cpu_io": 1})
def fetch(exposure: str) -> str: ...


@ray.remote(num_cpus=8, memory=40 * 2**30, resources={"pool_mem_xl": 1})
def assemble(tile: str) -> str: ...
```

**cfhtcast and pensus on one cluster.** Downloads on `cpu-io` (with the
improc image), big-memory assembly on `mem-xl`; a pool's `max` is its quota
when you set one, and each scales to zero when its workload is idle:

```bash
canfar lab cluster start --pool cpu-io:max=8 --pool mem-xl:max=2
canfar lab run cfhtcast_fetch.py        # tasks pin pool_cpu_io
canfar lab run pensus_assemble.py       # tasks pin pool_mem_xl
```

A pixi environment on `/arc` as the task interpreter (same Python minor and
Ray version as the cluster):

```python
ray.init(
    runtime_env={
        "py_executable": "/arc/projects/<group>/envs/cfhtcast/.pixi/envs/default/bin/python"
    }
)
```

### Security and limits

- The cluster uses Ray token auth. The manager creates `~/.ray/auth_token`
  (0600, on `/arc`); `canfar lab run`, `jobs` and `cluster status` send it.
  Nobody else on the pod network can submit jobs or open the dashboard. A
  wrong token is reported as such ("refused your Ray token"), a missing one
  as "no Ray token" with the path looked at, not as an unreachable cluster.
- `cluster stop` deletes the session running the `ray-manager` image first,
  waits for it to go, then deletes the sessions named like autoscaler workers
  (`ray-as-<cluster>-<pool>-…`) until none has appeared for 30 s, so a worker
  the autoscaler was creating as it stopped is caught too (this takes about
  half a minute, at most four). It also deletes the fixed workers an older
  manager recorded by session ID. Nothing else: your other headless jobs keep
  running.
- `cluster start` never replaces a manager with running jobs unless
  `--force`. A head restart ends running work: workers wait
  `--gcs-reconnect-timeout` seconds (default 60) for the head, then exit.
- Your sessions find a headless manager through
  `~/.canfar/lab/ray/clusters/<name>/head.json` (head pod IP and ports), which
  the manager writes at boot.

Optional: `export CANFAR_RAY_JOBS_ADDRESS=…` overrides discovery (`cluster
start` prints the line). Inside the manager session the default is localhost.
`canfar lab status` is this session's quota, not the cluster.

```bash
canfar lab cluster dashboard            # Ray Dashboard URL
canfar lab jobs list
```

When Skaha refuses to start a worker or the manager, `cluster status` (or
`cluster start`) shows Skaha's text and what to do: a Harbor image tag needs
the `headless` label (`contributed` for a contributed manager), a private
image needs `canfar registry login images.canfar.net`, and HTTP 401 means
`canfar login`.

Do not use `ray job submit`. The job command is `canfar lab run`.
Shared data on `/arc`; `/scratch` is per-pod.
More: [containers RAY.md](https://github.com/astroai/canfar-containers/blob/main/docs/RAY.md).

### Many independent jobs: `canfar lab run -n N`

```bash
canfar lab run -n 1000 python fit.py            # 1000 replicas of `python fit.py`
canfar lab jobs                                 # your runs; `jobs status NAME` for one
canfar lab jobs logs NAME --replica 7           # one replica's output
canfar lab jobs stop NAME                       # stop; the same `run` again resumes
```

Like `canfar create batch --replicas 1000`, each replica gets
`CANFAR_REPLICA_INDEX` (0-999) and `CANFAR_REPLICA_COUNT`, so the same
script (and the `canfar.helpers.distributed` `stripe`/`chunk` helpers) runs
either way. Here each replica is a Ray task on your cluster: it starts in
well under a second on a warm worker, and the cluster is started for you if
needed and adds and removes workers by itself. Replicas run in the folder
you are in (outside /arc it is copied to the workers; write results to
/arc). `--maxfail F` stops the run once that share has failed; a replica
lost with its worker runs again. The run keeps going when your session
closes; run the same command again to resume it. From Python,
`ray_map(fn, units, ledger=...)` (`canfar_workload.replicas_ray`) does the
same for any function. Details: [cli.md](cli.md#canfar-lab-run).

### Many independent jobs without Ray

`canfar lab fanout run manifest.yaml` launches one headless session per unit
(flexible first, at most `max_active` at once, retries) and keeps a ledger on
`/arc`, so you can stop it and resume from another session. One supervisor
runs a ledger at a time. Set `done_marker` when a unit must not run twice.
`canfar lab run --manifest` takes the same file. Format:
[cli.md](cli.md#canfar-lab-fanout).

---

## Working with `canfar`

```bash
canfar login
canfar create --name demo contributed images.canfar.net/astroai/studio:latest
canfar ps
canfar open <session-id>             # in a browser
canfar lab open jupyter              # inside a session: a tab's URL
canfar delete <session-id>
cadcget …
vls vos:…
```

`canfar lab status` includes `canfar auth show` and `canfar ps` when `canfar` is on PATH.

---

## Command map

| Goal | Command |
|------|---------|
| Banner | `canfar lab` |
| New project | `canfar lab init NAME` |
| Clone + install | `canfar lab clone REPO` |
| Save this session | `canfar lab save [NAME]` |
| Pick up where you left off | `canfar lab resume [NAME]` |
| This session’s quota | `canfar lab status` |
| Free home space | `canfar lab clean` |
| Start Ray cluster | `canfar lab cluster start` |
| Is the cluster up? | `canfar lab cluster status` |
| Run a job | `canfar lab run SCRIPT` |
| Your runs and jobs | `canfar lab jobs` |
| Cluster pools | `canfar lab cluster pools` |
| Many independent jobs (Ray) | `canfar lab run -n N COMMAND` |
| Many headless jobs | `canfar lab fanout run MANIFEST` |
| Studio tab URL | `canfar lab open [chat\|terminal\|jupyter\|marimo\|vscode\|settings\|FILE]` |
| Studio on a laptop | `canfar lab studio` |
| Agents | `canfar lab agent setup` / `install` / `verify` |
| Free local model for Chat | `canfar lab model use local` / `use provider` |

Flags: [cli.md](cli.md).

### A free local model for Chat

`canfar lab model use local` runs Gemma 4 E2B on this session's CPU (needs 6 GB
of RAM and 2 cores; weights go to `$SCRATCH`). `canfar lab model use provider`
turns it off and restores your previous Chat model. `canfar lab model status`
shows where things are. Operators: `canfar lab model stage --to DIR` and
`CANFAR_LAB_MODEL_DIR`; details in [studio.md](studio.md#a-free-local-model-opt-in).

Two sessions share `/arc/home` — what is safe to run concurrently and where
agent runtimes live: [concurrency.md](concurrency.md).

---

## Shell completion

```bash
canfar-lab --install-completion bash   # or zsh, fish
canfar lab help -c "agent l"<TAB>
canfar lab agent install <TAB>
```

---

## AI coding agents

Agent configs stay on `/arc` home; CLI binaries install to `$SCRATCH/.local/bin`
(fast local disk — `/arc` NFS is too slow for CLI installs). Skills:
``npx skills add …`` (skills.sh) — not managed by AstroAI. Caches and agent
runtime DBs also use `$SCRATCH`.

```bash
canfar lab agent list
canfar lab agent install kilo
# CLIs land on $SCRATCH/.local/bin (override: CANFAR_LAB_BIN_DIR)
canfar lab agent setup hermes
canfar lab agent setup --all
npx skills add astroai/canfar-skills
canfar lab agent plugins install ray-manager-mcp
canfar lab agent update
canfar lab agent verify --fix
```

Skill packs (SKILL.md) install via **`npx skills`**, not AstroAI plugins. Example:

```bash
npx skills add astroai/canfar-skills
# third-party writing / science skills: npx skills add <owner/repo> …
```

Upgrade lab in a running session (no image rebuild):

```bash
uv pip install --python /opt/canfar canfar-lab
hash -r
```

---

## Troubleshooting

| Symptom | What to run |
|---------|-------------|
| Paths / caches under `$HOME` | `canfar lab env export` in a login shell (`bash -l`) |
| Env save failed | `canfar lab status` (quota) |
| Cluster not up | `canfar lab cluster status`, then `cluster start` |
| Kernel missing | `canfar lab kernel ensure` |
| `canfar` unknown | You are not on an AstroAI image |
| All help | `canfar lab help` |

---

## See also

- [canfar-containers USAGE](https://github.com/astroai/canfar-containers/blob/main/docs/USAGE.md)
- [CANFAR client docs](https://opencadc.github.io/canfar/)

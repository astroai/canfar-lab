# CLI reference

Power-user reference for **`canfar lab`** (standalone `canfar-lab`). Session create/delete and archive I/O
use **`canfar`** — [opencadc.github.io/canfar](https://opencadc.github.io/canfar/).

`canfar lab` is the in-session CLI: project env (`init` / `save` / `resume`),
Ray cluster and jobs (`cluster` / `run` / `jobs`), agents, kernels, and
session status. `canfar lab status` is this session’s quota. `canfar lab cluster status`
is whether the Ray cluster is up.

Global flags (most commands accept these **before** the subcommand, e.g. `canfar lab --json status`. Several commands also accept the same flags **after** the subcommand name — see examples below):

| Flag | Description |
|------|-------------|
| `--json` | Machine-readable output. Always one JSON document on stdout, also on failure: `{"ok": false, "error", "exit_code", "hint"?}` |
| `--yes` / `-y` | Non-interactive; skip confirmations |
| `--dry-run` | Show actions without executing |
| `--quiet` / `-q` | Minimal output |
| `--version` / `-V` | Show version |

## Top-level commands

### `canfar lab`

Brief status banner when invoked with no subcommand.

### `canfar lab init NAME`

Create a pixi or uv project under the work directory.

```bash
canfar lab init mylab
canfar lab init mylab --uv --no-git
canfar lab init mylab --dir ~/src
canfar lab --dry-run init mylab      # say what would be created; create nothing
canfar lab --json init mylab         # {"ok": true, "path": ..., "kind": "pixi"}
```

### `canfar lab clone REPO [REPO…]`

Clone via `gh` into `$WORK` (on CANFAR: `$SCRATCH/src`) and install dependencies.
Bare names prefer **your GitHub user fork**, then `astroai/`. Several repos clone
one after another.

```bash
canfar lab clone myproject
canfar lab clone sfabbro/torchsky
canfar lab clone sfabbro/torchsky --update          # fetch+ff origin tip if dest exists
canfar lab clone sfabbro/torchsky --ref topic   # or a commit SHA
canfar lab clone sfabbro/torchsky --update --ref abc1234
canfar lab clone --from-env ml-base owner/repo
canfar lab clone owner/repo --to $SRCDIR/custom
```

`--update` is how jobs/sessions **securely refresh** to the latest pushed tip on
`origin` (fast-forward only; refuses dirty trees unless `--force`). Prints the
short HEAD SHA after clone/update. Forks get an `upstream` remote when GitHub
reports a parent. `--dir` sets the parent source directory (any number of
repos). `--to` is the exact destination for one repo only. With `--json`,
stdout is one document with a row per repo (`cloned`, `updated`,
`would-clone`, `would-update` or `failed`).

```bash
canfar lab clone owner/a owner/b
canfar lab clone owner/repo --dir ~/src
canfar lab clone owner/repo --dir /arc/projects/mygroup
```

### `canfar lab run`

`canfar lab run SCRIPT` runs a Python script on your Ray cluster and waits
until it finishes. `canfar lab run -n N COMMAND` runs a command N times
([replicas](#canfar-lab-run--n-n-replicas)). Both start your cluster if none
is running. Discovers the Running ray-manager automatically (or uses
`CANFAR_RAY_JOBS_ADDRESS` / `--address` if set). Inside the manager,
localhost is the default. Do not use `ray job submit`.

Options go before the script; everything after it is the script's (a first
`--` after it is dropped). A run option written after the script, as in
`canfar lab run train.py --cpus 2`, is refused with the right order.

```bash
canfar lab run --cpus 2 train.py
canfar lab run --cpus 2 --gpus 1 --memory 8GiB src/train.py --epochs 3
```

The script's folder (or `--cwd`) is uploaded as the job's working directory.
`--cpus` reserves CPUs for the driver (default 0: the driver runs on the
head and only its tasks need workers). Tasks' own `num_cpus`, `memory` and
pool resources are what make the autoscaler add workers. Progress (submitted,
pending, running, finished) goes to stderr, the job's log to stdout; the exit
status is the job's. Ctrl-C and `--timeout` stop the wait, not the job: the
status line then shows the job still running (exit 1), and `canfar lab jobs
wait <id>` waits again.

### `canfar lab cluster`

One Ray cluster per user. Workloads share it through typed node pools.

| Command | What it does |
|---------|----------------|
| `cluster start` | Write the cluster config (`~/.canfar/lab/ray/clusters/<name>/`), start the manager if needed and wait until it is ready. Ray adds `ray-as-*` workers per pool when jobs need them |
| `cluster status` | Cluster, manager and dashboard URLs, Ray nodes (or why they are unknown), the manager's CANFAR login, and per pool: running/starting/pending (oldest Pending age), launches, failures, refusals, OOM kills, backoff and the last error with its age |
| `cluster pools` | Pools, launch shapes and the Ray resource each pool advertises |
| `cluster stop` | Delete the manager, then the workers (the config stays). It deletes only the session running a `ray-manager` image and sessions named like autoscaler workers (`ray-as-<cluster>-<pool>-s<n>-<ms>…`), sweeping until none has appeared for 30 s so a worker created as the manager went is not left behind; your other sessions are never touched |
| `cluster dashboard` | Print the Ray Dashboard URL. `proxy` / `iframe` for notebooks |

`start` options:

| Option | Meaning |
|--------|---------|
| `--pool SPEC` (repeat) | `cpu-io`, `mem-xl`, `gpu`, `cpu` (built-ins), a built-in with overrides (`cpu-io:max=16,image=specproc`), or a new pool (`mine:cores=4,ram=16,fixed`). `max=auto` (the default for `cpu`, `cpu-io` and new pools) sets no ceiling: CANFAR's refusals and pending budgets limit the pool; `max=N` sets one. Keys: `cores ram gpus min max max_pending pending image fixed flexible res.NAME=N label.K=V`. `image`: `ray-worker` (default), `improc`, `specproc` (resolved to `images.canfar.net/astroai/<name>:<cluster tag>`) or a full `registry/project/name:tag` with the cluster's Ray; `ray-worker-improc` is retired and read as `improc`. Replaces the cluster's pools |
| `--pools-file FILE` | YAML/JSON `pools:` mapping (`from: <built-in>` to start from one) |
| `--name` | Cluster name (default `default`) |
| `--mode` | `headless` (default): the manager is a headless session, no interactive slot; clients use the head pod IP from `head.json`. `contributed`: a Skaha URL and web UI, uses a slot |
| `--autoscaler-version 2` | Ray autoscaler v2 (default v1) |
| `--idle-timeout-minutes N` | Delete idle workers after N minutes (default 5) |
| `--gcs-reconnect-timeout S` | How long workers survive a lost head (Ray default 60 s) |
| `--force` | Replace a manager even while jobs are running |
| `--min-workers --max-workers --cores --ram --gpus` | Shape a single `cpu` pool (built-in: 0-auto workers of 2c/8G); other pools are dropped. Each applies when given, whatever its value |

```bash
canfar lab cluster start
canfar lab cluster start --pool cpu-io --pool mem-xl     # cpu-io runs improc
canfar lab cluster start --pool cpu:image=specproc,max=4
canfar lab cluster pools
canfar lab cluster status
canfar lab cluster stop -y
```

`start` is safe to run again. Pool and idle-timeout changes apply to the
running manager (Ray autoscaler v1 and v2 both re-read the config every
update); `start` lists each change it applied, or says there were none.
Changing the manager itself (mode, image, size, autoscaler version, GCS
timeout) replaces it and names the setting, but never while jobs are RUNNING
or PENDING unless `--force`; if Skaha does not delete the old manager, `start`
changes nothing and says so. If the manager session fails to start, `start`
stops waiting and shows Skaha's reason. `--timeout` (default 1800 s) bounds
the whole wait. Another session's `start` or `stop` holds
`~/.canfar/lab/ray/control.lock`; a second one waits up to 120 s
(`CANFAR_LAB_CLUSTER_LOCK_TIMEOUT`), then stops with the lock's path. A lock
left by a session that died is taken over after 10 minutes.
`--json` returns `cluster`, `mode`, `manager_url`, `jobs_address`,
`dashboard_url`, `dashboard_hint`, `cluster_phase`, `joined_workers`,
`autoscaling`, `pools`, and `created_manager`, `replaced_manager` (with
`manager_changes`) or `reused_manager` (with `live_changes`).

A headless manager's URLs are `http://<head pod IP>:5000` (manager API) and
`:8265` (Jobs API and Ray Dashboard), reachable from your CANFAR sessions
only. The manager writes them to `~/.canfar/lab/ray/clusters/<name>/head.json`
(`session_id`, `ip`, `port`, `dashboard_port`, `manager_port`, `mode`,
`started`). In a browser, CANFAR Studio serves the dashboard at
`<Studio session URL>/ray/`.

Pin tasks to a pool with its resource: `@ray.remote(resources={"pool_cpu_io": 1})`.

Authentication: every client sends the Ray token from `~/.ray/auth_token`
(the manager creates it, 0600). `run`, `jobs` and `cluster status` do this
for you, and say so when the cluster refuses the token. A launch Skaha
refuses carries Skaha's text and a hint: the Harbor `headless` (or
`contributed`) label on the image tag, `canfar registry login
images.canfar.net` for a private image, or `canfar login`.

### `canfar lab fanout`

Many independent units as headless sessions, without Ray: at most N at once,
flexible first, retries, and a resumable ledger.

| Command | What it does |
|---------|----------------|
| `fanout run MANIFEST` | Launch and supervise until every unit is done or failed (`--once` for one step, `--dry-run` (or `canfar lab --dry-run`), `--max-active`, `--ledger DIR`, `--poll S`) |
| `fanout status MANIFEST` | Counts per state; failed units with Skaha's or the log's last error (`--json`) |
| `fanout cancel MANIFEST` | Stop a fanout: delete its live sessions (tracked or not) and stop a running supervisor; units go back to queued |

```yaml
name: cfhtw3
image: improc
cmd: bash
args: /arc/projects/cfht/run_unit.sh {unit}   # no `$`; Skaha splits on spaces
shape: {flexible: true, cores: 4, ram_gb: 16}
max_active: 8
retries: 2
done_marker: /arc/projects/cfht/out/{unit}/DONE
units: [w3-001, w3-002, w3-003]
```

Sessions are `fo-<name>-<unit>-a<attempt>`. The ledger
(`~/.canfar/lab/fanout/<name>/ledger.json` and `events.jsonl`) lives on
`/arc`: stop `fanout run` and start it again from any session to resume.
Each launch is written to the ledger before Skaha is asked, so a supervisor
killed mid-launch does not run that unit twice. One supervisor per ledger:
`fanout run` holds `<ledger>/supervisor.lock` and a second one is refused
while the first runs. The holder renews it every step and between Skaha calls
of a long step; another supervisor takes it over only after it has gone
unrenewed for the stale age (at least 300 s, 5 polls). Renewal never writes
over another supervisor's lock (it is moved aside and checked, then replaced
by a hard link that fails if a new lock exists), so a supervisor that lost it
stops at its next renew. One limit: a supervisor frozen past the stale age
(a suspended pod) finishes the one Skaha call it woke up in before it stops. A session that leaves Skaha's listing between polls is
looked up by ID; one Skaha has no record of is retried after two minutes,
since nothing says whether it finished: set `done_marker` when a unit must
not run twice.

### `canfar lab run -n N`: replicas

A command run many times as Ray tasks on your cluster, like
`canfar create batch --replicas N` (the same flags and environment, so the
same script runs either way), with a ledger that resumes.

```bash
canfar lab run -n 1000 python fit.py
canfar lab run -n 500 --maxfail 0.1 --cpus 2 --memory 8 ./reduce.sh --deep
canfar lab jobs                    # your runs (the latest first), then other jobs
canfar lab jobs logs               # the first failed replica of the latest run
```

`canfar lab run -n N COMMAND...` runs COMMAND N times and follows it to the
end. Each replica gets `CANFAR_REPLICA_INDEX` (0..N-1), `CANFAR_REPLICA_COUNT`
and the older 1-based `REPLICA_ID`/`REPLICA_COUNT`, and runs in your current
folder. Options: `--maxfail F` (0-1: stop once that share failed), `--cpus`,
`--memory` (8 or 8GiB) and `--gpus` (per replica), `--timeout S` (per
replica), `--env K=V`, `--retries N` (reruns of a non-zero exit; default 0, as
a batch), `--name`, `--manifest FILE` (a manifest's units instead),
`--ledger DIR`, `--max-in-flight N`, `--retry-failed`, `--no-logs`,
`--detach`, `--local` (a local Ray here), `--address`, `--poll S`,
`--dry-run`. Ctrl-C stops following, not the run.

### `canfar lab jobs`

Your runs and the cluster's Ray jobs. A name with a replica run folder is a
replica run; any other name is a Ray job.

| Command | What it does |
|---------|----------------|
| `jobs` (or `jobs list`) | Your replica runs, one line each, then the cluster's other jobs |
| `jobs status [NAME]` | A replica run: counts, whether it is going, failed replicas with their last error (`--json`, `--watch`, `--ledger DIR`). A job: its status |
| `jobs logs [NAME] [--replica N]` | One replica's output (the last 1 MB; default: the first failed), or a job's log |
| `jobs wait NAME` | Wait until it ends |
| `jobs stop NAME` | Stop it; a replica run's unfinished replicas go back to waiting, and the same `run` again resumes |
| `jobs submit --cmd '...'` | Start a command as one Ray job without waiting |

The MCP server (`canfar-lab mcp serve`) has a tool for each Ray-job verb
(`job_cancel` for `stop`) and for `cluster start/status/pools/stop`, with the
same options.

A run's name is the script's name and a hash of the command, the replica
count and the folder, so the same command resumes its run and another
command gets its own. From a folder outside `/arc` (your `/scratch`
checkout), the folder is copied to the workers (up to 200 MB, without
`.git`, `.pixi`, `.venv`): write results to `/arc`.

`--manifest FILE` takes the `fanout` manifest, with `cmd` required and an
optional `ray:` block (`image`, `shape` and `max_active` are for `fanout`).
Its units run in your current folder, as with `-n`, and `--cpus`, `--memory`,
`--env`, `--retries`, `--maxfail` and `--name` override the manifest:

```yaml
name: seeing
cmd: python
args: /arc/projects/cfht/measure.py {unit}    # split like a shell (quotes work; `$` is fine)
retries: 1
done_marker: /arc/projects/cfht/out/{unit}.json
units: {count: 100000, format: "t{:06d}"}       # or a list, or units_file: ids.txt
ray:
  num_cpus: 1            # per unit
  memory_gb: 2           # per unit, reserved in Ray
  max_in_flight: 1000    # tasks submitted at once; the rest wait in the driver
  lost_retries: 3        # reruns after a lost worker, apart from `retries`
  max_fail: 0.1          # as --maxfail
  resources: {pool_cpu_io: 1}
  timeout_s: 600
```

The driver (`python -m canfar_workload.replicas_ray`) runs on the cluster's
head with no CPU reserved; the client stages the run as
`<ledger>/spec.json` with a stdlib-only copy of the driver and ledger code,
so the head and workers need no particular canfar-lab version. Each unit is
one Ray task (`max_retries=0`) that runs the command: a non-zero exit is a
failed attempt (up to `retries`); a task lost with its worker (node died,
worker crashed, out of memory) runs again from `lost_retries`; a unit whose
`done_marker` exists is skipped, and a command that exits 0 without writing
it has failed. One driver per ledger: a second `run -n` is refused while
the first is alive.

Ledger (`~/.canfar/lab/runs/<name>/` unless `--ledger`; put it on `/arc`):
`events-<writer>.jsonl` (one line per unit transition, appended),
`snapshot.json` (folded states and the offset it covers, rewritten every
30 s), `metrics.jsonl` (in flight and done, every 5 s), `driver.json`
(heartbeat), `logs/<unit>.log`, `CANCEL`. 100k units: about 14 MB of events, 0.3 s to read.

From Python, any function over any unit ids, with the same ledger:

```python
from canfar_workload.replicas_ray import ray_map, results


def measure(unit: str) -> dict:
    ...
    return {"fwhm": 0.71}  # small JSON results are kept in the ledger


ray_map(
    measure,
    [f"ccd{i:02d}" for i in range(36)],
    ledger="/arc/projects/me/runs/seeing",
    num_cpus=1,
    retries=1,
)
results("/arc/projects/me/runs/seeing")  # {unit: result}
```

Plain Ray with a bounded window, for comparison:

```python
import ray


@ray.remote(num_cpus=1)
def measure(unit: str) -> dict: ...


pending, out = [], []
for unit in units:
    if len(pending) >= 1000:  # bounded: at most 1000 tasks submitted
        done, pending = ray.wait(pending, num_returns=1)
        out += ray.get(done)
    pending.append(measure.remote(unit))
out += ray.get(pending)
```

### `canfar lab save [NAME]`

Snapshot this session to `/arc`: code and branches (with uncommitted and
unpushed work), environment lockfiles, agent chats and open Studio tabs. Same
snapshots as the Settings page. See USAGE.md → Pick up where you left off.

```bash
canfar lab save
canfar lab save before-refactor
canfar lab save --to /arc/projects/team/snapshots
canfar lab save --no-chats --code refs       # branches + unpushed work, no copy
canfar lab save --list [--json] [--from DIR]
canfar lab save mylab --env-only [--full]    # old: lockfiles of this project only
```

### `canfar lab resume [NAME]`

Resume a snapshot (default: the newest) into your code folder (or `--to`).
Projects that exist are kept unless `--yes` (the current copy is moved aside).
`--install` rebuilds pixi / uv environments (only `pixi install` or `uv sync`,
chosen from the restored project's own files, never a command read from the
snapshot); otherwise the command is printed.
An environment-only save is restored the old way.

```bash
canfar lab resume
canfar lab resume --list
canfar lab resume before-refactor --install
canfar lab resume --from /arc/projects/team/snapshots
canfar lab resume mylab --from /arc/projects/team/env-saves   # an --env-only save
```

### `canfar lab status`

Session CPU, memory, home disk, the team project you are in, and your
CANFAR sessions.

Default view hides groups, other team projects, and disk quotas you are
not using. Home folder sizes stay. `--all` shows everything. `--json` is
always complete.

Home quota uses Ceph directory xattrs (`ceph.quota.max_bytes` + `ceph.dir.rbytes`) when present. `df` on `/arc/home` is the shared filesystem, not the user quota, so it is not used for the home percentage. Home breakdown never recursively walks `~/.cache` (that hangs on Ceph); it uses `rbytes` or a timed `du`.

Remote probes (GMS, VOSpace, `getfacl`, `canfar`) have short timeouts so a stalled CADC call cannot freeze the command. Default `status` skips GMS/vault/listing every `/arc/projects` dir.

```bash
canfar lab status
canfar lab status --all
canfar lab status --json
canfar lab status -v          # probe timings on stderr
```

**`--json` keys:** `quotas`, `home`, `processes`, `canfar_auth`, `canfar_sessions`, `arc_project`, `arc_projects`, `gms_groups`, `vault`.

Each quota row includes `source` (`ceph-xattr`, `statvfs`, or `vospace`).

Each **`arc_projects[]`** entry includes `access` (`rw`/`ro`), `acl_groups` (from `getfacl`), `gms_member`, optional nested **`vault`** (VOSpace quota/groups), and `quota` (POSIX `df` on `/arc/projects/<name>`).

**`gms_groups`:** `{groups, source}` from `cadc-groups list` when cert/netrc is available, else `null`.

**`vault`:** `{service, source, auth, nodes[]}` from the vos API (`vault:/<name>`). Vault quotas may also appear in `quotas` as `"<name> (vault)"`.

Requires optional tools on PATH: `getfacl`, `cadc-groups` (CADC venv), `vos` — all ship in AstroAI session images.

### `canfar lab clean`

Delete whatever is in ``~/.cache`` on home (and a few known extra cache
dirs). That directory is listed at run time, so new tools are included
without a code change. Scratch-backed ``XDG_CACHE_HOME`` is left alone.

`--yes` deletes those caches only. They come back the next time you install a
package. Saved environments and lab preferences need `--saves` / `--config`,
or a yes at the prompt. Agent logins are `canfar lab agent wipe`.

```bash
canfar lab clean
canfar lab clean --yes
canfar lab clean --yes --saves
canfar lab clean --dry-run
```

### `canfar lab open [TAB|FILE] [FILE]`

Inside a Studio session, print the URL of a tab (`chat`, `terminal`,
`jupyter`, `marimo`, `vscode`, `settings`) or of a file opened in JupyterLab
or marimo. The host comes from the Skaha session; `CANFAR_LAB_SESSION_BASE_URL`
overrides it.

```bash
canfar lab open                                  # Chat
canfar lab open jupyter notebooks/analysis.ipynb
canfar lab open analysis.ipynb                   # .ipynb opens in JupyterLab, other files in VS Code
canfar lab open settings
```

On a laptop only Chat exists (served by `canfar lab studio`).

### `canfar lab model status|use|ensure|stage`

An opt-in free local model for Chat (Gemma 4 E2B on the session CPU; needs
6 GB of RAM and 2 cores; weights on `$SCRATCH`, never `$HOME`). Details:
[studio.md](studio.md) → A free local model.

```bash
canfar lab model status
canfar lab model use local        # copy/download the weights, start llama-server, make it Chat's default
canfar lab model use provider     # stop it and restore the previous default
canfar lab model ensure           # session start: bring it back if chosen (Chat keeps its default if it cannot)
canfar lab model stage --to /arc/projects/<project>/models/gemma-4-e2b   # operators; then set CANFAR_LAB_MODEL_DIR
```

### `canfar lab studio`

CANFAR Studio: Chat (dsh) in the browser. On a laptop it adds the CANFAR bar to
sync code with a session. Boots its own dsh profile (`astroai`), not the shipped `web` profile, so the
deployment adds the Agent Teams layers, routes session state off a
quota-constrained `/arc` home, registers the managed preset root and mounts the
`canfar lab mcp serve` server. Full guide: [studio.md](studio.md).

| Flag | What it does |
|------|----------------|
| `REPO` | Workspace directory (default: cwd) |
| `--port N` | Web port (default 3080) |
| `--profile laptop\|canfar` | Resource profile (default: auto-detect from Skaha env) |
| `--prepare` | Provision everything and exit |
| `--doctor` | Pre-flight dsh, profile, composition, skills, providers, MCP; exit non-zero on a blocking problem |
| `--no-team` | Skip the experimental Agent Teams layers |
| `--no-install` | Never fetch bundles (offline / image-baked setups) |
| `--mcp-bin PATH` | Pin the `canfar-lab` binary the Studio MCP row runs (remembered in `~/.canfar/lab/.env`) |
| `--skills` | Print skills.sh / agentskills onboarding |
| `--force` | Overwrite managed scaffolding |
| `--dsh-version SPEC` | `newest` (default) `\|next\|latest\|alpha\|<exact>` — resolved/reported; install with `--install-dsh` |
| `--install-dsh` | npm-install the resolved dsh when missing/older |

```bash
canfar lab studio                          # laptop, cwd
canfar lab studio ~/src/astroai/torchsky   # explicit workspace
canfar lab studio --prepare                # provision only
canfar lab --json studio --doctor          # machine-readable pre-flight
canfar lab studio --prepare --profile canfar
canfar lab studio --dsh-version newest --install-dsh
canfar lab studio status                   # which tabs are up (--json: services by tab id)
```

`studio status` lists the tabs from the image's `/opt/astroai/studio/tabs.json`
(override with `ASTROAI_STUDIO_TABS`), honouring each tab's `port_env`; without
that file it uses the same six defaults (Chat 3080, Terminal 4793, JupyterLab
8888, marimo 2718, VS Code 8080, Settings 4792, ids `agent`…`lab`).

Studio's `--profile` selects *resources* (`laptop` / `canfar`) and is never
passed to dsh; the harness profile is always `astroai`. See
[docs/studio.md](studio.md) for the storage split, the teams, the provider
seeding, and the CANFAR proxy.

### `canfar lab desk` (old name)

Use `canfar lab studio`: on a laptop it serves the same sync bar. `desk` is a
hidden alias for `canfar lab studio --profile laptop --install-dsh`: `--port`
(default `desk_port` = 5080), `--dsh-version` (default `dsh_version`),
`--no-install-dsh`, `--no-open` and `--doctor` map onto `studio`; `--dsh-port`
is ignored (dsh runs on the next free port above `--port`).
Design and protocol: [desk-sync.md](desk-sync.md).

The dock's Sync to CANFAR button publishes (commit + push, secret-scan gated) and
drops a request in the shared mailbox; the session watcher answers with
bootstrap + fast-forward. The mailbox is only a doorbell — GitHub is the sync
protocol; when it is laptop-local the desk says so and the session can still
pull manually.

### `canfar lab web`

The ⚙ Settings tab of the `astroai/studio` image. **AI Agents** has one card
per coding agent (Claude Code, Codex, Antigravity, Grok Build (Cursor),
OpenCode, Pi, Oh My Pi, GitHub Copilot): Install, then either paste the
agent's API key on its card or sign in with the command it shows. A key is
checked with its provider before it is saved (one cheap authenticated
request); when the provider rejects it, the provider's own message is shown
and nothing is saved. Saving a key also sets up each installed agent to use it
without a login step (Claude's key approval, Codex's API-key login,
Antigravity's Gemini provider, a model for OpenCode when OpenRouter is the only
key), and open Terminal tabs pick it up at their next prompt. In a session,
Codex also gets no update prompt, no background app-server daemon (it
downloads ~450 MB and often missed the first start) and the `$SCRATCH` caches
for its MCP servers; a value the user set in `~/.codex/config.toml` is kept.
Installing an agent first removes old copies of it from `$HOME`. OpenCode is
OpenCode 2 (`opencode.ai/v2/install`): it reads the 1.x config file, keeps its
logins in `$XDG_DATA_HOME/opencode/opencode.db` (the card reads that to show
"signed in") and no longer runs language servers. The Lab writes its MCP
servers under `mcp.servers` with `protocol: legacy` for local servers (OpenCode
2's protocol probe drops a slow-starting server) and a 120 s
`mcp.timeout.startup` (servers are fetched into an empty cache each session). **Options** on a card has
Update, CANFAR setup and Remove; **All API keys** lists every key with its last
check (presence only, never the value). **Code** has
where code lives, save/restore of the code folder and the Chat history
to `/arc`, privacy of agent logins and the cache location; **Cluster** the Ray
cluster: start/stop, recent jobs, and each pool's worker image (Ray worker,
improc, specproc or a custom reference), saved with the pools in
`cluster.json` so Start reuses it, with the reason when a pool stopped
launching because its image cannot run Ray. The header shows what the session wrote to `$SCRATCH`; on CANFAR the
free space there is shown only when `CANFAR_LAB_SCRATCH_LIMIT` gives the
session's ephemeral-storage limit (statvfs reports the node's shared disk).
The page opens on a short checklist that tells a new user what to install and a
returning user what to bring back. Loopback only; every request needs the
per-process bearer token (`$CANFAR_LAB_WEB_TOKEN`, or generated and written
to `--token-file`). The image proxy sends it for you.

| Flag | What it does |
|------|----------------|
| `--port N` | Loopback port (default: 4792) |
| `--host ADDR` | `127.0.0.1` or `::1` |
| `--token-file PATH` | Where to write the token, mode 0600 (default: session runtime dir) |
| `--restore` | At start, reinstall the agents used in earlier sessions and make agent config paths owner-only |
| `--restore-code` | Allow restoring the latest snapshot at start into an empty scratch code folder (the user's "restore at start" setting decides) |

```bash
canfar lab web --restore --restore-code    # what the Studio image runs
```

While it runs, a code folder on `$SCRATCH` is snapshotted to `/arc`
automatically (default every 30 min when something changed, keep the last 5
automatic ones; manual snapshots are never pruned), and once more on SIGTERM
within `CANFAR_LAB_EXIT_SAVE_SEC` (default 25 s). Snapshots go to
`~/.canfar/lab/snapshots` unless `CANFAR_LAB_SNAPSHOTS_DIR`, the Settings
snapshot folder or `snapshots_dir` in `config.yaml` says otherwise
(see [config.md](config.md)). They
exclude `.pixi`, `.venv` and tool caches (rebuilt from lockfiles). On a
laptop, open the `?token=` URL printed at start once; it sets a cookie.

The image sets `CANFAR_LAB_RESTART_FILE` (Settings writes it to restart the
tools in a new code/cache folder) and `CANFAR_LAB_LIVE_CODE_FILE` (the folder
the running tools use).

### `canfar lab config workspace show|path|set`

Where code lives, kept across sessions in `~/.canfar/lab/workspace.json`
(0600). Same settings as the Settings tab.

| Mode | Folder | Notes |
|------|--------|-------|
| `scratch` (default) | `$SCRATCH/src` | Fast; wiped at session end; automatic snapshots to `/arc` |
| `home` | `~/src` | Kept on `/arc`; slower; counts against the home quota |
| `custom PATH` | any absolute writable folder | e.g. `/arc/projects/<group>/<you>`; not `$HOME` itself, not a hidden folder in `$HOME`, not system dirs |

```bash
canfar lab config workspace show            # code folder, automatic saves, cache folder
canfar lab config workspace path --ensure   # print (and create) the code folder: the session's $SRCDIR
canfar lab config workspace set home
canfar lab config workspace set custom /arc/projects/mygroup/me
```

`$SRCDIR` set explicitly still wins; otherwise the saved folder is used by
`canfar lab env export`, `clone`, `init` and the image's tools. Caches and
agent working data stay on `$SCRATCH` unless a cache folder is chosen in
Settings (never `/arc/home`).

### `canfar lab sync`

Fetch/refresh the workspace catalog (default command), plus the Desk exchange
transactions:

```bash
canfar lab sync                                    # fetch all repos (ff-only)
canfar lab sync exchange --to canfar               # desk: publish + queue session request
canfar lab sync exchange --to desktop --dry-run    # plan only, nothing pushed
canfar lab sync watch --desk --once                # desk: absorb session events
canfar lab sync watch --session --interval 30      # session: poll requests (no inotify on /arc)
```

`exchange` flags: `--to canfar|desktop`, `--root`, `--repos`, `--repos-file`,
`--mailbox`, `--publish-mode commit|report`, `--message`,
`--bootstrap/--no-bootstrap`. `watch` flags: `--session`/`--desk`, `--root`,
`--mailbox`, `--repos-file`, `--interval`, `--once`. The protocol is documented
in [desk-sync.md](desk-sync.md) §6.

### `canfar lab help`

Print `--help` for the app and every visible subcommand, in registration
order. Old names and plumbing (`desk`, `panel`, `workspace`, `web`, `env`,
`kernel`) are left out; `help -c <name>` still shows them.

```bash
canfar lab help                     # full dump (pages via less on a terminal)
canfar lab help -c agent            # one command only
canfar lab help --command "agent list"
canfar lab help --json              # command inventory (machine-readable)
canfar lab help -c status --json    # structured help for one command
```

Shell completion offers registered command paths for `-c` (bash/zsh/fish via
`canfar-lab --install-completion <shell>`). With `--json`, `help` prints a
command inventory (path, help, options, subcommands) or structured help for a
single `-c` path.

## Nested commands

### `canfar lab env export`

Session shell infrastructure (applied automatically by `profile.sh` at login).
Fast on purpose: path/cache exports only, plus a Ray Jobs address from env or
a persisted ``connect-url`` — never a live ``canfar ps`` (that blocked every
interactive shell for ~10–15s). Live discovery stays on ``canfar lab run`` /
``cluster`` / jobs.

```bash
eval "$(canfar lab env export)"
canfar lab env export --json        # resolved env as a JSON object
canfar lab --json env export        # same, via the global flag
```

With `--json`, prints the resolved session environment as a JSON object — the
same keys and values as the shell export, without `export KEY=...` syntax (useful
for `jq`, scripts, and tooling). `--no-ensure` skips creating cache/runtime
directories (profile uses this; ``common-init`` still ensures once).

Image builds copy the packaged `profile.sh` / `hooks.sh` at build time —
`canfar-lab` itself stays an in-session tool.

### `canfar lab config show|path`

Optional preferences file.

```bash
canfar lab config show
canfar lab config path
```

### `canfar lab kernel ensure|register|list|unregister`

Jupyter kernels for notebook sessions.

```bash
canfar lab kernel ensure              # scratch-safe default (no pixi project)
canfar lab kernel register [PATH]     # project .pixi/.venv as kernel
canfar lab kernel list
canfar lab kernel unregister NAME
```

### `canfar lab agent list|install|remove|wipe|setup|config|update|verify|plugins`

AI agent MCP, rules, CLI installation, and plugins (skills via ``npx skills``).

**`agent list` is the single installable set.** Every agent is one YAML file
under `data/agent/agents/<id>.yaml` (`id`, `name`, `homepage`, `binary`,
`install`, optional `config`, `verify`). `list` / `install` / `remove` /
`verify` all read that set. CLIs land on `$SCRATCH/.local/bin`
(`CANFAR_LAB_BIN_DIR`); configs stay on `$HOME` (/arc/home). Skills via
``npx skills`` (not AstroAI). Some ids still install via battle-tested
`install.TOOLS` branches (same id appears in the list). CLI utilities such as
`ast-grep` are installed via plugins (`ast-grep-cli`), not listed as agents.
`hyperfine` is image-baked and is not reinstalled.

| Command | What it does |
|---------|----------------|
| `agent list` | Installable agents: installed / logged in / where (scratch, home, image) / version. `--description` for summaries; `--ui` for container endpoints |
| `agent install NAME [NAME…]` | Download CLI binary(ies). CANFAR default is `$SCRATCH/.local/bin`; `--root home` uses `$HOME` |
| `agent remove NAME` | Uninstall managed CLI (`--purge` for config dirs; `--clean-home` for leftover `/arc` home CLIs) |
| `agent wipe` | Factory reset: remove every agent settings file, binary, and state; confirmation or `--yes` |
| `agent setup [NAME…]` | First-run scaffold for an agent id or setup name; `--all` / `--project` |
| `agent config ID` | Show/edit an agent's `$HOME` settings file (`--key`, `key=value`, `--unset`) |
| `agent keys list` | Supported API keys, where each is set, which agents read it |
| `agent keys set NAME` | Save a key (value from stdin or a hidden prompt). The provider is asked first and a rejected key is not saved; `--no-check` skips that (offline). `CANFAR_LAB_KEY_CHECK=0` turns checks off everywhere |
| `agent keys unset NAME` | Remove a key from the shared dotenv and dsh credentials |
| `agent update [ID]` | Refresh agent configs; with ID refreshes one agent |
| `agent verify` | Health check + drift report (legacy `.astroai-managed` skills, stale plugins, dead MCP paths); `--fix` repairs configs **and** reconciles legacy skills/plugins/paths; `--fix ID` for one agent; `--clean` stale state |
| `agent plugins …` | list / install / update / remove MCP, rules, and tools. `plugins list` is Kind / On / Def / Agents; `--description` for summaries |

```bash
canfar lab agent list                 # registered agents
canfar lab agent list --description
canfar lab agent list --ui            # container endpoints
canfar lab --json agent list          # --json is a global flag: BEFORE the subcommand
canfar lab agent setup
npx skills add astroai/canfar-skills   # CANFAR platform skills
canfar lab agent setup hermes         # per-agent scaffold
canfar lab agent setup --all
canfar lab agent setup --project ./repo   # per-repo AGENTS.md + .cursor
canfar lab agent install kilo
canfar lab agent install agy omp pi
canfar lab agent plugins install ray-manager-mcp skore-cli
canfar lab agent remove kilo          # uninstall (--purge removes ~/.<agent> home dirs)
canfar lab agent wipe --dry-run
canfar lab agent wipe --yes
canfar lab agent plugins list
canfar lab agent plugins list --description
canfar lab agent plugins list --kind mcp
canfar lab agent plugins install ray-manager-mcp
canfar lab agent plugins install ray-manager-mcp --agent hermes
canfar lab agent plugins remove ray-manager-mcp
canfar lab agent verify
canfar lab agent verify --fix         # auto-repair, then re-check
canfar lab agent verify --fix hermes  # regenerate/sanitize ONE agent's settings
canfar lab agent verify --fix --all
canfar lab agent verify --clean
canfar lab agent config hermes
canfar lab agent config hermes --key model
canfar lab agent config hermes model=nousresearch/hermes-3-llama-3.1-405b
canfar lab agent config openclaw --unset model
canfar lab agent update               # full refresh after image upgrades
canfar lab agent update hermes
canfar lab agent update openclaw --reinstall
```

**Agent plugins** (`data/agent/plugins/*.yaml`) configure MCP servers, CLI
tools, and Cursor rules across *all* installed agents. Skills (SKILL.md)
install via **`npx skills`** / skills.sh — AstroAI does not manage them.
Each plugin declares a support matrix (`agents:`), a `kind` (`mcp` / `tool` /
`rule`), and how it is applied. MCP plugins use `agents: [mcp-hosts]`.
`plugins install <id>` applies to every *installed* agent in the matrix by
default; `--agent` scopes it. For `kind: mcp` that merge is an `mcpServers`
entry with **dynamic URLs only** (e.g. `$CANFAR_RAY_JOBS_ADDRESS`).

**`ray-manager-mcp`** configures `canfar lab mcp serve` (cluster plus
jobs) with `$CANFAR_RAY_JOBS_ADDRESS` resolved at runtime.

## Not this CLI

Session create/delete and archive I/O belong to **`canfar`**. Notebook
starters ship in the image at `/opt/astroai/notebooks/`.

## Environment variables

`canfar lab` speaks the same storage vocabulary as typical HPC/Slurm clusters:
`SRCDIR`, `SCRATCH`, and `PROJECT` are the session path names. `WORK` is the
same path as `SRCDIR` (kept as a synonym). Session paths are applied in login
shells via `canfar lab env export` (bundled in `/etc/astroai-lab/profile.sh` on
CANFAR images). Skaha sessions provide `TMP_SRC_DIR`/`TMP_SCRATCH_DIR`, which
the profile maps onto `SRCDIR`/`SCRATCH`. `PROJECT` is detected from the
current dir under `/arc/projects` or set explicitly.

### Session paths

| Variable | Purpose |
|----------|---------|
| `SRCDIR` | Source directory for `clone` / `init` / `resume`. Default on CANFAR: `$SCRATCH/src` (survives container OOM; still dies with the session). Set to `/srcdir`, `~/src`, `/arc/projects/<group>`, … |
| `WORK` | Alias of `SRCDIR` (same value) |
| `SCRATCH` | Session scratch; data, caches, runtime installs (Skaha: `/scratch`) |
| `PROJECT` | Team project dir (e.g. `/arc/projects/<group>`); used for team tools |

### Path overrides

| Variable | Purpose |
|----------|---------|
| `SRCDIR` / `WORK` / `SCRATCH` / `PROJECT` | Set explicitly to override detected session paths. `SRCDIR` wins over `WORK` |
| `CANFAR_LAB_WORK_DIR` / `CANFAR_LAB_SCRATCH_DIR` | Explicit source and scratch dirs; they win over everything else. `config.yaml` `scratch_dir` beats plain `SCRATCH`, but `SRCDIR` / `WORK` beat a YAML `work_dir` (see [config.md](config.md)) |
| `CANFAR_LAB_WORK_ON_SCRATCH` | Set `0` to keep `SRCDIR` on the container overlay (`/srcdir`) instead of `$SCRATCH/src` |
| `CANFAR_LAB_SAVE_DIR` | Env saves dir (default: `~/.canfar/lab/saves`) |
| `CANFAR_LAB_BIN_DIR` | User CLI install dir (default: `$SCRATCH/.local/bin`) |
| `CANFAR_LAB_RUNTIME_ROOT` | Runtime uv/pixi/mamba roots (default: scratch `.runtime-$USER`) |
| `CANFAR_LAB_NPM_PREFIX` | npm global prefix (default: parent of `CANFAR_LAB_BIN_DIR`) |
| `NPM_CONFIG_PREFIX` | Fallback npm prefix when `CANFAR_LAB_NPM_PREFIX` is unset |
| `CANFAR_LAB_CONFIG_DIR` | Workbench config dir (default: `~/.canfar/lab`; earlier releases used `~/.astroai/lab`, moved here on first run and left as a symlink, with `~/.astroai/ray` -> `~/.canfar/lab/ray`) |
| `CANFAR_LAB_PYTHONPATH` | Extra `PYTHONPATH` entries (colon-separated) |
| `CANFAR_LAB_SCRATCH_LIMIT` | This session's scratch limit (`200Gi`, `200G` or bytes). On CANFAR `/scratch` is an `emptyDir` on the node's disk, so `df` shows the node's free space; without this, Settings shows only what the session used |
| `CANFAR_LAB_SNAPSHOTS_DIR` | Where session snapshots live, for `save`, `resume`, automatic saves and Settings (default: `~/.canfar/lab/snapshots`; beats the Settings folder and `config.yaml` `snapshots_dir`). `CANFAR_LAB_SNAPSHOT_DIR` is the older name and still works |
| `CANFAR_LAB_SESSION_BASE_URL` | Base URL `open` builds tab links on (default: from the Skaha session) |
| `PYTHONPATH` | Existing entries are preserved and merged into the export |

### XDG, cache, and runtime dirs

Defaults below apply when scratch is mounted (the CANFAR session case). Without
scratch, caches go under `$WORK/.cache-$USER`, never `$HOME`. If `$WORK` itself
is on home, they go to `/tmp/.cache-$USER`.

| Variable | Purpose |
|----------|---------|
| `XDG_CONFIG_HOME` | XDG config base (default: `~/.config`) |
| `XDG_DATA_HOME` | XDG data base (default: `~/.local/share`) |
| `XDG_CACHE_HOME` | XDG cache base (default: scratch cache root) |
| `UV_CACHE_DIR` | `uv` cache (default: scratch `uv/`) |
| `PIP_CACHE_DIR` | `pip` cache (default: scratch `pip/`) |
| `PIXI_CACHE_DIR` | `pixi` cache (default: scratch `pixi/`) |
| `RATTLER_CACHE_DIR` | rattler/pixi package cache (default: scratch `rattler/`) |
| `NPM_CONFIG_CACHE` | npm cache (default: scratch `npm/`) |
| `HF_HOME` | Hugging Face cache (default: scratch `huggingface/`) |
| `TORCH_HOME` | PyTorch cache (default: scratch `torch/`) |
| `TMPDIR` | Temp dir (default: scratch `.tmp-$USER`) |
| `UV_LINK_MODE` | `uv` link mode (default: `copy`) |

### Runtime roots and conda cache (uv/pixi/mamba)

These are redirected to `CANFAR_LAB_RUNTIME_ROOT` (default: scratch
`.runtime-$USER`) at session time, even though the image sets system-prefix
build-time defaults.

| Variable | Purpose |
|----------|---------|
| `PIXI_HOME` | pixi home (default: runtime `pixi/`) |
| `MAMBA_ROOT_PREFIX` | micromamba root (default: runtime `micromamba/`) |
| `UV_PYTHON_INSTALL_DIR` | uv-managed Pythons (default: runtime `uv/python/`) |
| `UV_TOOL_DIR` | uv tool installs (default: runtime `uv/tools/`) |
| `MAMBA_PKGS_DIRS` / `CONDA_PKGS_DIRS` | conda package cache (default: scratch `conda/pkgs/`) |

### Preferences (also settable in `config.yaml`)

| Variable | Purpose |
|----------|---------|
| `CANFAR_LAB_DEFAULT_PM` | Default package manager: `pixi` or `uv` (default: `pixi`) |
| `CANFAR_LAB_CLONE_FROM_ENV` | Default env preset for `canfar lab clone` |

### AI agent management

| Variable | Purpose |
|----------|---------|
| `CANFAR_LAB_AGENT_BUNDLE` | Override the agent bundle root |
| `CANFAR_LAB_AGENT_GIT_TIMEOUT` | Git-op timeout, seconds (default: `120`) |
| `CANFAR_LAB_AGENT_INSTALL_TIMEOUT` | CLI-install timeout, seconds (default: `1500`; self-bootstrapping installers like hermes need more than 300) |
| `CANFAR_LAB_AGENT_LOCK_TIMEOUT` | Setup-lock timeout, seconds (default: `30`) |
| `CANFAR_LAB_SNAPSHOT_TIMEOUT` | Limit for one tar/zstd step of `save`/`resume`, seconds (default: `3600`) |
| `CANFAR_LAB_RESUME_INSTALL_TIMEOUT` | Limit for `resume --install` per environment, seconds (default: `1800`) |
| `CANFAR_LAB_LOCK_TIMEOUT` / `CANFAR_LAB_LOCK_STALE_AGE` | Wait for a state lock / age after which an abandoned lock is broken, seconds (defaults: `30` / `600`) |

Numeric values that are empty or not integers fall back to the default.
| `ASTROAI_SESSION_KIND` | Session kind label for `agent list --ui` (default: `unknown`) |
| `ASTROAI_AGENT_WIZARD_PORT` | Agent wizard port (default: `4792`) |
| `ASTROAI_OPENWORKER_PORT` | OpenWorker port (default: `5000`) |

### Shell integration

| Variable | Purpose |
|----------|---------|
| `CANFAR_LAB_SHELL_DIR` | Dir holding `profile.sh`/`hooks.sh` (default: `/etc/astroai-lab`) |
| `CANFAR_LAB_PROFILE_LOADED` | Set by `profile.sh` to avoid double-sourcing |
| `JUPYTER_CONFIG_DIR` | Jupyter config dir (default: `~/.jupyter`) |
| `USER` / `HOSTNAME` | Identity labels used by `status` and `agent list --ui` |

`canfar lab env export` also **emits** derived values for downstream tools,
including `CANFAR_LAB_TEAM_BIN` (when a team project is present),
`CANFAR_LAB_PATH_PREFIX` (consumed by the image's `/etc/profile.d/astroai.sh`),
`UV_PYTHON_BIN_DIR`, `UV_TOOL_BIN_DIR` (both pointing at `CANFAR_LAB_BIN_DIR`),
`PYTHONUSERBASE`, `TRANSFORMERS_CACHE`, `HF_DATASETS_CACHE`, and
`MPLCONFIGDIR`.

See [config.md](config.md) for optional YAML preferences.

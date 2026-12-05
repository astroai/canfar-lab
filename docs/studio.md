# CANFAR Studio

A browser coding and analysis portal built on the upstream
[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (`dsh`).
One command on a laptop, the contributed `astroai/studio` session image on
CANFAR, the same composition either way.

```bash
canfar lab studio                    # cwd, laptop profile
canfar lab studio ~/src/astroai/torchsky --port 3080
canfar lab studio --prepare          # provision everything, launch nothing
canfar lab studio --doctor           # pre-flight every dependency, exit
canfar lab studio --skills           # skills.sh / agentskills onboarding
```

The CANFAR image and its Skaha proxy are documented in
[canfar-containers docs/STUDIO.md](https://github.com/astroai/canfar-containers/blob/main/docs/STUDIO.md)
(`images.canfar.net/astroai/studio`).

## What Studio adds over plain `dsh web`

Studio boots **its own dsh profile**, `astroai` (not the shipped `web`), so the
composition is ours to define:

| Layer | What it brings |
|---|---|
| `dsh-base` + `dsh-web-app` | the shipped browser composition: chat, sessions, models, approvals, sandbox, KaTeX markdown |
| `dsh-experimental-agent-team-profile` | Agent Teams: roster, mailbox, task board, and the browser UI (folded into this bundle in dsh 0.2; the old web-profile package stopped at 0.1.6) |
| the profile's own `cordis.patch.yml` | AstroAI storage routing, the preset registry default, the bash timeout, the `canfar lab mcp serve` row |

Everything else comes from upstream and is deliberately not re-implemented:

- **Markdown and LaTeX** — the web client renders GFM plus TeX math with KaTeX,
  including `\( \)` and `\[ \]` delimiters, and parses streaming text as plain
  GFM so incomplete TeX never flashes a KaTeX error.
- **Models and providers** — **Settings → Models** adds a built-in or custom
  provider, discovers its models, and stores the key in
  `$DSH_HOME/.credentials.yaml`. From dsh 0.1.7 the other knobs live in the
  active profile patch (`cordis.patch.yml`); a leftover `settings.yaml` is
  imported once and renamed. Changes apply on the next request, no restart.
- **Workflows** — dsh already ships the Workflow capability (a model-written
  orchestration script that starts subagents) and a Chat node that renders the
  run. Studio enables nothing extra for it.

## Where things live

`canfar lab studio --prepare` writes, idempotently:

```
$DSH_HOME/profiles/astroai/package.json        # manifest: dsh.profile.bundles IS the layer order
$DSH_HOME/profiles/astroai/cordis.patch.yml    # the Studio layer (generated)
$DSH_HOME/profiles/astroai/pnpm-workspace.yaml # nodeLinker: hoisted
$DSH_HOME/cordis.patch.yml                     # machine layer: bash-sandbox timeoutMs
~/.canfar/lab/studio/studio-profile.yaml      # the resolved resource profile
~/.canfar/lab/review-bench/                   # managed presets, skills, bin
```

`$DSH_HOME` is `~/.dsh` unless the environment overrides it. All of the above
is **durable configuration** and stays on `$HOME`.

### State, and the CANFAR storage split

Session logs, the full-text index and spill files are append-heavy and
unbounded, so they do not live in the harness home:

| Profile | State root | Lifetime |
|---|---|---|
| `laptop` | `~/.dsh/state` | durable |
| `canfar` | `/scratch/<user>/.studio-<user>` | dies with the session |

That is the same policy `core/home_layout.py` already applies to the Claude Code
runtime directories: config on `$HOME`, runtime on scratch. Without a writable
`/scratch`, Studio falls back to `TMPDIR` and says so — it never fills a
quota-constrained `/arc` home by accident.

On CANFAR, `/scratch` is per-session and invisible to other pods. Anything that
must outlive the session belongs under `/arc`:

```
/arc/home/<you>            # persistent, quota-constrained: config only
/arc/projects/<group>      # persistent, shared: results worth keeping
/scratch/...               # this session only: state, caches, working data
```

Settings snapshots carry the Chat history (`sessions/`, `sessions.sqlite*`,
`spill/` of this state root) to `/arc` and back; see USAGE.md → Pick up where
you left off. They find the state root by reading
`session-persistence-jsonl.root` from the profile layer, so they follow what dsh
was told. The image's `$ASTROAI_STUDIO_STATE` (`$SCRATCH/.dsh-$USER`) is a
different directory: the image's own runtime (pnpm store, logs, tokens, tool
markers). It holds no chats and is not saved.

### Session resume and tabs (contract for the Studio proxy)

`canfar lab web` (the ⚙ Settings server, behind the proxy on `/lab/`) owns
session snapshots. Same rules as every other Settings route: loopback only,
`Authorization: Bearer <lab token>` (the proxy adds it), and writes need the
`X-Canfar-Lab: 1` header. Bodies are JSON, at most 64 KiB.

| Method and path | Body | Reply |
|---|---|---|
| `POST /api/session/tabs` | `{"tabs": [{"id": "jupyter", "files": ["proj/a.ipynb"]}, …], "active": "jupyter", "jupyter_workspace": "default"}` | `200 {"ok", "tabs", "active", "jupyter_workspace", "source": "live", "updated_at"}`; `400` on a bad body |
| `GET /api/session/tabs` | — | `200` same shape. `source` is `"live"` (posted this session), `"snapshot:<name>"` (from the snapshot just resumed), or `null` with `tabs: []` |
| `POST /api/session/resume` | `{"name"?: "<snapshot>", "install_envs"?: true}` | `202 {"ok", "job"}`; the job's `result` has `restored`, `skipped`, `repo_results`, `envs`, `chats`, `dsh`, `tabs`. `400` when there is no snapshot |
| `POST /api/session/fresh` | — | `200`: "Start fresh"; Settings stops offering the resume card this session |
| `GET /api/jobs/<id>` / `…/events` | — | job progress, as for every Settings job |

Tab ids: 1-32 of `a-z 0-9 - _ .` (the ids of the image's `studio-tabs.json`: `agent`,
`terminal`, `jupyter`, `marimo`, `vscode`, `lab`). At most 32 tabs and 200
files per tab; `active` must be one of the ids; file paths are as the tab knows
them (relative to the code folder, or absolute). The proxy should:

1. post the tab list whenever a tab or its open file changes (debounced; the
   latest post wins, and the next snapshot takes it);
2. on page load, `GET /api/session/tabs`; when `source` starts with
   `snapshot:` reopen those tabs and files once, then post the live list;
3. after a resume job it started finishes (`GET /api/jobs/<id>` until not
   `running`), do the same with `result.tabs`.

Tabs travel only inside snapshots; the live list is per session
(`$SCRATCH/.canfar-lab-session-$USER/tabs.json`, `$CANFAR_LAB_SESSION_DIR`
overrides).

## Teams

Two delegation mechanisms, deliberately layered — pick one per task.

**Specialist consults — the `CANFAR Studio Team` preset.** New session → preset
**CANFAR Studio Team** gives a chaired team of fourteen personas, each reachable
through its own tool (`ask_statistician`, `ask_canfar_expert`, `ask_plot_master`,
`ask_devils_advocate`, …) with a research-and-run tool
view (models inherit your session route; never pinned). Use it for a review, a referee report, or an adversarial pass. The protocol
is the `review-panel` skill.

**Agent Teams — the durable roster.** Ask for a team in the chat and the Lead
creates named teammates that share this working tree, message each other, and
track work on a task board whose `blockedBy` edges form a real DAG. Messages and
task state survive reloads, so a teammate that was offline gets its queued
messages when it resumes. Use it for work that outlives one turn.

The `astroai-team-charter` skill is the shared playbook for both: choosing
between them, the standard role roster, the six-part brief a delegated member
needs, why teammates must never be handed a paraphrase of the artefact, and the
escalation ladder to real compute.

Upstream caveat: the Team layers are published under experimental names with no
stability guarantee, and the stable Web presets still mount the legacy child
controls, so a session can show both surfaces. Teams are one `--no-team` flag
away from being off.

## Skills

dsh discovers skills from these roots, in precedence order:

| Rank | Root |
|---|---|
| 100 | `<repo>/.dsh/skills` (per project) |
| 200 | `<repo>/.agents/skills` |
| 300 | the managed AstroAI pack: `~/.canfar/lab/review-bench/skills` |
| 400 | `$DSH_HOME/skills` |
| 500 | `~/.agents/skills` |
| 600 | bundled |

```bash
npx skills add astroai/canfar-skills    # 23 CANFAR platform skills
```

`canfar lab studio --doctor` verifies discovery rather than trusting the install.

## Models and providers

`--prepare` seeds credential references for the routes declared in
[`support.yaml`](https://github.com/astroai/canfar-lab/blob/main/src/canfar_lab/data/agent/support.yaml)
into `$DSH_HOME/settings.yaml`: the DeepSeek route and the catalog routes
(`openai`, `anthropic`, `google`) as credential references, and any route dsh's
installed catalog does not ship — OpenCode Go and OpenCode Zen — as hand-declared
providers (protocol + endpoint). The models catalog is fetched live from
``GET {base_url}/models`` at ``--prepare`` time (yaml keeps a small offline
fallback only). When Settings has no default yet, ``--prepare`` selects
``deepseek-v4.1-flash-free`` on OpenCode Zen. A provider and model you already
saved in Settings → Models are left as they are.

Keys are **not** required before the session starts. Prepare only writes
`apiKeyEnv` names (and the Go endpoint/models); the secret itself comes later
from Settings → Models, the environment, `~/.canfar/lab/.env`, or
`$DSH_HOME/.credentials.yaml`. On CANFAR that means: Connect → paste the key
in Settings → pick a model. Add a gateway by hand in **Settings → Add a custom
provider**, or declare it once in `support.yaml` so every machine and image
gets it.

### A free local model (opt-in)

No key yet? Chat can use **Gemma 4 E2B** (Apache-2.0) on the session's own CPU:
private, free and keyless, but slower and weaker than a provider model. Settings
offers it in the Chat step ("Use a free local model"); the CLI is
`canfar lab model use local`. Limits, stated where it is offered:

- the first reply takes about a minute (Chat's system prompt and tools are
  ~5.7k tokens on a CPU; later turns reuse that cache), then 5-20 tokens/s;
- ~3.5 GB of RAM; refused below 6 GB of RAM or 2 cores;
- weights (2.8 GB, `gemma-4-E2B-it-Q4_0.gguf`) live on `$SCRATCH`, never `$HOME`.

How it works: the weights are copied from the operator's staged copy
(`$CANFAR_LAB_MODEL_DIR`, below) to `$SCRATCH/.canfar-lab/models/` and checked
(sha256), or downloaded from Hugging Face when nothing is staged.
`llama-server` (`/opt/astroai/bin/llama-server`, else `$CANFAR_LAB_LLAMA_SERVER`,
else `PATH`) listens on `127.0.0.1` only (port 11435 when free), one slot, 16k
context, one thread per core, weights read into RAM, thinking off, with a
per-user key. Chat gets a hand-declared `local` route plus that key
(`CANFAR_LAB_LOCAL_MODEL_KEY` in `$DSH_HOME/.credentials.yaml`):

```yaml
- id: llm-pi-ai
  config:
    providers:
      local:
        apiKeyEnv: CANFAR_LAB_LOCAL_MODEL_KEY
        api: openai-completions
        baseURL: http://127.0.0.1:11435/v1
        displayName: Local (Gemma 4 E2B)
        models:
        - {id: gemma-4-e2b, name: Gemma 4 E2B (local), contextWindow: 16384,
           maxTokens: 2048, input: [text]}
- id: agent-default-model
  config: {provider: local, model: gemma-4-e2b}
```

This is the one case where canfar-lab writes `agent-default-model`, and only
while the local model is chosen: `canfar lab model use provider` stops the
server, drops the route and the key, and restores the default you had before.
The choice is kept in `~/.canfar/lab/local-model.json`.

**Operators** stage the weights once in a shared, read-only place and point
sessions at it:

```bash
canfar lab model stage --to /arc/projects/<project>/models/gemma-4-e2b
export CANFAR_LAB_MODEL_DIR=/arc/projects/<project>/models/gemma-4-e2b   # image env, or model_dir in config.yaml
```

`stage` downloads (or `--from FILE` copies), verifies the sha256 and writes
`manifest.json` (file, size, sha256, license, source). There is no default path.

**Images** ship `llama-server` at `/opt/astroai/bin/llama-server` and run this at
every session start, in the background; it does nothing unless the user chose
the local model:

```bash
canfar lab model ensure >/tmp/canfar-lab-model.log 2>&1 &
```

## CANFAR

```bash
canfar create --name studio contributed images.canfar.net/astroai/studio:26.09
```

Connect URL → the Studio UI. The blue **AstroAI** chip opens the agent hub.

dsh refuses to bind anything but loopback, so the image runs `dsh` on
`127.0.0.1:3080` and a public proxy on `0.0.0.0:5000` that rewrites asset paths,
prepends `/session/contrib/<id>` in an early fetch/WebSocket shim, forwards the
browser `Host`, and splices WebSocket upgrades. Studio passes every authority
that reaches the deployment through `--trusted-host`, because dsh's `/api` fence
refuses a `Host` it does not know:

```bash
export ASTROAI_STUDIO_TRUSTED_HOST=ws-uv.canfar.net   # comma/space separated
```

An image that serves several hostnames can bake them instead, one per line, in
`$DSH_HOME/studio-trusted-hosts`; the pod hostname is always trusted, and
`ASTROAI_STUDIO_DSH` points Studio at a specific `dsh` binary when PATH is not
the answer.

Do **not** put Studio behind the vscode or notebook `/proxy/3080/` path: dsh
builds absolute `/api` URLs, which escape that prefix.

## Jobs and workloads

The `canfar lab mcp serve` row gives a Studio session the same CANFAR tooling as the
CLI:

| Tool | What it does |
|---|---|
| `cluster_start` / `cluster_status` / `cluster_stop` / `dashboard_url` | the autoscaling Ray cluster |
| `job_submit` / `job_run` | start a command or script, waiting or not |
| `job_status` / `job_logs` / `job_cancel` / `job_list` | per-run lifecycle |
| `job_wait` | wait for a job to finish, like `canfar lab jobs wait` |
| `session_resources` | this session's CPU / RAM / GPU / scratch / home headroom |
| `jobs_report` | a markdown report over every job, ready to paste into a reply |

So a chat can plan, launch, monitor and report on real batch compute; the task
board's `blockedBy` graph is the visible plan, and the submitted jobs are the
execution. Check `session_resources` before promising throughput — an
interactive session is capped, and heavy or GPU work belongs on the cluster.

The row is written at `--prepare` time with the absolute path of the `canfar-lab`
that ran it, so it survives login nodes without the venv's `bin` on their
`PATH`. That also means upgrading the CLI does not retarget an existing profile:
re-run `canfar lab studio --prepare`, and confirm with `--doctor`, which handshakes
the *baked* command in a **scrubbed environment** — no `PYTHONPATH`, exactly what
the session gets — and fails the check if any CANFAR tool is missing. A row
pointing at a CLI older than the one you installed shows up as `10 tool(s),
missing session_resources, jobs_report` rather than as silence.

To run the row against a checkout whose CLI is ahead of the installed one
(developing Studio itself), pin it — the pin is remembered, so later
`--prepare` runs keep it:

```bash
canfar lab studio --prepare --mcp-bin ~/src/astroai/canfar-lab/.pixi/envs/default/bin/canfar-lab
```

That writes `ASTROAI_STUDIO_MCP_BIN` to `~/.canfar/lab/.env`. Clearing the key
restores the default (whatever `canfar-lab` resolves to on `PATH`), which is what a
committed, upgraded CLI wants.

## Troubleshooting

Run `canfar lab studio --doctor` first; it checks the harness binary, the profile
manifest and layer order, the composed tree (`dsh --profile astroai
--dump-config`), the state root, the port, the MCP handshake and its tool
inventory, skill discovery, the provider routes and the session's resource
envelope, and prints the fix for anything that fails. Exit status is `1` when a
check is fatal, so it doubles as a container smoke test.

| Symptom | Cause |
|---|---|
| `No dsh executable found` | install the newest: `canfar lab studio --install-dsh`. Never `npx -y @deepseek-ai/dsh …` — npm ≥ 10 swallows the launcher flags Studio depends on |
| `TEAM LAYERS UNAVAILABLE: no pnpm` | `dsh plugin` forwards to pnpm: `corepack enable pnpm`, then re-run `--prepare` |
| Team layers off after a failed install | the manifest is rewritten without them so the profile still boots: fix the cause and re-run `--prepare` |
| `--dump-config` fails | a declared bundle is not installed, or a patch row targets a row this dsh version no longer ships |
| KaTeX error mid-stream | upstream behaviour: streaming parses GFM only and settles into math when the block completes |
| `410`/`404` on `/api` behind a proxy | the deployment's `Host` is not in `--trusted-host` |

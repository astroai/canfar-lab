# Optional configuration

Paths resolve from session environment variables (`SRCDIR`, `SCRATCH`,
`PROJECT`) and standard CANFAR mount points. `WORK` is an alias of `SRCDIR`.
Optional preferences live at **`~/.canfar/lab/config.yaml`**. Every key is optional.

```yaml
# example
default_pm: pixi          # pixi | uv
clone_from_env: ml-base   # default --from-env name
srcdir: ~/src             # source dir when no $SRCDIR/$WORK or Settings folder
snapshots_dir: /arc/projects/mygroup/me/snapshots   # off the home quota
```

Precedence, highest first:

1. `CANFAR_LAB_*` variables: explicit, so they win over YAML.
2. `~/.canfar/lab/config.yaml`.
3. The generic `SCRATCH`. Session images set it as a default
   (`ENV SCRATCH=/scratch`), so a `scratch_dir` in `config.yaml` beats it.

The source dir is the exception: the code folder chosen in Settings is the
supported control, and a session passes it in as `SRCDIR` / `WORK`. So a YAML
`work_dir` / `srcdir` applies only when none of these is set. The order is
`CANFAR_LAB_WORK_DIR`, `$SRCDIR`, a `$WORK` other than the image's `/srcdir`,
the Settings code folder, the image's `$WORK`, then the YAML key.

The snapshot folder follows the same rule: `CANFAR_LAB_SNAPSHOTS_DIR` (or the
older `CANFAR_LAB_SNAPSHOT_DIR`), then the folder picked in Settings → Code →
Snapshots (kept in `~/.canfar/lab/workspace.json`), then `snapshots_dir` in
`config.yaml`, then `~/.canfar/lab/snapshots`. `canfar lab save`, `resume`,
the automatic saves and the Settings page all use that one folder;
`canfar lab config workspace show` prints it and what chose it.

| Variable | YAML key |
|----------|----------|
| `CANFAR_LAB_WORK_DIR` (wins), then `SRCDIR` / `WORK` (also beat YAML) | `work_dir` / `srcdir` |
| `CANFAR_LAB_SCRATCH_DIR` (wins), then `SCRATCH` (loses to YAML) | `scratch_dir` |
| `CANFAR_LAB_SAVE_DIR` | `save_dir` |
| `CANFAR_LAB_SNAPSHOTS_DIR` (wins; `CANFAR_LAB_SNAPSHOT_DIR` is an older alias), then the Settings snapshot folder | `snapshots_dir` (default `~/.canfar/lab/snapshots`) |
| `CANFAR_LAB_DEFAULT_PM` | `default_pm` |
| `CANFAR_LAB_CLONE_FROM_ENV` | `clone_from_env` |
| `CANFAR_LAB_DESK` | `desk` (`1`/`true`/`yes` opens the CANFAR bar at boot; otherwise click its CANFAR handle) |

`SRCDIR` wins over `WORK` when both are set. Every other key `name` is also
`CANFAR_LAB_NAME` (for example `desk_port` and `CANFAR_LAB_DESK_PORT`), and the
variable wins. A malformed `config.yaml` or a value of the wrong type stops the
command with an error naming the file or the variable.

Inspect current settings:

```bash
canfar lab config show
canfar lab config path
canfar lab --json config show
```

Workbench settings stay in `~/.canfar/lab/` so published git repos remain
portable (`pixi.toml` / `pyproject.toml` only).

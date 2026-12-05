# Optional configuration

Paths resolve from session environment variables (`SRCDIR`, `SCRATCH`,
`PROJECT`) and standard CANFAR mount points. `WORK` is an alias of `SRCDIR`.
Optional preferences live at **`~/.canfar/lab/config.yaml`**. Every key is optional.

```yaml
# example
default_pm: pixi          # pixi | uv
clone_from_env: ml-base   # default --from-env name
srcdir: ~/src             # default source dir (else $SRCDIR / $SCRATCH/src)
```

Precedence, highest first:

1. `CANFAR_LAB_*` variables: explicit, so they win over YAML.
2. `~/.canfar/lab/config.yaml`.
3. The generic `SRCDIR`, `WORK` and `SCRATCH`. Session images set these as
   defaults (`ENV WORK=/srcdir SCRATCH=/scratch`, the shell profile), so a
   value you put in `config.yaml` beats them.

| Variable | YAML key |
|----------|----------|
| `CANFAR_LAB_WORK_DIR` (wins), then `SRCDIR` / `WORK` (lose to YAML) | `work_dir` / `srcdir` |
| `CANFAR_LAB_SCRATCH_DIR` (wins), then `SCRATCH` (loses to YAML) | `scratch_dir` |
| `CANFAR_LAB_SAVE_DIR` | `save_dir` |
| `CANFAR_LAB_DEFAULT_PM` | `default_pm` |
| `CANFAR_LAB_CLONE_FROM_ENV` | `clone_from_env` |
| `CANFAR_LAB_DESK` | `desk` (`1`/`true`/`yes` opens the CANFAR bar at boot; otherwise click its CANFAR handle) |

`SRCDIR` wins over `WORK` when both are set. With neither `CANFAR_LAB_WORK_DIR`
nor a YAML key, the source dir is `$SRCDIR`, then a `$WORK` other than the
image's `/srcdir`, then the code folder chosen in Settings. Every other key `name` is also `CANFAR_LAB_NAME` (for
example `desk_port` and `CANFAR_LAB_DESK_PORT`), and the variable wins. A
malformed `config.yaml` or a value of the wrong type stops the command with an
error naming the file or the variable.

Inspect current settings:

```bash
canfar lab config show
canfar lab config path
canfar lab --json config show
```

Workbench settings stay in `~/.canfar/lab/` so published git repos remain
portable (`pixi.toml` / `pyproject.toml` only).

#!/bin/bash
# AstroAI lab session environment — sourced from /etc/astroai-lab/profile.sh
# Image PATH (/opt/astroai/...) is applied in /etc/profile.d/astroai.sh after export.

# `[`, not `[[`: this line must also parse when sh/dash sources the file.
[ -n "${BASH_VERSION:-}" ] || return 0 2>/dev/null || exit 0

if [[ -n "${CANFAR_LAB_PROFILE_LOADED:-}" ]]; then
    return 0 2>/dev/null || true
fi
CANFAR_LAB_PROFILE_LOADED=1

# Stderr → canfar logs (non-interactive only; a terminal user should not see
# boot chatter). Always ~/.canfar/lab/boot.log on shared home; `env export`
# below rotates it to boot.log.1 past 256 KB. Builtins only: no fork per line.
astroai_boot_log() {
    local ts sid kind line dir
    TZ=UTC printf -v ts '%(%Y-%m-%dT%H:%M:%SZ)T' -1 2>/dev/null || ts='?'
    sid="${skaha_sessionid:-${SKAHA_SESSIONID:-?}}"
    kind="${ASTROAI_SESSION_KIND:-?}"
    line="${ts} sid=${sid} pid=$$ kind=${kind} $*"
    [[ -t 2 ]] || echo "[astroai-boot] ${line}" >&2 || true
    dir="${CANFAR_LAB_CONFIG_DIR:-${HOME}/.canfar/lab}"
    [[ -d "${dir}" ]] || mkdir -p "${dir}" 2>/dev/null || return 0
    echo "${line}" >> "${dir}/boot.log" 2>/dev/null || true
}

astroai_boot_log "profile:start"

if command -v canfar-lab >/dev/null 2>&1; then
    _canfar_lab_cli="canfar-lab"
elif [[ -x /opt/canfar/bin/canfar-lab ]]; then
    _canfar_lab_cli="/opt/canfar/bin/canfar-lab"
fi

if [[ -n "${_canfar_lab_cli:-}" ]]; then
    astroai_boot_log "profile:env export"
    # shellcheck disable=SC1090
    # --no-ensure: dirs already created by common-init / prior shells; skip NFS
    # mkdir storms. Ray address is env/persisted only (no canfar ps here).
    # Capture first: `eval "$(cmd)"` takes the status of eval, never of cmd.
    if _canfar_lab_env="$("${_canfar_lab_cli}" env export --no-ensure)"; then
        eval "${_canfar_lab_env}"
    else
        echo "canfar lab env export failed — session paths may be incomplete" >&2
    fi
    unset _canfar_lab_env
    # --no-ensure names TMPDIR without creating it. Only contributed-session
    # startups create it; headless jobs and a new cache root do not, and a
    # missing TMPDIR breaks mktemp, pip and IRAF (tmp$). One mkdir, no walk.
    if [[ -n "${TMPDIR:-}" ]] && ! { mkdir -p "${TMPDIR}" 2>/dev/null && [[ -w "${TMPDIR}" ]]; }; then
        export TMPDIR=/tmp
    fi
    astroai_boot_log "profile:env export done"
else
    echo "canfar-lab: command not found — session paths may be incomplete" >&2
fi
unset _canfar_lab_cli

# Model API keys saved from Studio / `canfar lab agent keys set` (0600, NAME=value).
# Interactive shells re-read the file once it changes, so a key saved (or
# removed) in the Studio hub reaches terminals already open — before the next
# command runs, not one command late. Writers replace the file atomically:
# the inode changes on every save.
_astroai_keys_file="${HOME}/.canfar/lab/.env"
_astroai_keys_stamp=""
_astroai_keys_names=""
_astroai_keys_load() {
    local stamp name
    # GNU stat (-c) on Linux; BSD stat (-f) on macOS. A missing file leaves stamp empty.
    stamp="$(stat -c '%i %Y' "${_astroai_keys_file}" 2>/dev/null || stat -f '%i %m' "${_astroai_keys_file}" 2>/dev/null || true)"
    [[ "${stamp}" == "${_astroai_keys_stamp}" ]] && return 0
    _astroai_keys_stamp="${stamp}"
    for name in ${_astroai_keys_names}; do unset "${name}"; done
    _astroai_keys_names=""
    [[ -r "${_astroai_keys_file}" ]] || return 0
    _astroai_keys_names="$(sed -n 's/^\([A-Za-z_][A-Za-z0-9_]*\)=.*/\1/p' "${_astroai_keys_file}")"
    set -a
    # shellcheck disable=SC1090
    source "${_astroai_keys_file}"
    set +a
}
_astroai_keys_load
if [[ $- == *i* ]]; then
    # DEBUG fires before every simple command: at most one stat per 2 s, and
    # no fork in the trap itself. $SECONDS (bash 3.2 has it; EPOCHSECONDS is
    # bash 5) counts up from shell start, which is all a throttle needs.
    _astroai_keys_at=${SECONDS}
    _astroai_keys_preexec() {
        _astroai_keys_at=${SECONDS}
        _astroai_keys_load
    }
    [[ -n "$(trap -p DEBUG)" ]] ||
        trap '(( SECONDS - _astroai_keys_at < 2 )) || _astroai_keys_preexec' DEBUG
    PROMPT_COMMAND="_astroai_keys_load${PROMPT_COMMAND:+; ${PROMPT_COMMAND}}"
fi

_CANFAR_LAB_SHELL_DIR="${CANFAR_LAB_SHELL_DIR:-/etc/astroai-lab}"
if [[ -f "${_CANFAR_LAB_SHELL_DIR}/hooks.sh" ]]; then
    # shellcheck disable=SC1091
    source "${_CANFAR_LAB_SHELL_DIR}/hooks.sh"
fi

alias py="python3"
alias ll="ls -alF"
alias la="ls -A"

if [[ -n "${BASH_VERSION:-}" ]]; then
    astroai_boot_log "profile:completions"
    command -v uv >/dev/null 2>&1 && eval "$(uv generate-shell-completion bash)"
    command -v pixi >/dev/null 2>&1 && eval "$(pixi completion --shell bash)"
    command -v gh >/dev/null 2>&1 && eval "$(gh completion -s bash)"
    command -v rg >/dev/null 2>&1 && eval "$(rg --generate complete-bash)"
    command -v fzf >/dev/null 2>&1 && eval "$(fzf --bash)"
fi
astroai_boot_log "profile:done"

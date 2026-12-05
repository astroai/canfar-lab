#!/usr/bin/env bash
# Full local CI for canfar-lab — mirrors .github/workflows/ci.yml.
# CI_RAY=1 also runs the Ray tests (the `ray` job; scripts/ci-ray.sh).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

if ! command -v pixi >/dev/null 2>&1; then
    echo "error: pixi is required (https://pixi.sh)" >&2
    exit 1
fi

pixi install --frozen

echo "==> ruff check"
pixi run lint

echo "==> ruff format"
pixi run format-check

echo "==> ty check"
# CONDA_PREFIX can point ty at a conda site-packages on some dev machines.
env -u CONDA_PREFIX pixi run typecheck

echo "==> wheel data"
bash scripts/check-wheel.sh

echo "==> CLI audit"
# GITHUB_ACTIONS=true makes typer/rich emit ANSI SGR codes in --help output,
# exactly as on ubuntu-latest runners. This exercises the audit script's
# strip_ansi path locally so the local gate matches the remote CI gate.
GITHUB_ACTIONS=true bash scripts/audit-cli-help.sh

echo "==> pytest"
pixi run test

if [[ "${CI_RAY:-0}" == "1" ]]; then
    # Ray scenario + live token-auth tests in their own venv (see ci-ray.sh).
    echo "==> pytest tests/workload with Ray"
    bash scripts/ci-ray.sh
fi

echo "ok: all local CI checks passed"
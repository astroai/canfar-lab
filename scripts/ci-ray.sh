#!/usr/bin/env bash
# Ray tests for canfar-lab: tests/workload with ray[default] installed, so the
# autoscaler scenarios (Ray's StandardAutoscaler and v2 adapter against a Skaha
# stub) and the live token-auth tests (a real token-mode Ray head on free local
# ports) run instead of being skipped. Any skipped test fails this gate.
#
# The Pixi env has no Ray (it would add ~100 packages to every platform's lock),
# so this uses its own uv venv. Pin: Ray and Python match the ray-manager and
# ray-worker images (canfar-containers config/ray-deps.txt, PYTHON_VERSION).
#
#   bash scripts/ci-ray.sh            # or CI_RAY=1 ./scripts/ci.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"

# 2.61.0: token auth is Ray's default and a Jobs client with no token fails at
# construction; the tests pin both (test_ray_auth_live.py).
RAY_VERSION="${RAY_VERSION:-2.61.0}"
RAY_PYTHON="${RAY_PYTHON:-3.13}"
VENV="${CI_RAY_VENV:-${ROOT}/.venv-ray}"

if ! command -v uv >/dev/null 2>&1; then
    echo "error: uv is required for the Ray tests (https://docs.astral.sh/uv/)" >&2
    exit 1
fi

if [[ ! -x "${VENV}/bin/python" ]]; then
    uv venv --quiet --python "${RAY_PYTHON}" "${VENV}"
fi
uv pip install --quiet --python "${VENV}/bin/python" -e '.[dev]' "ray[default]==${RAY_VERSION}"
"${VENV}/bin/python" -c "import ray; assert ray.__version__ == '${RAY_VERSION}', ray.__version__"

report="$(mktemp)"
trap 'rm -f "${report}"' EXIT
# --no-cov: the coverage floor is for the whole suite, not this subset.
env -u RAY_ADDRESS -u RAY_AUTH_TOKEN "${VENV}/bin/python" -m pytest tests/workload \
    -q --no-cov -p no:cacheprovider -rs --junitxml="${report}"
"${VENV}/bin/python" - "${report}" <<'PY'
import sys
import xml.etree.ElementTree as ET

root = ET.parse(sys.argv[1]).getroot()
suites = [root] if root.tag == "testsuite" else list(root)
skipped = sum(int(s.get("skipped", 0)) for s in suites)
tests = sum(int(s.get("tests", 0)) for s in suites)
if skipped:
    sys.exit(f"error: {skipped} of {tests} Ray tests were skipped; they must all run here")
print(f"ok: {tests} Ray tests ran, none skipped")
PY

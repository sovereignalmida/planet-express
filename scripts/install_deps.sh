#!/usr/bin/env bash
# Install this checkout and exactly the dependencies its lock names, hash-checked (4.14,
# docs/designs/v4.14-locked-install.md). The one sequence deploy.sh, CI, the privileged tests and a release deploy run.
#
#   scripts/install_deps.sh PYTHON [LOCK]
#
# PYTHON is the interpreter to install into (venv/bin/python on a host). LOCK defaults to requirements.lock; CI and the
# dev box pass requirements-dev.lock. pip itself is in the lock, so it is pinned and hash-checked too. The second step
# builds this checkout, editable, from the backend the lock just installed, with no network. When the venv already
# matches the lock, nothing is installed.
set -euo pipefail
[[ $# -ge 1 && $# -le 2 ]] || { echo "usage: $0 PYTHON [LOCK]" >&2; exit 2; }
python=$1
cd "$(dirname "$(readlink -f "$0")")/.."
lock=${2:-requirements.lock}
[[ -f "$lock" ]] || { echo "install_deps.sh: $lock is missing: this checkout is incomplete" >&2; exit 1; }

pip=("$python" -m pip --disable-pip-version-check)
"${pip[@]}" install --quiet --require-hashes --no-deps -r "$lock"
"${pip[@]}" install --quiet --no-deps --no-build-isolation --no-index -e .
"${pip[@]}" check

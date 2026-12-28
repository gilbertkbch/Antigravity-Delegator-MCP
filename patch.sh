#!/usr/bin/env bash
# POSIX launcher for scripts/patch.py.
set -euo pipefail

REPO_ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VENV_PYTHON="$REPO_ROOT/.venv/bin/python"

find_python() {
    local candidate
    for candidate in python3 python; do
        if command -v "$candidate" >/dev/null 2>&1 \
            && "$candidate" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
            command -v "$candidate"
            return 0
        fi
    done
    return 1
}

PYTHON=""
if [[ -x "$VENV_PYTHON" ]] \
    && "$VENV_PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    PYTHON="$VENV_PYTHON"
else
    PYTHON="$(find_python || true)"
fi

if [[ -z "$PYTHON" ]] || [[ ! -x "$PYTHON" ]] \
    || ! "$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
    printf '%s\n' 'error: Python 3.11+ is required. Install it and rerun patch.' >&2
    exit 1
fi

exec "$PYTHON" "$REPO_ROOT/scripts/patch.py" "$@"

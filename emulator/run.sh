#!/usr/bin/env bash
# Convenience launcher: sets up a local virtualenv with the Python deps and
# starts the emulator.  Any arguments are forwarded to main.py.
set -euo pipefail

EMU_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$EMU_DIR/.venv"
PY="$VENV/bin/python"

if [[ ! -x "$PY" ]]; then
    echo "Creating virtual environment in $VENV ..."
    if command -v uv >/dev/null 2>&1; then
        uv venv "$VENV"
    else
        python3 -m venv "$VENV"
    fi
fi

if ! "$PY" -c 'import unicorn, pygame, PIL' >/dev/null 2>&1; then
    echo "Installing Python dependencies ..."
    if command -v uv >/dev/null 2>&1; then
        uv pip install --python "$PY" -r "$EMU_DIR/requirements.txt"
    else
        "$PY" -m ensurepip --upgrade >/dev/null 2>&1 || true
        "$PY" -m pip install -r "$EMU_DIR/requirements.txt"
    fi
fi

exec "$PY" "$EMU_DIR/main.py" "$@"

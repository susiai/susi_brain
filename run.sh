#!/bin/sh
set -eu
cd "$(dirname "$0")"
if [ -x .venv/bin/python ]; then
    exec .venv/bin/python -m src compute "$@"
fi
exec python3.12 -m src compute "$@"

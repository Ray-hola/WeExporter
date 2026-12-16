#!/bin/sh
set -eu
root=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
if [ "$#" -eq 0 ] || [ "$1" = "--port" ]; then
    set -- web "$@"
fi
if [ -x "$root/.venv/bin/python" ]; then
    exec "$root/.venv/bin/python" "$root/we-exporter" "$@"
fi
exec "$root/we-exporter" "$@"

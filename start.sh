#!/bin/sh
set -eu
root=$(CDPATH= cd "$(dirname "$0")" && pwd -P)
if [ "$#" -eq 0 ] || [ "$1" = "--port" ]; then
    set -- web "$@"
fi
exec "$root/wechat-cli-upload" "$@"

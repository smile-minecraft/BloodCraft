#!/bin/sh
# Container entry point. It execs the CLI so the bot gets real signals and the
# exit code is the CLI's own (0 ok, 1 failed, 2 refused, 3 backend absent).
set -eu

binary=/usr/local/bin/bloodcraft

if [ ! -x "$binary" ]; then
    echo "bloodcraft-entry: $binary is missing or not executable" >&2
    exit 1
fi

exec "$binary" "$@"

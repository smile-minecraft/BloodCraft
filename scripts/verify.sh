#!/bin/sh
# The one command CI runs. It owns no logic of its own: every gate lives in the
# Makefile so a local run and a CI run cannot drift apart.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
exec make verify

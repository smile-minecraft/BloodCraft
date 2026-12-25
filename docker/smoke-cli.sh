#!/bin/sh
# Smoke test for the CLI: it must run, pass its own self check and render.
#
# Both subcommands call ffi-thin through the real C ABI: --self-check creates a
# channel, publishes an observation, reads it back from a second handle and
# destroys it, so a host (or container) in which shared memory is unavailable
# fails here instead of at a user's first bot. render-selftest writes a PNG
# through the built-in CPU raycaster, which proves no GPU and no Mojang assets
# are needed to produce a frame.
#
# The binary is an argument so the same file runs inside an image and on a build
# host: `make package-verify` runs it too, because a script that only executes
# during a Docker build is never checked.
set -eu

binary=${1:-/usr/local/bin/bloodcraft}

if [ ! -x "$binary" ]; then
    echo "smoke-cli: $binary is missing or not executable" >&2
    exit 1
fi

out=$(mktemp)
trap 'rm -f "$out"' EXIT

"$binary" --version
"$binary" --self-check
"$binary" render-selftest --out "$out"

test -s "$out" || { echo "smoke-cli: render-selftest wrote no bytes" >&2; exit 1; }
printf 'smoke-cli: ok (%s bytes of PNG)\n' "$(wc -c < "$out" | tr -d ' ')"

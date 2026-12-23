#!/bin/sh
# Smoke test for the render image: software Vulkan present, CPU frame valid.
#
# Two separate claims are checked, and they are kept separate on purpose:
#
#   1. A software Vulkan device is installed and discoverable. That is what the
#      optional Tier 2 plugin will load into; the plugin itself is separate work
#      and is not in this image.
#   2. The built-in Tier 1 CPU raycaster writes a valid PNG where there is no
#      GPU and no Mojang asset. This is the claim the specification makes about
#      render-selftest, and it is checked by validating the file itself rather
#      than by trusting the exit code.
#
# Usage: smoke-render.sh [BINARY] [ICD_DIR]
#
# Both arguments default to the image's paths, so the same file runs on a build
# host: the PNG claim works everywhere, and the Vulkan claim is skipped when the
# ICD directory does not exist unless MCBOT_REQUIRE_VULKAN=1. The render image
# sets that variable, so the image must have Lavapipe for its build to pass.
set -eu

binary=${1:-/usr/local/bin/mcbot}
icd_dir=${2:-/usr/share/vulkan/icd.d}

if [ ! -x "$binary" ]; then
    echo "smoke-render: $binary is missing or not executable" >&2
    exit 1
fi

found=0
if [ -d "$icd_dir" ]; then
    for icd in "$icd_dir"/*.json; do
        [ -f "$icd" ] || continue
        found=$((found + 1))
        printf 'smoke-render: Vulkan ICD %s\n' "$(basename "$icd")"
    done
fi
if [ "$found" -eq 0 ]; then
    if [ "${MCBOT_REQUIRE_VULKAN:-0}" = "1" ]; then
        echo "smoke-render: no Vulkan ICD in $icd_dir but MCBOT_REQUIRE_VULKAN=1" >&2
        exit 1
    fi
    printf 'smoke-render: skipped the Vulkan check (%s has no ICD on this host)\n' "$icd_dir"
fi

out=$(mktemp)
trap 'rm -f "$out"' EXIT

"$binary" render-selftest --out "$out" --json

# Validate the PNG by its own signature and IHDR, so a truncated or empty file
# cannot pass: 8-byte signature, then a 4-byte length, 'IHDR', width, height.
python3 - "$out" <<'PY'
import pathlib
import struct
import sys

path = pathlib.Path(sys.argv[1])
payload = path.read_bytes()
if len(payload) < 33:
    raise SystemExit(f"smoke-render: {path} is too short for a PNG ({len(payload)} bytes)")
if payload[:8] != b"\x89PNG\r\n\x1a\n":
    raise SystemExit(f"smoke-render: {path} is not a PNG")
length, kind = struct.unpack(">I4s", payload[8:16])
if kind != b"IHDR" or length != 13:
    raise SystemExit(f"smoke-render: {path} has no IHDR")
width, height = struct.unpack(">II", payload[16:24])
if width == 0 or height == 0:
    raise SystemExit(f"smoke-render: {path} is {width}x{height}")
print(f"smoke-render: ok ({width}x{height} PNG, {len(payload)} bytes)")
PY

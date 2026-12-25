#!/bin/sh
# Smoke test for the render image: software Vulkan present, CPU frame valid,
# and the Tier 2 plugin rendering through Lavapipe when it is installed.
#
# Three separate claims are checked, and they are kept separate on purpose:
#
#   1. A software Vulkan device is installed and discoverable. That is what
#      the optional Tier 2 plugin loads into.
#   2. The built-in Tier 1 CPU raycaster writes a valid PNG where there is no
#      GPU and no Mojang asset. This is the claim the specification makes about
#      render-selftest, and it is checked by validating the file itself rather
#      than by trusting the exit code.
#   3. When the Tier 2 plugin is present, render-selftest --render-plugin
#      --require-gpu draws the frame through the plugin's Vulkan path. With
#      BLOODCRAFT_REQUIRE_VULKAN=1 (what the image builds with) this is a hard
#      failure if Lavapipe is not there, which is the acceptance criterion the
#      render image exists for: "no GPU container, Mesa Lavapipe, passes
#      render-selftest".
#
# Usage: smoke-render.sh [BINARY] [ICD_DIR] [PLUGIN]
#
# All arguments default to the image's paths, so the same file runs on a build
# host: the PNG claim works everywhere, and the Vulkan and plugin claims are
# skipped when the ICD directory or the plugin does not exist unless
# BLOODCRAFT_REQUIRE_VULKAN=1. The render image sets that variable, so the image
# must have Lavapipe (and its plugin must load it) for its build to pass.
set -eu

binary=${1:-/usr/local/bin/bloodcraft}
icd_dir=${2:-/usr/share/vulkan/icd.d}
plugin=${3:-/usr/local/lib/bloodcraft/plugins/libbloodcraft_render.so}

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
    if [ "${BLOODCRAFT_REQUIRE_VULKAN:-0}" = "1" ]; then
        echo "smoke-render: no Vulkan ICD in $icd_dir but BLOODCRAFT_REQUIRE_VULKAN=1" >&2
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

if [ ! -f "$plugin" ]; then
    if [ "${BLOODCRAFT_REQUIRE_VULKAN:-0}" = "1" ]; then
        echo "smoke-render: $plugin is missing but BLOODCRAFT_REQUIRE_VULKAN=1" >&2
        exit 1
    fi
    printf 'smoke-render: skipped the plugin check (%s is not on this host)\n' "$plugin"
    exit 0
fi

# The Tier 2 claim. Under BLOODCRAFT_REQUIRE_VULKAN=1 (what the render image builds
# with) the plugin must actually draw the frame through Vulkan (Lavapipe in the
# image): --require-gpu makes a fallback to the CPU renderer a hard failure,
# and the JSON must say the plugin loaded, a device answered and the backend is
# the Vulkan one.
#
# Without the variable the same check degrades honestly: the plugin must still
# load (a missing file or wrong ABI is always a failure here), but a machine
# with no Vulkan device may answer fallback_no_vulkan and keep the Tier 1
# backend - that is the graceful degradation render-selftest promises, and
# asserting it here keeps this file runnable on any build host.
tier2_out=$(mktemp)
tier2_report=$(mktemp)
trap 'rm -f "$out" "$tier2_out" "$tier2_report"' EXIT

if [ "${BLOODCRAFT_REQUIRE_VULKAN:-0}" = "1" ]; then
    "$binary" render-selftest --out "$tier2_out" --render-plugin "$plugin" --require-gpu --json >"$tier2_report"
else
    "$binary" render-selftest --out "$tier2_out" --render-plugin "$plugin" --json >"$tier2_report"
fi

python3 - "$plugin" "${BLOODCRAFT_REQUIRE_VULKAN:-0}" "$tier2_report" <<'PY'
import json
import sys

plugin, require_vulkan, report_path = sys.argv[1], sys.argv[2], sys.argv[3]
event = json.loads(open(report_path).read())
if not event.get("ok"):
    raise SystemExit(f"smoke-render: the plugin render failed: {event.get('message')}")
status = event.get("plugin_status")
if status not in {"loaded", "fallback_no_vulkan"}:
    raise SystemExit(f"smoke-render: the plugin did not load: {status} ({plugin})")
if require_vulkan == "1":
    if not event.get("device"):
        raise SystemExit(f"smoke-render: the plugin loaded but named no Vulkan device: {plugin}")
    if event.get("backend") != "vulkan":
        raise SystemExit(
            f"smoke-render: --require-gpu drew with {event.get('backend')!r}, not Vulkan: {plugin}"
        )
    print(
        "smoke-render: ok (Tier 2 plugin drew through "
        f"{event['device']}, {event['backend']} backend)"
    )
else:
    print(f"smoke-render: ok (Tier 2 plugin {status}, {event.get('backend')} backend)")
PY

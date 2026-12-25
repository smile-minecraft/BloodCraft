#!/usr/bin/env python3
"""End-to-end tests for `bloodcraft render-selftest` and the Tier 2 plugin.

The real binary is driven with the real plugin, the deliberately wrong-ABI
plugin and paths that are no plugin at all, so the promises this tier makes
are checked where an operator would meet them:

  * Without --render-plugin the Tier 1 CPU renderer answers exactly as it
    did before Tier 2 existed.
  * A plugin path that is missing, is not a library, or speaks another ABI
    falls back to Tier 1 and says so in its own words - exit 0, a real PNG,
    an honest plugin_status word.
  * With --require-gpu a fallback is a failure instead: non-zero, ok=false,
    and the message names --require-gpu. On a machine with a Vulkan device
    (Lavapipe in the render image) the same flag asks for the Vulkan frame
    and the JSON says plugin=loaded, backend=vulkan, a device name.
  * --assets-dir takes a local directory and refuses one that tries to walk
    out of itself.

BLOODCRAFT names the binary, RENDER_PLUGIN the real plugin, RENDER_BAD_ABI the
wrong-ABI plugin; `make render-cli-test` sets all three.
"""

import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BLOODCRAFT = Path(os.environ.get("BLOODCRAFT", ROOT / "build" / "bin" / "bloodcraft")).resolve()
EXT = ".dylib" if sys.platform == "darwin" else ".so"
PLUGIN = Path(
    os.environ.get("RENDER_PLUGIN", ROOT / "build" / "plugins" / ("libbloodcraft_render" + EXT))
).resolve()
BAD_ABI = Path(
    os.environ.get("RENDER_BAD_ABI", ROOT / "build" / "plugins-render-test" / ("libbad_abi" + EXT))
).resolve()

PATIENCE_S = 60.0

# What makes a PNG a PNG: signature, IHDR first, real dimensions.
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def run(*args):
    """Runs render-selftest and answers (exit code, JSON event, raw stdout)."""
    proc = subprocess.run(
        [str(BLOODCRAFT), "render-selftest", *args],
        capture_output=True,
        text=True,
        timeout=PATIENCE_S,
    )
    event = json.loads(proc.stdout) if proc.stdout.strip() else None
    return proc.returncode, event, proc.stdout


def png_size(path):
    """Reads (width, height) from a written PNG, or raises the PNG is not one."""
    payload = Path(path).read_bytes()
    if payload[:8] != PNG_SIGNATURE:
        raise AssertionError(f"{path} is not a PNG ({len(payload)} bytes)")
    length, kind = struct.unpack(">I4s", payload[8:16])
    if kind != b"IHDR" or length != 13:
        raise AssertionError(f"{path} has no IHDR")
    return struct.unpack(">II", payload[16:24])


def block_png(path, width, height, rgb):
    """Writes a minimal valid RGB PNG: what an asset override has to be."""
    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = b"".join(b"\x00" + bytes(rgb) * width for _ in range(height))
    payload = (
        PNG_SIGNATURE
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    Path(path).write_bytes(payload)


class RenderSelftestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "frame.png")

    def tearDown(self):
        self.tmp.cleanup()

    def assert_png_written(self, event):
        width, height = png_size(self.out)
        self.assertGreater(width, 0)
        self.assertGreater(height, 0)
        self.assertEqual(event["width"], width)
        self.assertEqual(event["height"], height)
        self.assertEqual(event["bytes"], Path(self.out).stat().st_size)
        self.assertGreater(event["pixels"], 0)

    # ── Tier 1: what every machine keeps ────────────────────────────────────

    def test_without_plugin_the_tier1_renderer_answers_as_before(self):
        code, event, out = run("--out", self.out, "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(event["status"], "ok")
        self.assertTrue(event["ok"])
        self.assertEqual(event["backend"], "cpu_dda")
        self.assertEqual(event["plugin_status"], "not_configured")
        self.assertEqual(event["device"], "")
        self.assert_png_written(event)

    # ── Graceful fallback: no plugin, wrong plugin, wrong ABI ───────────────

    def test_a_missing_plugin_path_falls_back_to_tier1_and_says_so(self):
        missing = os.path.join(self.tmp.name, "not-installed" + EXT)
        code, event, out = run("--out", self.out, "--render-plugin", missing, "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(event["ok"])
        self.assertEqual(event["backend"], "cpu_dda")
        self.assertEqual(event["plugin_status"], "fallback_missing")
        self.assertEqual(event["device"], "")
        self.assert_png_written(event)

    def test_a_file_that_is_no_plugin_falls_back_to_tier1(self):
        junk = os.path.join(self.tmp.name, "not-a-library" + EXT)
        Path(junk).write_bytes(b"this is not a shared library\n")
        code, event, out = run("--out", self.out, "--render-plugin", junk, "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(event["ok"])
        self.assertEqual(event["backend"], "cpu_dda")
        self.assertEqual(event["plugin_status"], "fallback_missing")
        self.assert_png_written(event)

    def test_a_wrong_abi_plugin_falls_back_to_tier1_and_says_so(self):
        self.assertTrue(
            BAD_ABI.exists(),
            f"the wrong-ABI plugin is not built: {BAD_ABI} (run make render-plugin-test)",
        )
        code, event, out = run("--out", self.out, "--render-plugin", str(BAD_ABI), "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(event["ok"])
        self.assertEqual(event["backend"], "cpu_dda")
        self.assertEqual(event["plugin_status"], "fallback_abi")
        self.assertEqual(event["device"], "")
        self.assert_png_written(event)

    def test_the_real_plugin_renders_or_falls_back_to_tier1_honestly(self):
        self.assertTrue(PLUGIN.exists(), f"the plugin is not built: {PLUGIN}")
        code, event, out = run("--out", self.out, "--render-plugin", str(PLUGIN), "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(event["ok"])
        self.assert_png_written(event)
        if event["backend"] == "vulkan":
            # A Vulkan device answered (Lavapipe in the render image).
            self.assertEqual(event["plugin_status"], "loaded")
            self.assertNotEqual(event["device"], "")
        else:
            # No Vulkan on this machine: the plugin loaded nothing, the CPU
            # renderer drew the frame, and the word says exactly that.
            self.assertEqual(event["backend"], "cpu_dda")
            self.assertEqual(event["plugin_status"], "fallback_no_vulkan")
            self.assertEqual(event["device"], "")

    # ── --require-gpu: a fallback is a failure instead ──────────────────────

    def test_require_gpu_refuses_a_missing_plugin(self):
        missing = os.path.join(self.tmp.name, "not-installed" + EXT)
        code, event, out = run(
            "--out", self.out, "--render-plugin", missing, "--require-gpu", "--json"
        )
        self.assertNotEqual(code, 0, out)
        self.assertFalse(event["ok"])
        self.assertEqual(event["status"], "failed")
        self.assertEqual(event["exit_code"], code)
        self.assertIn("--require-gpu", event["message"])
        self.assertEqual(event["plugin_status"], "fallback_missing")
        self.assertEqual(event["backend"], "cpu_dda")

    def test_require_gpu_refuses_a_wrong_abi_plugin(self):
        self.assertTrue(
            BAD_ABI.exists(),
            f"the wrong-ABI plugin is not built: {BAD_ABI} (run make render-plugin-test)",
        )
        code, event, out = run(
            "--out", self.out, "--render-plugin", str(BAD_ABI), "--require-gpu", "--json"
        )
        self.assertNotEqual(code, 0, out)
        self.assertFalse(event["ok"])
        self.assertIn("--require-gpu", event["message"])
        self.assertEqual(event["plugin_status"], "fallback_abi")

    def test_require_gpu_with_the_real_plugin_answers_for_this_host(self):
        self.assertTrue(PLUGIN.exists(), f"the plugin is not built: {PLUGIN}")
        code, event, out = run(
            "--out", self.out, "--render-plugin", str(PLUGIN), "--require-gpu", "--json"
        )
        if code == 0:
            # This host has a Vulkan device: the GPU claim is real.
            self.assertTrue(event["ok"], out)
            self.assertEqual(event["backend"], "vulkan")
            self.assertEqual(event["plugin_status"], "loaded")
            self.assertNotEqual(event["device"], "")
            self.assert_png_written(event)
        else:
            # No Vulkan here: the operator asked for a GPU render and got an
            # honest no, naming the flag and why.
            self.assertFalse(event["ok"], out)
            self.assertEqual(event["status"], "failed")
            self.assertIn("--require-gpu", event["message"])
            self.assertEqual(event["plugin_status"], "fallback_no_vulkan")
            self.assertEqual(event["backend"], "cpu_dda")

    # ── --assets-dir: a local directory, and no way out of it ───────────────

    def test_a_local_assets_directory_is_accepted(self):
        assets = Path(self.tmp.name) / "assets"
        assets.mkdir()
        block_png(assets / "1.png", 4, 4, (255, 0, 0))
        code, event, out = run("--out", self.out, "--assets-dir", str(assets), "--json")
        self.assertEqual(code, 0, out)
        self.assertTrue(event["ok"])
        self.assert_png_written(event)

    def test_a_local_assets_directory_is_accepted_with_the_plugin(self):
        self.assertTrue(PLUGIN.exists(), f"the plugin is not built: {PLUGIN}")
        assets = Path(self.tmp.name) / "assets"
        assets.mkdir()
        block_png(assets / "1.png", 4, 4, (255, 0, 0))
        code, event, out = run(
            "--out", self.out, "--assets-dir", str(assets),
            "--render-plugin", str(PLUGIN), "--json",
        )
        self.assertEqual(code, 0, out)
        self.assertTrue(event["ok"])
        self.assert_png_written(event)

    def test_an_assets_directory_that_walks_out_of_itself_is_refused(self):
        assets = Path(self.tmp.name) / "assets"
        assets.mkdir()
        walking = str(Path(self.tmp.name) / ".." / Path(self.tmp.name).name / "assets")
        code, event, out = run("--out", self.out, "--assets-dir", walking, "--json")
        self.assertEqual(code, 2, out)
        self.assertFalse(event["ok"])
        self.assertEqual(event["status"], "usage")
        self.assertIn("--assets-dir", event["message"])
        self.assertIn("..", event["message"])
        self.assertFalse(Path(self.out).exists(), "a refused command line renders nothing")

    def test_a_bare_parent_segment_is_refused_too(self):
        code, event, out = run("--out", self.out, "--assets-dir", "..", "--json")
        self.assertEqual(code, 2, out)
        self.assertIn("..", event["message"])
        self.assertFalse(Path(self.out).exists())

    def test_a_relative_parent_segment_inside_a_longer_path_is_refused(self):
        walking = str(Path(self.tmp.name) / "assets" / ".." / "assets")
        code, event, out = run("--out", self.out, "--assets-dir", walking, "--json")
        self.assertEqual(code, 2, out)
        self.assertIn("..", event["message"])
        self.assertFalse(Path(self.out).exists())


if __name__ == "__main__":
    unittest.main()

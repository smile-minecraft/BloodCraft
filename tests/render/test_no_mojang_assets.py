#!/usr/bin/env python3
"""The render tier ships no copyrighted Minecraft asset, and the slim image ships no renderer.

Two promises are checked where they can be broken:

  * Nothing in the repository or in the built artifacts is, or names, a
    Mojang asset. The plugin draws procedural textures (plugins/render has
    C and generated headers only) and the override path only ever reads a
    PNG the operator puts in their own directory.
  * The main binary is Tier 1: bloodcraft neither links libbloodcraft_render nor
    mentions it in its link table, and docker/Dockerfile (the slim image)
    carries no plugin and no Vulkan. Only Dockerfile.render does.

Run from the repository root: python3 tests/render/test_no_mojang_assets.py
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# What a Minecraft asset or asset pack looks like on disk.
ASSET_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".ogg", ".jar", ".mcmeta", ".nbt", ".mca", ".mcr",
}

# Markers packaging/check-artifacts.py refuses in shipped artifacts, repeated
# here so this test stands alone: the bytes that only an asset pack carries.
ASSET_MARKERS = (
    b"assets/minecraft",
    b"client.jar",
    b".minecraft/versions",
    b"textures/block/",
    b"textures/item/",
)

# Directories that are not part of the source tree being audited.
SKIP_DIRS = {".git", "build", "dist", ".blood", ".tmp", "node_modules", "__pycache__"}

# Built artifacts that ship, when the build has run.
BUILT_ARTIFACTS = (
    ROOT / "build" / "bin" / "bloodcraft",
    ROOT / "build" / "plugins" / "libbloodcraft_render.so",
    ROOT / "build" / "plugins" / "libbloodcraft_render.dylib",
    ROOT / "dist" / "bloodcraft",
    ROOT / "dist" / "plugins" / "libbloodcraft_render.so",
    ROOT / "dist" / "plugins" / "libbloodcraft_render.dylib",
)


def repository_files():
    for root, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.endswith(".dSYM")]
        for name in files:
            yield Path(root) / name


class NoMojangAssetCase(unittest.TestCase):
    def test_the_repository_carries_no_asset_file(self):
        found = [
            str(path.relative_to(ROOT))
            for path in repository_files()
            if path.suffix.lower() in ASSET_SUFFIXES
        ]
        self.assertEqual(found, [], f"asset files in the repository: {found}")

    def test_no_repository_path_names_a_mojang_asset(self):
        found = []
        for path in repository_files():
            relative = path.relative_to(ROOT).as_posix()
            for marker in ASSET_MARKERS:
                if marker.decode() in relative:
                    found.append(f"{relative} ({marker.decode()})")
        self.assertEqual(found, [], f"paths naming an asset: {found}")

    def test_the_render_plugin_draws_its_own_textures(self):
        # Procedural textures only: no image files beside the C and the
        # generated headers, so no asset can be hiding in the plugin.
        plugin_dir = ROOT / "plugins" / "render"
        self.assertTrue(plugin_dir.is_dir())
        stray = [
            str(path.relative_to(ROOT))
            for path in plugin_dir.rglob("*")
            if path.suffix.lower() in ASSET_SUFFIXES
        ]
        self.assertEqual(stray, [], f"images beside the plugin sources: {stray}")

    def test_the_built_artifacts_name_no_mojang_asset(self):
        checked = 0
        dist_dir = ROOT / "dist"
        wheels = sorted(dist_dir.glob("bloodcraft_sdk-*.whl")) if dist_dir.is_dir() else []
        for artifact in (*BUILT_ARTIFACTS, *wheels):
            if not artifact.is_file():
                continue
            checked += 1
            payload = artifact.read_bytes()
            for marker in ASSET_MARKERS:
                self.assertNotIn(
                    marker, payload,
                    f"{artifact.relative_to(ROOT)} mentions {marker.decode()!r}",
                )
        if checked == 0:
            self.skipTest("no built artifact to audit yet (run make build)")

    def test_the_main_binary_does_not_link_the_render_plugin(self):
        binary = ROOT / "build" / "bin" / "bloodcraft"
        if not binary.is_file():
            self.skipTest("bloodcraft is not built yet (run make build)")
        table = link_table(binary)
        if table is None:
            self.skipTest("no otool/ldd on this host to read the link table")
        self.assertNotIn(
            "libbloodcraft_render", table,
            f"bloodcraft links the render plugin: {table}",
        )
        # Static linking would leave the plugin's own symbols in the binary.
        # The loader half lives in libmcbot (it owns mcbot_render_plugin_load
        # and dlopen()s the path the operator named), so what must be absent
        # is the plugin's single export and the rasteriser behind it.
        symbols = defined_symbols(binary)
        if symbols is None:
            self.skipTest("no nm on this host to read the symbol table")
        leaked = sorted(symbols & PLUGIN_ONLY_SYMBOLS)
        self.assertEqual(leaked, [], f"bloodcraft statically links the plugin: {leaked}")

    def test_the_slim_image_carries_no_plugin_and_no_vulkan(self):
        slim = (ROOT / "docker" / "Dockerfile").read_text()
        lowered = slim.lower()
        for word in ("libbloodcraft_render", "vulkan", "lavapipe", "mesa", "plugins"):
            self.assertNotIn(word, lowered, f"the slim image mentions {word!r}")

    def test_the_render_image_carries_the_plugin_and_its_driver(self):
        render = (ROOT / "docker" / "Dockerfile.render").read_text()
        self.assertIn("dist/plugins/libbloodcraft_render.so", render)
        self.assertIn("mesa-vulkan-drivers", render)
        self.assertIn("BLOODCRAFT_REQUIRE_VULKAN=1", render)


# Exported by the plugin (plugins/render/), never by the main binary: the
# loader reaches them through dlsym() only.
PLUGIN_ONLY_SYMBOLS = {
    "mcbot_render_plugin_entry",
    "mcbot_render_greedy_mesh",
    "mcbot_render_block_rgb",
    "mcbot_render_texture_rgb",
    "mcbot_render_load_assets_dir",
}


def defined_symbols(binary):
    """The defined global symbols of a binary, or None when nm cannot say."""
    for command in (["nm", "-gU", str(binary)], ["nm", "-g", "--defined-only", str(binary)]):
        try:
            proc = subprocess.run(command, capture_output=True, text=True)
        except FileNotFoundError:
            continue
        if proc.returncode != 0:
            continue
        names = set()
        for line in proc.stdout.splitlines():
            parts = line.split()
            if parts:
                # Mach-O prefixes C symbols with an underscore.
                names.add(parts[-1].lstrip("_"))
        return names
    return None


def link_table(binary):
    """The shared libraries a binary links, or None when no tool can say."""
    for command in (["otool", "-L", str(binary)], ["ldd", str(binary)]):
        try:
            proc = subprocess.run(command, capture_output=True, text=True)
        except FileNotFoundError:
            continue
        if proc.returncode == 0:
            return proc.stdout
    return None


if __name__ == "__main__":
    unittest.main()

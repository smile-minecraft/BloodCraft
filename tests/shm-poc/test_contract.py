#!/usr/bin/env python3
"""Layout contract: the numbers the Python peer mirrors are the compiled ones.

This one needs no shared memory, so it runs anywhere the shared library builds.
It compares three sources for the same facts:

  1. tests/shm-poc/shm_client.py, the constants the Python peer uses;
  2. the compiled library, through ffi-thin's introspection functions (which
     return the values the C compiler checked with _Static_assert);
  3. the header text itself, so a macro that only exists in the header cannot
     silently disagree with the struct.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import shm_client as shm  # noqa: E402

DEFINE_PATTERN = re.compile(r"^#define\s+(MCBOT_SHM_[A-Z0-9_]+)\s+(\S+)\s*$", re.MULTILINE)


def header_defines() -> dict[str, int]:
    checkout = shm.find_checkout()
    text = (checkout / "ffi-thin" / "include" / "mcbot_shm.h").read_text(encoding="utf-8")
    defines: dict[str, int] = {}
    for name, value in DEFINE_PATTERN.findall(text):
        cleaned = value.rstrip("uUlL")
        try:
            defines[name] = int(cleaned, 0)
        except ValueError:
            continue
    return defines


def header_text() -> str:
    checkout = shm.find_checkout()
    return (checkout / "ffi-thin" / "include" / "mcbot_shm.h").read_text(encoding="utf-8")


class LayoutContract(unittest.TestCase):
    def setUp(self) -> None:
        self.library = shm.load_library()

    def test_the_compiled_build_agrees_with_the_python_mirror(self) -> None:
        self.assertEqual(self.library.mcbot_shm_magic(), shm.MAGIC)
        self.assertEqual(self.library.mcbot_shm_channel_abi_version(), shm.ABI_VERSION)
        self.assertEqual(self.library.mcbot_shm_header_bytes(), shm.HEADER_BYTES)
        self.assertEqual(self.library.mcbot_shm_channel_size(), shm.HEADER_BYTES)

    def test_every_field_offset_matches_the_compiled_build(self) -> None:
        for name, selector in shm.FIELD_SELECTORS.items():
            with self.subTest(field=name):
                self.assertEqual(self.library.mcbot_shm_offset(selector), shm.OFFSETS[name])
        self.assertEqual(self.library.mcbot_shm_offset(999), -1)

    def test_the_header_macros_match_the_python_mirror(self) -> None:
        defines = header_defines()
        self.assertEqual(defines["MCBOT_SHM_MAGIC"], shm.MAGIC)
        self.assertEqual(defines["MCBOT_SHM_ABI_VERSION"], shm.ABI_VERSION)
        self.assertEqual(defines["MCBOT_SHM_HEADER_BYTES"], shm.HEADER_BYTES)
        self.assertEqual(defines["MCBOT_SHM_MAX_SLOTS"], shm.MAX_SLOTS)
        self.assertEqual(defines["MCBOT_SHM_MAX_SEGMENT_BYTES"], shm.MAX_SEGMENT_BYTES)
        for name, offset in shm.OFFSETS.items():
            macro = "MCBOT_SHM_OFF_" + name.upper()
            with self.subTest(macro=macro):
                self.assertEqual(defines[macro], offset)

    def test_the_segment_geometry_is_the_one_python_computes(self) -> None:
        act_offset = (shm.HEADER_BYTES + shm.MAX_SLOTS * 8 + shm.LINE_BYTES - 1) // shm.LINE_BYTES * shm.LINE_BYTES
        self.assertEqual(act_offset + shm.MAX_SLOTS * 8, shm.MAX_SEGMENT_BYTES)
        self.assertEqual(shm.HEADER_BYTES % shm.LINE_BYTES, 0)
        # Every counter owns a full cache line, and the payload starts on one.
        counters = ["obs_head", "obs_tail", "act_head", "act_tail"]
        for index, name in enumerate(counters):
            self.assertEqual(shm.OFFSETS[name], shm.HEADER_BYTES - shm.LINE_BYTES * (len(counters) - index))

    def test_the_c_side_still_proves_the_layout_with_static_asserts(self) -> None:
        text = header_text()
        self.assertIn("_Static_assert(sizeof(struct mcbot_shm_channel) == MCBOT_SHM_HEADER_BYTES", text)
        self.assertIn("_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2", text)
        for name in shm.OFFSETS:
            with self.subTest(field=name):
                self.assertIn(f"offsetof(struct mcbot_shm_channel, {name}) == MCBOT_SHM_OFF_{name.upper()}", text)

    def test_every_symbol_the_python_peer_binds_exists(self) -> None:
        for name in (
            "mcbot_shm_create",
            "mcbot_shm_open",
            "mcbot_shm_destroy",
            "mcbot_shm_unlink",
            "mcbot_shm_last_error",
            "mcbot_shm_push",
            "mcbot_shm_pop",
            "mcbot_shm_reserve",
            "mcbot_shm_commit",
            "mcbot_shm_next",
            "mcbot_shm_consume",
            "mcbot_shm_ready",
            "mcbot_shm_wait",
            "mcbot_shm_capacity",
            "mcbot_shm_live_channels",
            "mcbot_shm_status",
            "mcbot_shm_base_address",
        ):
            with self.subTest(symbol=name):
                self.assertTrue(hasattr(self.library, name), name)


if __name__ == "__main__":
    unittest.main()

"""Verify that the Python SDK stays in step with ffi-thin's C headers."""

from __future__ import annotations

import pathlib
import unittest

from bloodcraft_sdk import (
    ABI_HEADER_NAME,
    ABI_VERSION,
    SHM_ABI_HEADER_NAME,
    SHM_ABI_VERSION,
    SHM_MAX_SLOTS,
    find_checkout,
    read_macro,
    token_from_name,
)

CHECKOUT = find_checkout()
INCLUDE = CHECKOUT / "ffi-thin" / "include"


class HeaderContractTests(unittest.TestCase):
    def test_abi_version_matches_the_header(self) -> None:
        header = INCLUDE / ABI_HEADER_NAME
        self.assertTrue(header.is_file(), f"{header} is missing")
        self.assertEqual(read_macro(header, "MCBOT_ABI_VERSION"), ABI_VERSION)

    def test_shm_abi_version_matches_the_header(self) -> None:
        header = INCLUDE / SHM_ABI_HEADER_NAME
        self.assertTrue(header.is_file(), f"{header} is missing")
        self.assertEqual(read_macro(header, "MCBOT_SHM_ABI_VERSION"), SHM_ABI_VERSION)

    def test_ring_limit_matches_the_header(self) -> None:
        header = INCLUDE / SHM_ABI_HEADER_NAME
        self.assertEqual(read_macro(header, "MCBOT_SHM_MAX_SLOTS"), SHM_MAX_SLOTS)

    def test_reading_a_missing_macro_is_an_error(self) -> None:
        with self.assertRaises(KeyError):
            read_macro(INCLUDE / ABI_HEADER_NAME, "MCBOT_NOT_A_MACRO")

    def test_the_checkout_holds_the_headers_the_sdk_mirrors(self) -> None:
        names = {path.name for path in INCLUDE.glob("*.h")}
        self.assertIn(ABI_HEADER_NAME, names)
        self.assertIn(SHM_ABI_HEADER_NAME, names)

    def test_the_sdk_imports_only_the_standard_library(self) -> None:
        source = (pathlib.Path(__file__).resolve().parents[1] / "src" / "bloodcraft_sdk" / "__init__.py").read_text(
            encoding="utf-8"
        )
        imported = {
            line.split()[1].split(".")[0]
            for line in source.splitlines()
            if line.startswith("import ") or line.startswith("from ")
        }
        self.assertTrue(imported <= {"__future__", "pathlib", "re"}, sorted(imported))

    def test_token_from_name_matches_fnv1a_64(self) -> None:
        self.assertEqual(token_from_name(""), 14695981039346656037)
        self.assertEqual(token_from_name("live-bot"), token_from_name("live-bot"))
        self.assertNotEqual(token_from_name("live-bot-a"), token_from_name("live-bot-b"))
        self.assertTrue(0 <= token_from_name("live-bot") < (1 << 64))


if __name__ == "__main__":
    unittest.main()

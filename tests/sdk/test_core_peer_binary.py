"""The end-to-end tests drive the built bloodcraft binary, not a Python peer.

These assertions pin the process under test: start_core_peer() must spawn
build/bin/bloodcraft with its shm-core subcommand, so nothing in tests/sdk
can silently fall back to interpreting the Python reference core.
"""

from __future__ import annotations

import os
import pathlib
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import support

MACHO_AND_ELF_MAGIC = (
    b"\x7fELF",
    b"\xcf\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xca\xfe\xba\xbe",
)


class CorePeerBinaryTests(unittest.TestCase):
    def test_command_line_targets_the_built_bloodcraft_binary(self) -> None:
        command = support.core_peer_command(4242, mode="live", ticks=5, seed=3)
        self.assertEqual(command[0], str(support.BLOODCRAFT))
        self.assertEqual(command[0], str(support.ROOT / "build" / "bin" / "bloodcraft"))
        self.assertEqual(command[1], "shm-core")
        self.assertEqual(pathlib.Path(command[0]).resolve(), support.BLOODCRAFT.resolve())
        self.assertTrue(support.BLOODCRAFT.is_file(), f"{support.BLOODCRAFT} was not built")
        self.assertTrue(os.access(support.BLOODCRAFT, os.X_OK), f"{support.BLOODCRAFT} is not executable")
        self.assertNotIn("python", pathlib.Path(command[0]).name.lower())
        self.assertNotIn(str(support.CORE_REFERENCE), command)
        self.assertTrue(
            support.BLOODCRAFT.read_bytes()[:4] in MACHO_AND_ELF_MAGIC,
            f"{support.BLOODCRAFT} is not a native executable",
        )
        joined = " ".join(command)
        for expected in ("--token 4242", "--mode live", "--ticks 5", "--seed 3"):
            self.assertIn(expected, joined)

    def test_assert_bloodcraft_binary_refuses_another_executable(self) -> None:
        with self.assertRaises(AssertionError):
            support.assert_bloodcraft_binary([sys.executable, "shm-core"])
        with self.assertRaises(AssertionError):
            support.assert_bloodcraft_binary(["python3", str(support.CORE_REFERENCE)])
        support.assert_bloodcraft_binary(support.core_peer_command(1, mode="train", ticks=1))

    @support.requires_shm
    def test_start_core_peer_spawns_the_bloodcraft_binary(self) -> None:
        from bloodcraft_sdk.library import load_library

        library = load_library()
        token = support.fresh_token(library)
        process = support.start_core_peer(
            token, mode="train", ticks=1, timeout_ms=300, start_delay_ms=0, final_grace_ms=10
        )
        try:
            self.assertEqual(pathlib.Path(process.args[0]).resolve(), support.BLOODCRAFT.resolve())
            self.assertEqual(process.args[1], "shm-core")
            self.assertEqual(process.args[2], "--token")
            self.assertEqual(process.args[3], str(token))
            self.assertNotIn("core_peer.py", " ".join(process.args))
            self.assertNotIn("python", pathlib.Path(process.args[0]).name.lower())
        finally:
            summary = support.finish_core_peer(process)

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["mode"], "train")
        self.assertEqual(summary["ticks"], 1)
        self.assertEqual(summary["answered"], 0)
        self.assertEqual(summary["safe_default"], 1)
        self.assertEqual(summary["heartbeat_failed"], 0)
        self.assertEqual(summary["obs_full"], 0)
        self.assertIsNone(summary["latency_us"])
        self.assertEqual(len(summary["actions_sha256"]), 64)
        self.assertEqual(len(summary["obs_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()

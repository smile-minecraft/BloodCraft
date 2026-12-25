"""bloodcraft's built shm-core driver publishes the reference observation words.

tests/sdk/core_peer.py is now only a Python reference for the expected
observation content. The process under test is the built bloodcraft binary
(build/bin/bloodcraft shm-core), which drives the real mc_core shared-memory path.
This module checks word for word that the observation it publishes matches
core_peer.build_observation(seed, seq, 0), that seq and the monotonic tick are
stamped the same way, that the final dead observation is published, and that
the summary digests are taken over exactly those words.
"""

from __future__ import annotations

import hashlib
import pathlib
import struct
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import numpy as np

import core_peer
import support
from bloodcraft_sdk import abi, zerocopy
from bloodcraft_sdk.channel import ShmChannel
from bloodcraft_sdk.library import load_library

MASK64 = abi.UINT64_MASK
STAMPED_WORDS = (abi.OBS_WORD_SEQ, abi.OBS_WORD_TICK_MS)


def le_words(words) -> bytes:
    return b"".join(struct.pack("<Q", int(word) & MASK64) for word in words)


@support.requires_shm
class CoreObservationParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def _run_parity(self, *, seed: int, ticks: int) -> dict:
        token = support.fresh_token(self.library)
        process = support.start_core_peer(
            token,
            mode="train",
            ticks=ticks,
            seed=seed,
            timeout_ms=5000,
            start_delay_ms=300,
            final_grace_ms=300,
            obs_slots=4,
            act_slots=4,
        )
        channel = ShmChannel.attach(token, timeout_ms=5000, library=self.library)
        action_payload = bytearray()
        tick_ms = []
        try:
            for seq in range(1, ticks + 1):
                self.assertTrue(
                    channel.wait_ready(abi.RING_OBS, 5000), f"observation {seq} never arrived"
                )
                address = channel.consume_address(abi.RING_OBS)
                self.assertNotEqual(address, 0, f"observation {seq} has no consumable slot")
                words = [int(word) & MASK64 for word in zerocopy.observation_view(address)]
                self.assertEqual(len(words), abi.OBS_WORDS)
                self.assertEqual(words[abi.OBS_WORD_SEQ], seq)
                self.assertGreater(words[abi.OBS_WORD_TICK_MS], 0)
                if tick_ms:
                    self.assertGreaterEqual(
                        words[abi.OBS_WORD_TICK_MS],
                        tick_ms[-1],
                        "tick_ms must be stamped monotonically",
                    )
                tick_ms.append(words[abi.OBS_WORD_TICK_MS])

                reference = core_peer.build_observation(seed, seq, 0)
                self.assertEqual(len(reference), abi.OBS_WORDS)
                for index, expected in enumerate(reference):
                    if index in STAMPED_WORDS:
                        continue
                    self.assertEqual(
                        words[index],
                        expected & MASK64,
                        f"seed {seed} seq {seq} word {index} drifted from the reference",
                    )
                channel.release(abi.RING_OBS)

                action = [0] * abi.ACT_WORDS
                action[abi.ACT_WORD_SEQ] = seq
                for index in range(2, 14):
                    action[index] = (seed * 1_000_003 + seq * 97 + index) & MASK64
                channel.reserve(abi.RING_ACT, timeout_ms=2000)
                for index, value in enumerate(action):
                    channel.put_word(abi.RING_ACT, index, value)
                channel.commit(abi.RING_ACT)
                action_payload += le_words(action[0:1] + action[2:14])

            self.assertTrue(
                channel.wait_ready(abi.RING_OBS, 5000), "final observation never arrived"
            )
            address = channel.consume_address(abi.RING_OBS)
            self.assertNotEqual(address, 0, "final observation has no consumable slot")
            final_words = [int(word) & MASK64 for word in zerocopy.observation_view(address)]
            channel.release(abi.RING_OBS)
        finally:
            channel.close()

        summary = support.finish_core_peer(process)

        self.assertTrue(summary["ok"])
        self.assertEqual(summary["mode"], "train")
        self.assertEqual(summary["ticks"], ticks)
        self.assertEqual(summary["answered"], ticks)
        self.assertEqual(summary["safe_default"], 0)
        self.assertEqual(summary["stale"], 0)
        self.assertEqual(summary["heartbeat_failed"], 0)
        self.assertEqual(summary["obs_full"], 0)
        self.assertIsNone(summary["latency_us"], "train mode reports no latency summary")

        final_reference = core_peer.build_observation(seed, ticks + 1, 0, final=True)
        self.assertEqual(final_words[abi.OBS_WORD_SEQ], ticks + 1)
        self.assertEqual(final_words[abi.OBS_WORD_OWN_FLAGS], abi.OWN_DEAD)
        self.assertEqual(final_words[abi.OBS_WORD_GOAL_DIMS], abi.OBS_EMBEDDING_DIMS)
        for index, expected in enumerate(final_reference):
            if index == abi.OBS_WORD_TICK_MS:
                continue
            self.assertEqual(
                final_words[index],
                expected & MASK64,
                f"seed {seed} final word {index} drifted from the reference",
            )

        self.assertEqual(summary["actions_sha256"], hashlib.sha256(bytes(action_payload)).hexdigest())
        observation_payload = b"".join(
            le_words(core_peer.build_observation(seed, seq, 0)[: abi.OBS_WORD_RESERVED])
            for seq in range(1, ticks + 1)
        )
        self.assertEqual(summary["obs_sha256"], hashlib.sha256(observation_payload).hexdigest())
        return summary

    def test_published_observation_matches_the_reference_words(self) -> None:
        self._run_parity(seed=11, ticks=4)

    def test_published_observation_matches_for_a_wide_seed(self) -> None:
        self._run_parity(seed=0x1234_5678_9A, ticks=3)


if __name__ == "__main__":
    unittest.main()

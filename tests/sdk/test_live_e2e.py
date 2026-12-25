"""End-to-end tests for the live (20 Hz, deadline-bound) mode."""

from __future__ import annotations

import pathlib
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import support
from bloodcraft_sdk.channel import ShmChannel
from bloodcraft_sdk.env import LIVE, BloodCraftEnv
from bloodcraft_sdk.library import load_library


@support.requires_shm
class LiveModeEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def test_live_policy_answers_every_20hz_tick(self) -> None:
        # Enough ticks that p95 is a percentile, not the sample maximum.
        ticks = 40
        hz = 20
        token = support.fresh_token(self.library)
        process = support.start_core_peer(
            token,
            mode="live",
            ticks=ticks,
            hz=hz,
            timeout_ms=40,
            seed=3,
            start_delay_ms=400,
            final_grace_ms=20,
            obs_slots=16,
            act_slots=16,
        )
        env = BloodCraftEnv(token, mode=LIVE, obs_timeout_ms=2000, act_timeout_ms=100)
        seqs: list[int] = []
        steps = 0
        terminated = False
        dropped_total = 0
        try:
            obs, info = env.reset(seed=7)
            seqs.append(info["seq"])
            while True:
                action = support.deterministic_action(steps, 7, obs)
                obs, reward, terminated, truncated, info = env.step(action)
                steps += 1
                seqs.append(info["seq"])
                dropped_total += int(info["dropped"])
                if terminated:
                    break
                if steps > ticks + 2:
                    self.fail("live episode did not terminate after the core stopped")
            summary = support.finish_core_peer(process, timeout=30)
            control = env.control_snapshot()
        finally:
            env.close()
            if process.poll() is None:
                process.kill()
                process.communicate()

        self.assertEqual(steps, ticks)
        self.assertEqual(seqs, list(range(1, ticks + 2)))
        self.assertTrue(terminated)
        self.assertEqual(summary["answered"], ticks)
        self.assertEqual(summary["safe_default"], 0)
        self.assertEqual(summary["stale"], 0)
        self.assertEqual(summary["heartbeat_failed"], 0)
        self.assertEqual(control["policy_count"], ticks)
        self.assertEqual(control["default_count"], 0)
        self.assertEqual(control["stale_count"], 0)
        self.assertEqual(control["heartbeat"], ticks)
        self.assertEqual(control["policy_seq"], ticks)
        self.assertGreater(control["heartbeat_ms"], 0)
        # mc_core.record_policy stamps policy_ms with this tick's heartbeat time.
        self.assertEqual(control["policy_ms"], control["heartbeat_ms"])
        self.assertEqual(dropped_total, 0)

        # The core paced the episode at 20 Hz (50 ms per tick).
        self.assertGreaterEqual(summary["elapsed_ms"], ticks * 50 * 0.8)
        latency = summary["latency_us"]
        self.assertIsNotNone(latency)
        self.assertEqual(latency["count"], ticks)
        self.assertGreater(latency["p95"], 0.0)
        self.assertLess(latency["p95"], 1000.0, f"20 Hz round-trip p95 {latency['p95']} us")

    def test_core_keeps_heartbeat_and_applies_safe_default_when_policy_is_silent(self) -> None:
        ticks = 5
        token = support.fresh_token(self.library)
        process = support.start_core_peer(
            token,
            mode="live",
            ticks=ticks,
            hz=20,
            timeout_ms=15,
            seed=4,
            start_delay_ms=100,
            final_grace_ms=20,
            obs_slots=8,
            act_slots=8,
        )
        passive = ShmChannel.attach(token, timeout_ms=5000, library=self.library)
        try:
            summary = support.finish_core_peer(process, timeout=30)
            control = passive.control_snapshot()
        finally:
            passive.close()
            if process.poll() is None:
                process.kill()
                process.communicate()

        self.assertEqual(summary["answered"], 0)
        self.assertEqual(summary["safe_default"], ticks)
        self.assertEqual(summary["heartbeat_failed"], 0)
        self.assertEqual(summary["obs_full"], 0)
        self.assertEqual(control["heartbeat"], ticks)
        self.assertEqual(control["default_count"], ticks)
        self.assertEqual(control["policy_count"], 0)
        self.assertEqual(control["policy_ms"], 0)
        self.assertGreater(control["heartbeat_ms"], 0)
        self.assertEqual(control["stale_count"], 0)
        # Even with every action timing out, the core kept ticking at 20 Hz.
        self.assertGreaterEqual(summary["elapsed_ms"], ticks * 50 * 0.8)

    def test_core_keeps_ticking_when_the_observation_ring_is_full(self) -> None:
        ticks = 2
        token = support.fresh_token(self.library)
        process = support.start_core_peer(
            token,
            mode="live",
            ticks=ticks,
            hz=20,
            timeout_ms=15,
            seed=5,
            start_delay_ms=100,
            final_grace_ms=20,
            obs_slots=1,
            act_slots=1,
        )
        passive = ShmChannel.attach(token, timeout_ms=5000, library=self.library)
        try:
            summary = support.finish_core_peer(process, timeout=30)
            control = passive.control_snapshot()
        finally:
            passive.close()
            if process.poll() is None:
                process.kill()
                process.communicate()

        # core_tick: the second tick found the one-slot obs ring full, waited
        # for its answer until the deadline, then recorded the safe default.
        self.assertEqual(summary["answered"], 0)
        self.assertEqual(summary["safe_default"], ticks)
        self.assertEqual(summary["obs_full"], 1)
        self.assertEqual(summary["heartbeat_failed"], 0)
        self.assertEqual(control["heartbeat"], ticks)
        self.assertEqual(control["default_count"], ticks)
        self.assertEqual(control["policy_count"], 0)
        self.assertEqual(control["stale_count"], 0)


if __name__ == "__main__":
    unittest.main()

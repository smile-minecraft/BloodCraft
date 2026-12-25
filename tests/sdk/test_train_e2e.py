"""End-to-end tests for the super-realtime deterministic training mode."""

from __future__ import annotations

import hashlib
import pathlib
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import numpy as np

import core_peer
import support
from bloodcraft_sdk import abi, zerocopy
from bloodcraft_sdk.action import Action
from bloodcraft_sdk.channel import ShmChannel
from bloodcraft_sdk.env import TRAIN, BloodCraftEnv, ShmProtocolError
from bloodcraft_sdk.library import load_library


def action_digest_words(action: dict, seq: int) -> bytes:
    """The deterministic part of an action frame (everything except tick_ms)."""
    words = Action.from_space_action(action, seq=seq, tick_ms=0).to_words()
    return b"".join(
        int(words[word]).to_bytes(8, "little")
        for word in (0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13)
    )


@support.requires_shm
class TrainModeEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def _run_episode(self, *, ticks: int, seed: int, policy_seed: int) -> dict:
        token = support.fresh_token(self.library)
        process = support.start_core_peer(
            token,
            mode="train",
            ticks=ticks,
            timeout_ms=10000,
            seed=seed,
            start_delay_ms=300,
            final_grace_ms=50,
            obs_slots=16,
            act_slots=16,
        )
        env = BloodCraftEnv(token, mode=TRAIN, obs_timeout_ms=10000, act_timeout_ms=10000)
        action_hasher = hashlib.sha256()
        observation_hasher = hashlib.sha256()
        seqs: list[int] = []
        rewards: list[float] = []
        steps = 0
        terminated = False
        truncated = False
        info: dict = {}
        try:
            obs, info = env.reset(seed=policy_seed)
            seqs.append(info["seq"])
            observation_hasher.update(np.ascontiguousarray(obs).tobytes())
            while True:
                action = support.deterministic_action(steps, policy_seed, obs)
                action_hasher.update(action_digest_words(action, info["seq"]))
                obs, reward, terminated, truncated, info = env.step(action)
                steps += 1
                seqs.append(info["seq"])
                rewards.append(reward)
                observation_hasher.update(np.ascontiguousarray(obs).tobytes())
                if terminated or truncated:
                    break
                if steps > ticks + 5:
                    self.fail("episode did not terminate after the core stopped")
            summary = support.finish_core_peer(process)
            control = env.control_snapshot()
        finally:
            env.close()
            if process.poll() is None:
                process.kill()
                process.communicate()
        return {
            "summary": summary,
            "control": control,
            "seqs": seqs,
            "rewards": rewards,
            "steps": steps,
            "terminated": terminated,
            "truncated": truncated,
            "actions_sha256": action_hasher.hexdigest(),
            "observations_sha256": observation_hasher.hexdigest(),
        }

    def test_train_mode_runs_all_ticks_back_to_back(self) -> None:
        ticks = 80
        result = self._run_episode(ticks=ticks, seed=11, policy_seed=5)
        summary = result["summary"]
        control = result["control"]
        self.assertEqual(result["steps"], ticks)
        self.assertEqual(result["seqs"], list(range(1, ticks + 2)))
        self.assertTrue(result["terminated"])
        self.assertFalse(result["truncated"])
        self.assertEqual(len(result["rewards"]), ticks)

        self.assertEqual(summary["answered"], ticks)
        self.assertEqual(summary["safe_default"], 0)
        self.assertEqual(summary["stale"], 0)
        self.assertEqual(summary["heartbeat_failed"], 0)
        self.assertEqual(summary["obs_full"], 0)
        self.assertEqual(summary["actions_sha256"], result["actions_sha256"])
        self.assertEqual(control["policy_count"], ticks)
        self.assertEqual(control["default_count"], 0)
        self.assertEqual(control["stale_count"], 0)
        self.assertEqual(control["heartbeat"], ticks)
        self.assertEqual(control["policy_seq"], ticks)

        # Super-realtime: spec 5.2 requires more than 1,000 TPS.
        self.assertGreater(summary["ticks_per_s"], 1000.0)
        self.assertLess(summary["elapsed_ms"], ticks * 50.0)

    def test_train_mode_is_deterministic_across_runs(self) -> None:
        ticks = 40
        first = self._run_episode(ticks=ticks, seed=23, policy_seed=9)
        second = self._run_episode(ticks=ticks, seed=23, policy_seed=9)
        self.assertEqual(first["actions_sha256"], second["actions_sha256"])
        self.assertEqual(first["observations_sha256"], second["observations_sha256"])
        self.assertEqual(first["seqs"], second["seqs"])
        self.assertEqual(first["rewards"], second["rewards"])

        other = self._run_episode(ticks=ticks, seed=24, policy_seed=9)
        self.assertNotEqual(first["actions_sha256"], other["actions_sha256"])
        self.assertNotEqual(first["observations_sha256"], other["observations_sha256"])


@support.requires_shm
class TrainOrderingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def test_train_mode_rejects_a_sequence_gap(self) -> None:
        token = support.fresh_token(self.library)
        creator = ShmChannel.create(token, 4, 4, library=self.library)
        peer = ShmChannel.attach(token, timeout_ms=5000, library=self.library)
        env = BloodCraftEnv(channel=peer, mode=TRAIN, obs_timeout_ms=2000, act_timeout_ms=2000)
        try:
            self._publish(creator, core_peer.build_observation(1, 1, 10))
            _, info = env.reset()
            self.assertEqual(info["seq"], 1)

            self._publish(creator, core_peer.build_observation(1, 3, 20))
            with self.assertRaises(ShmProtocolError):
                env.step(support.deterministic_action(0))
        finally:
            env.close()
            creator.close()

    @staticmethod
    def _publish(channel: ShmChannel, words: list[int]) -> None:
        address = channel.reserve(abi.RING_OBS)
        view = zerocopy.observation_view(address)
        view[:] = np.asarray(words, dtype=np.uint64)
        channel.commit(abi.RING_OBS)


if __name__ == "__main__":
    unittest.main()

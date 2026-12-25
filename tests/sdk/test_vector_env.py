"""End-to-end tests for BloodCraftVectorEnv against real shared-memory cores.

Two independent core processes (one token each) back two BloodCraftEnv peers inside
one synchronous gymnasium 1.x VectorEnv. The tests exercise construction,
reset, step and close, the batched spaces, the batched info dict, NEXT_STEP
autoreset after a truncation, and constructor cleanup when a later factory
fails.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import numpy as np
from gymnasium.vector import AutoresetMode, VectorEnv
from gymnasium.vector.utils import batch_space

import support
from bloodcraft_sdk import abi
from bloodcraft_sdk.channel import ShmChannel
from bloodcraft_sdk.env import (
    FEATURE_DIM,
    LIVE,
    TRAIN,
    BloodCraftEnv,
    BloodCraftVectorEnv,
    make_action_space,
    make_observation_space,
)
from bloodcraft_sdk.library import load_library


def _stop(processes) -> None:
    for process in processes:
        if process.poll() is None:
            process.kill()
            process.communicate()


@support.requires_shm
class VectorEnvEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def _start_cores(self, count: int, *, mode: str = "live", **options):
        tokens = [support.fresh_token(self.library) for _ in range(count)]
        processes = [
            support.start_core_peer(token, mode=mode, **options) for token in tokens
        ]
        return tokens, processes

    def test_vector_env_batches_two_live_environments(self) -> None:
        ticks = 10
        tokens, processes = self._start_cores(
            2,
            mode="live",
            ticks=ticks,
            hz=20,
            timeout_ms=40,
            seed=3,
            start_delay_ms=250,
            final_grace_ms=10,
            obs_slots=16,
            act_slots=16,
        )
        envs = [
            BloodCraftEnv(token, mode=LIVE, obs_timeout_ms=2000, act_timeout_ms=100)
            for token in tokens
        ]
        vector = BloodCraftVectorEnv([lambda env=env: env for env in envs])
        try:
            self.assertIsInstance(vector, VectorEnv)
            self.assertEqual(vector.num_envs, 2)
            self.assertEqual(vector.metadata["autoreset_mode"], AutoresetMode.NEXT_STEP)
            self.assertEqual(vector.single_observation_space, make_observation_space())
            self.assertEqual(
                vector.observation_space, batch_space(make_observation_space(), 2)
            )
            self.assertEqual(vector.observation_space.shape, (2, FEATURE_DIM))
            self.assertEqual(vector.single_action_space, make_action_space())
            self.assertEqual(vector.action_space, batch_space(make_action_space(), 2))
            self.assertEqual(vector.action_space["move"].shape, (2, 2))
            self.assertEqual(vector.action_space["buttons"].shape, (2, abi.NUM_BUTTONS))
            self.assertEqual(vector.action_space["action_code"].shape, (2,))

            observations, infos = vector.reset(seed=7)
            self.assertEqual(observations.shape, (2, FEATURE_DIM))
            self.assertEqual(observations.dtype, np.float32)
            self.assertIsInstance(infos, dict)
            self.assertEqual(infos["seq"].tolist(), [1, 1])
            self.assertEqual(infos["_seq"].tolist(), [True, True])
            self.assertEqual(infos["mode"].tolist(), ["live", "live"])
            self.assertEqual(infos["dead"].tolist(), [False, False])
            self.assertNotIn("final_observation", infos)
            self.assertNotIn("final_obs", infos)

            for _ in range(3):
                actions = vector.action_space.sample()
                observations, rewards, terminations, truncations, infos = vector.step(
                    actions
                )
                self.assertEqual(observations.shape, (2, FEATURE_DIM))
                self.assertEqual(observations.dtype, np.float32)
                self.assertEqual(rewards.shape, (2,))
                self.assertEqual(terminations.shape, (2,))
                self.assertEqual(truncations.shape, (2,))
                self.assertFalse(bool(np.any(terminations)))
                self.assertFalse(bool(np.any(truncations)))
                self.assertIsInstance(infos, dict)
                self.assertEqual(infos["_seq"].tolist(), [True, True])
                self.assertEqual(infos["seq"].shape, (2,))
                self.assertEqual(infos["action_seq"].shape, (2,))
                self.assertTrue(
                    bool(
                        np.all(
                            np.asarray(infos["action_seq"]) < np.asarray(infos["seq"])
                        )
                    )
                )
                self.assertEqual(infos["dead"].tolist(), [False, False])
            last_seq = int(infos["seq"][0])
            self.assertGreater(last_seq, 1)

            # The core answered every action the policy sent before close.
            for env in envs:
                self.assertIsNotNone(env.channel)
            summaries = []
            vector.close()
            self.assertTrue(vector.closed)
            self.assertEqual(vector.envs, [])
            vector.close()  # idempotent through the base closed flag
            self.assertTrue(vector.closed)
            for env in envs:
                self.assertIsNone(env.channel, "close() must release every sub-env")
            for process in processes:
                summaries.append(support.finish_core_peer(process, timeout=30))
            for summary in summaries:
                self.assertEqual(summary["heartbeat_failed"], 0)
                self.assertEqual(
                    summary["answered"] + summary["safe_default"], ticks
                )
        finally:
            if not vector.closed:
                vector.close()
            _stop(processes)

    def test_vector_env_autoresets_after_truncation_on_the_next_step(self) -> None:
        tokens, processes = self._start_cores(
            2,
            mode="live",
            ticks=5,
            hz=20,
            timeout_ms=40,
            seed=4,
            start_delay_ms=250,
            final_grace_ms=10,
            obs_slots=16,
            act_slots=16,
        )
        envs = [
            BloodCraftEnv(
                token,
                mode=LIVE,
                obs_timeout_ms=2000,
                act_timeout_ms=100,
                max_steps=2,
            )
            for token in tokens
        ]
        vector = BloodCraftVectorEnv([lambda env=env: env for env in envs])
        try:
            vector.reset(seed=11)
            # Steps 1 and 2: step 2 reaches max_steps -> truncated True.
            vector.step(vector.action_space.sample())
            obs, rewards, terminations, truncations, infos = vector.step(
                vector.action_space.sample()
            )
            self.assertEqual(truncations.tolist(), [True, True])
            self.assertEqual(terminations.tolist(), [False, False])
            previous_seq = int(infos["seq"][0])

            # NEXT_STEP: the *next* step resets the truncated envs first and
            # returns their reset observations with reward 0 and both flags
            # False. Its info is the reset info (no action_seq key).
            obs, rewards, terminations, truncations, infos = vector.step(
                vector.action_space.sample()
            )
            self.assertEqual(rewards.tolist(), [0.0, 0.0])
            self.assertEqual(terminations.tolist(), [False, False])
            self.assertEqual(truncations.tolist(), [False, False])
            self.assertEqual(obs.shape, (2, FEATURE_DIM))
            self.assertNotIn("action_seq", infos)
            self.assertIn("dropped", infos)
            self.assertEqual(infos["_seq"].tolist(), [True, True])
            self.assertTrue(bool(np.all(np.asarray(infos["seq"]) > previous_seq)))

            # Resume normal stepping until the dead observation terminates.
            terminated = False
            for _ in range(4):
                obs, rewards, terminations, truncations, infos = vector.step(
                    vector.action_space.sample()
                )
                self.assertEqual(rewards.shape, (2,))
                if bool(np.all(terminations)):
                    terminated = True
                    break
            self.assertTrue(terminated, "the dead observation never terminated the envs")
            vector.close()
            self.assertTrue(vector.closed)
            summaries = [
                support.finish_core_peer(process, timeout=30) for process in processes
            ]
            for summary in summaries:
                self.assertEqual(summary["heartbeat_failed"], 0)
                self.assertEqual(summary["answered"] + summary["safe_default"], 5)
        finally:
            if not vector.closed:
                vector.close()
            _stop(processes)


@support.requires_shm
class VectorEnvConstructionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def _attached_env(self):
        token = support.fresh_token(self.library)
        creator = ShmChannel.create(token, 4, 4, library=self.library)
        peer = ShmChannel.attach(token, timeout_ms=5000, library=self.library)
        env = BloodCraftEnv(channel=peer, mode=TRAIN)
        return creator, peer, env

    def test_constructor_closes_built_envs_when_a_later_factory_raises(self) -> None:
        creator, peer, env = self._attached_env()
        try:
            def boom():
                raise RuntimeError("factory failed")

            with self.assertRaises(RuntimeError):
                BloodCraftVectorEnv([lambda: env, boom])
            self.assertIsNone(env.channel, "already-built env must be closed on failure")
            self.assertEqual(peer.handle, 0)
        finally:
            creator.close()

    def test_constructor_closes_built_envs_when_a_later_factory_returns_wrong_type(self) -> None:
        creator, peer, env = self._attached_env()
        try:
            with self.assertRaises(TypeError):
                BloodCraftVectorEnv([lambda: env, lambda: object()])
            self.assertIsNone(env.channel, "already-built env must be closed on failure")
            self.assertEqual(peer.handle, 0)
        finally:
            creator.close()

    def test_constructor_rejects_an_empty_factory_list(self) -> None:
        with self.assertRaises(ValueError):
            BloodCraftVectorEnv([])


if __name__ == "__main__":
    unittest.main()
"""Unit tests for the frame decoder, action encoding and gymnasium spaces."""

from __future__ import annotations

import pathlib
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import numpy as np
import torch

import support
from bloodcraft_sdk import abi
from bloodcraft_sdk.action import Action, LOOK_LIMIT_MILLI
from bloodcraft_sdk.env import (
    FEATURE_DIM,
    LIVE,
    TRAIN,
    BloodCraftEnv,
    default_action,
    make_action_space,
    make_observation_space,
)
from bloodcraft_sdk.observation import (
    CLUSTER_FEATURE_DIMS,
    CLUSTER_OFFSET,
    COUNT_OFFSET,
    DIMENSION_OFFSET,
    ENTITY_FEATURE_DIMS,
    ENTITY_OFFSET,
    GOAL_OFFSET,
    OWN_FLAGS_OFFSET,
    OWN_OFFSET,
    ObservationView,
)


def synthetic_frame(seq: int = 5) -> np.ndarray:
    words = np.zeros(abi.OBS_WORDS, dtype=np.uint64)

    def put(field: str, value: int) -> None:
        words[abi.OBS_FIELDS[field]] = np.uint64(value & abi.UINT64_MASK)

    put("seq", seq)
    put("tick_ms", 1000 + seq)
    put("pos_x", -12500)
    put("pos_y", 64000)
    put("pos_z", 33000)
    put("yaw_milli", 90000)
    put("pitch_milli", -30000)
    put("vel_x", 500)
    put("vel_y", 0)
    put("vel_z", -250)
    put("health_milli", 19500)
    put("hunger_milli", 17000)
    put("own_flags", abi.OWN_ON_GROUND | abi.OWN_SPRINTING)
    put("dimension", 0)
    put("entity_count", 2)
    put("cluster_count", 1)
    put("goal_dims", abi.OBS_EMBEDDING_DIMS)
    put("goal_hash", 0xDEADBEEF)
    embedding_base = abi.OBS_WORD_GOAL_EMBEDDING
    for index in range(abi.OBS_EMBEDDING_DIMS):
        words[embedding_base + index] = np.uint64((index - 8) * 500 & abi.UINT64_MASK)

    def put_row(base: int, values: list[int]) -> None:
        for offset, value in enumerate(values):
            words[base + offset] = np.uint64(value & abi.UINT64_MASK)

    # entity 0: hostile zombie-like
    put_row(
        abi.OBS_WORD_ENTITIES,
        [101, 2, abi.ENTITY_VISIBLE | abi.ENTITY_HOSTILE, -1000, 64000, 2000, 15432, 18500],
    )
    # entity 1: visible player
    put_row(
        abi.OBS_WORD_ENTITIES + abi.OBS_ENTITY_WORDS,
        [102, 3, abi.ENTITY_VISIBLE | abi.ENTITY_PLAYER, 1000, 64000, 2500, 25000, 20000],
    )
    # entity 2 is garbage beyond entity_count and must be masked out of features
    put_row(
        abi.OBS_WORD_ENTITIES + 2 * abi.OBS_ENTITY_WORDS,
        [999, 9, 0xFF, 1, 2, 3, 4, 5],
    )
    # cluster 0
    put_row(
        abi.OBS_WORD_CLUSTERS,
        [-2000, 3000, 4000, 7, 1, 6500],
    )
    put_row(abi.OBS_WORD_CLUSTERS + abi.OBS_CLUSTER_WORDS, [1, 1, 1, 1, 1, 1])
    return words


class ObservationDecodeTests(unittest.TestCase):
    def test_scalars_and_flags_decode_from_the_words(self) -> None:
        view = ObservationView(synthetic_frame())
        self.assertEqual(view.seq, 5)
        self.assertEqual(view.tick_ms, 1005)
        self.assertEqual(view.pos_x_milli, -12500)
        self.assertEqual(view.health_milli, 19500)
        self.assertFalse(view.dead)
        self.assertEqual(view.entity_count, 2)
        self.assertEqual(view.cluster_count, 1)
        self.assertEqual(view.goal_hash, 0xDEADBEEF)

    def test_goal_entity_and_cluster_views_share_the_buffer(self) -> None:
        words = synthetic_frame()
        view = ObservationView(words)
        base = words.ctypes.data
        self.assertEqual(view.goal_embedding.dtype, np.int64)
        self.assertEqual(tuple(view.goal_embedding.shape), (abi.OBS_EMBEDDING_DIMS,))
        self.assertEqual(view.goal_embedding.ctypes.data, base + abi.OBS_WORD_GOAL_EMBEDDING * 8)
        self.assertEqual(tuple(view.entity_view.shape), (abi.OBS_ENTITIES, abi.OBS_ENTITY_WORDS))
        self.assertEqual(view.entity_view.ctypes.data, base + abi.OBS_WORD_ENTITIES * 8)
        self.assertEqual(tuple(view.cluster_view.shape), (abi.OBS_CLUSTERS, abi.OBS_CLUSTER_WORDS))
        self.assertEqual(view.cluster_view.ctypes.data, base + abi.OBS_WORD_CLUSTERS * 8)
        tensor = view.tensor()
        self.assertIsInstance(tensor, torch.Tensor)
        self.assertEqual(tensor.data_ptr(), base)

        words[abi.OBS_WORD_GOAL_EMBEDDING] = np.uint64(42)
        self.assertEqual(int(view.goal_embedding[0]), 42)
        entity = view.entity(0)
        self.assertEqual(entity["id"], 101)
        self.assertEqual(entity["distance_milli"], 15432)
        self.assertEqual(view.entity(1)["flags"], abi.ENTITY_VISIBLE | abi.ENTITY_PLAYER)
        cluster = view.cluster(0)
        self.assertEqual(cluster["weight"], 7)
        self.assertEqual(cluster["score_milli"], 6500)

    def test_feature_vector_layout_matches_the_decoder(self) -> None:
        view = ObservationView(synthetic_frame())
        features = view.features()
        self.assertEqual(features.dtype, np.float32)
        self.assertEqual(features.shape, (FEATURE_DIM,))
        self.assertEqual(FEATURE_DIM, 131)

        self.assertAlmostEqual(float(features[OWN_OFFSET + 0]), -12.5, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 1]), 64.0, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 2]), 33.0, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 3]), 90.0, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 4]), -30.0, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 5]), 0.5, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 7]), -0.25, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 8]), 19.5, places=5)
        self.assertAlmostEqual(float(features[OWN_OFFSET + 9]), 17.0, places=5)

        # own flag bits: on_ground, in_water, in_lava, sneaking, sprinting, dead
        self.assertEqual(float(features[OWN_FLAGS_OFFSET + 0]), 1.0)
        self.assertEqual(float(features[OWN_FLAGS_OFFSET + 1]), 0.0)
        self.assertEqual(float(features[OWN_FLAGS_OFFSET + 4]), 1.0)
        self.assertEqual(float(features[OWN_FLAGS_OFFSET + 5]), 0.0)
        self.assertEqual(float(features[DIMENSION_OFFSET]), 0.0)

        goal = features[GOAL_OFFSET : GOAL_OFFSET + abi.OBS_EMBEDDING_DIMS]
        self.assertAlmostEqual(float(goal[0]), -4.0, places=5)
        self.assertAlmostEqual(float(goal[8]), 0.0, places=5)
        self.assertAlmostEqual(float(goal[15]), 3.5, places=5)

        self.assertEqual(float(features[COUNT_OFFSET]), 2.0)
        self.assertEqual(float(features[COUNT_OFFSET + 1]), 1.0)

        entity0 = features[ENTITY_OFFSET : ENTITY_OFFSET + ENTITY_FEATURE_DIMS]
        self.assertAlmostEqual(float(entity0[0]), 2.0, places=5)
        self.assertEqual(float(entity0[1]), 1.0)  # hostile
        self.assertEqual(float(entity0[2]), 1.0)  # visible
        self.assertEqual(float(entity0[3]), 0.0)  # not player
        self.assertAlmostEqual(float(entity0[4]), 15.432, places=4)
        self.assertAlmostEqual(float(entity0[5]), 18.5, places=5)

        entity1 = features[
            ENTITY_OFFSET + ENTITY_FEATURE_DIMS : ENTITY_OFFSET + 2 * ENTITY_FEATURE_DIMS
        ]
        self.assertEqual(float(entity1[3]), 1.0)
        self.assertAlmostEqual(float(entity1[4]), 25.0, places=5)

        # entity 2 sits past entity_count: its row must stay zero in the features
        entity2 = features[
            ENTITY_OFFSET + 2 * ENTITY_FEATURE_DIMS : ENTITY_OFFSET + 3 * ENTITY_FEATURE_DIMS
        ]
        self.assertTrue(np.all(entity2 == 0.0))

        cluster0 = features[CLUSTER_OFFSET : CLUSTER_OFFSET + CLUSTER_FEATURE_DIMS]
        self.assertAlmostEqual(float(cluster0[0]), -2.0, places=5)
        self.assertAlmostEqual(float(cluster0[1]), 3.0, places=5)
        self.assertAlmostEqual(float(cluster0[2]), 4.0, places=5)
        self.assertEqual(float(cluster0[3]), 7.0)
        self.assertEqual(float(cluster0[4]), 1.0)
        self.assertAlmostEqual(float(cluster0[5]), 6.5, places=5)
        cluster1 = features[
            CLUSTER_OFFSET + CLUSTER_FEATURE_DIMS : CLUSTER_OFFSET + 2 * CLUSTER_FEATURE_DIMS
        ]
        self.assertTrue(np.all(cluster1 == 0.0))

    def test_goal_embedding_past_goal_dims_is_masked(self) -> None:
        words = synthetic_frame()
        words[abi.OBS_WORD_GOAL_DIMS] = np.uint64(3)
        view = ObservationView(words)
        self.assertEqual(view.goal_dims, 3)
        # The stored embedding is still fully readable zero-copy ...
        self.assertEqual(int(view.goal_embedding[15]), (15 - 8) * 500)
        # ... but the feature vector carries only the goal_dims valid entries.
        features = view.features()
        for index in range(3):
            self.assertAlmostEqual(
                float(features[GOAL_OFFSET + index]), (index - 8) * 0.5, places=5
            )
        self.assertTrue(np.all(features[GOAL_OFFSET + 3 : GOAL_OFFSET + abi.OBS_EMBEDDING_DIMS] == 0.0))
        words[abi.OBS_WORD_GOAL_DIMS] = np.uint64(abi.OBS_EMBEDDING_DIMS + 9)
        self.assertTrue(
            np.array_equal(
                ObservationView(words).features()[GOAL_OFFSET : GOAL_OFFSET + abi.OBS_EMBEDDING_DIMS],
                ObservationView(synthetic_frame()).features()[
                    GOAL_OFFSET : GOAL_OFFSET + abi.OBS_EMBEDDING_DIMS
                ],
            )
        )

    def test_counts_are_clamped_to_top_k(self) -> None:
        words = synthetic_frame()
        words[abi.OBS_WORD_ENTITY_COUNT] = np.uint64(99)
        words[abi.OBS_WORD_CLUSTER_COUNT] = np.uint64(99)
        view = ObservationView(words)
        self.assertEqual(view.entity_count, abi.OBS_ENTITIES)
        self.assertEqual(view.cluster_count, abi.OBS_CLUSTERS)
        self.assertEqual(view.features().shape, (FEATURE_DIM,))

    def test_dead_flag_terminates_the_feature_view_state(self) -> None:
        words = synthetic_frame()
        words[abi.OBS_WORD_OWN_FLAGS] = np.uint64(abi.OWN_DEAD)
        self.assertTrue(ObservationView(words).dead)
        words[abi.OBS_WORD_OWN_FLAGS] = np.uint64(abi.OWN_DEAD >> 1)
        self.assertFalse(ObservationView(words).dead)


class ActionEncodingTests(unittest.TestCase):
    def test_space_action_round_trips_through_words(self) -> None:
        action = {
            "move": np.array([1.0, -0.5], dtype=np.float32),
            "look": np.array([0.5, -1.0], dtype=np.float32),
            "buttons": np.array([1, 0, 1, 0, 0, 0, 0, 1], dtype=np.int8),
            "action_code": abi.ACTION_WALK,
            "hotbar_slot": 4,
        }
        encoded = Action.from_space_action(action, seq=9, tick_ms=777)
        self.assertEqual(encoded.seq, 9)
        self.assertEqual(encoded.tick_ms, 777)
        self.assertEqual(encoded.move_forward_milli, 1000)
        self.assertEqual(encoded.move_strafe_milli, -500)
        self.assertEqual(encoded.look_yaw_milli, int(round(0.5 * LOOK_LIMIT_MILLI)))
        self.assertEqual(encoded.look_pitch_milli, -LOOK_LIMIT_MILLI)
        self.assertEqual(
            encoded.buttons,
            abi.BUTTON_BITS[0] | abi.BUTTON_BITS[2] | abi.BUTTON_BITS[7],
        )
        self.assertEqual(encoded.action_code, abi.ACTION_WALK)
        self.assertEqual(encoded.hotbar_slot, 4)
        self.assertEqual(encoded.flags, abi.ACTION_FLAG_NONE)

        words = encoded.to_words()
        self.assertEqual(words.dtype, np.uint64)
        self.assertEqual(words.shape, (abi.ACT_WORDS,))
        self.assertEqual(encoded.to_words().dtype, words.dtype)  # second call agrees
        self.assertEqual(Action.from_words(words), encoded)
        self.assertEqual(int(words[abi.ACT_WORD_RESERVED + 1]), 0)

    def test_clamping_and_validation(self) -> None:
        action = {
            "move": np.array([5.0, -5.0], dtype=np.float32),
            "look": np.array([9.0, -9.0], dtype=np.float32),
            "buttons": np.zeros(abi.NUM_BUTTONS, dtype=np.int8),
            "action_code": 0,
            "hotbar_slot": 0,
        }
        encoded = Action.from_space_action(action)
        self.assertEqual(encoded.move_forward_milli, 1000)
        self.assertEqual(encoded.move_strafe_milli, -1000)
        self.assertEqual(encoded.look_yaw_milli, LOOK_LIMIT_MILLI)
        self.assertEqual(encoded.look_pitch_milli, -LOOK_LIMIT_MILLI)

        with self.assertRaises(ValueError):
            Action(move_forward_milli=1001)
        with self.assertRaises(ValueError):
            Action(action_code=abi.NUM_ACTIONS)
        with self.assertRaises(ValueError):
            Action(buttons=0x100)
        with self.assertRaises(ValueError):
            Action(hotbar_slot=abi.NUM_HOTBAR_SLOTS)
        with self.assertRaises(ValueError):
            Action(flags=2)
        with self.assertRaises(ValueError):
            Action.from_space_action({**action, "buttons": np.zeros(7, dtype=np.int8)})
        with self.assertRaises(KeyError):
            Action.from_space_action({"move": action["move"]})

    def test_safe_default_carries_the_flag(self) -> None:
        default = Action.safe_default(seq=3, tick_ms=50)
        self.assertEqual(default.flags, abi.ACTION_FLAG_SAFE_DEFAULT)
        decoded = Action.from_words(default.to_words())
        self.assertEqual(decoded, default)

    def test_signed_round_trip_extremes(self) -> None:
        action = Action(
            seq=1,
            tick_ms=2,
            move_forward_milli=-1000,
            move_strafe_milli=1000,
            look_yaw_milli=-180000,
            look_pitch_milli=180000,
            buttons=0xFF,
            action_code=abi.ACTION_RESPAWN,
            hotbar_slot=8,
            target_entity=abi.UINT64_MASK,
            target_x=-2_000_000,
            target_y=2_000_000,
            target_z=-1,
        )
        self.assertEqual(Action.from_words(action.to_words()), action)


class SpaceTests(unittest.TestCase):
    def test_observation_space_shape(self) -> None:
        space = make_observation_space()
        self.assertEqual(space.shape, (FEATURE_DIM,))
        self.assertEqual(space.dtype, np.float32)
        sample = space.sample()
        self.assertEqual(sample.shape, (FEATURE_DIM,))

    def test_action_space_samples_encode(self) -> None:
        space = make_action_space()
        space.seed(123)
        for _ in range(16):
            sample = space.sample()
            self.assertIn(sample, space)
            encoded = Action.from_space_action(sample, seq=1, tick_ms=2)
            self.assertEqual(Action.from_words(encoded.to_words()), encoded)

    def test_action_space_seed_is_deterministic(self) -> None:
        space_a = make_action_space()
        space_b = make_action_space()
        space_a.seed(42)
        space_b.seed(42)
        first = [space_a.sample() for _ in range(5)]
        second = [space_b.sample() for _ in range(5)]
        for one, two in zip(first, second):
            self.assertTrue(np.array_equal(one["move"], two["move"]))
            self.assertTrue(np.array_equal(one["look"], two["look"]))
            self.assertTrue(np.array_equal(one["buttons"], two["buttons"]))
            self.assertEqual(one["action_code"], two["action_code"])
            self.assertEqual(one["hotbar_slot"], two["hotbar_slot"])

    def test_default_action_is_in_the_action_space(self) -> None:
        space = make_action_space()
        action = default_action()
        self.assertIn(action, space)

    def test_env_spaces_exist_without_touching_shared_memory(self) -> None:
        for mode in (LIVE, TRAIN):
            env = BloodCraftEnv(12345, mode=mode)
            try:
                self.assertEqual(env.observation_space.shape, (FEATURE_DIM,))
                self.assertEqual(set(env.action_space.spaces), {
                    "move",
                    "look",
                    "buttons",
                    "action_code",
                    "hotbar_slot",
                })
                self.assertIsNone(env.channel)
                self.assertIsNone(env.last_raw_words())
            finally:
                env.close()

    def test_env_rejects_unknown_mode_and_missing_token(self) -> None:
        with self.assertRaises(ValueError):
            BloodCraftEnv(1, mode="replay")
        with self.assertRaises(ValueError):
            BloodCraftEnv(None)


if __name__ == "__main__":
    unittest.main()

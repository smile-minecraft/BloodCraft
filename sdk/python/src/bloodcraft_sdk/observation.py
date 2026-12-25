"""Decoding a McObservationFrame and its gymnasium feature vector.

ObservationView wraps the 152-word frame with zero-copy numpy views: words,
goal embedding, entity rows and cluster rows all point into the same memory
the C library handed out. features() turns one frame into the fixed-size
float32 vector the gymnasium space is declared over; the layout below is the
only definition of that vector.
"""

from __future__ import annotations

from . import abi

# Feature vector layout, in order:
#   own scalars (fixed-point / 1000)       10
#   own flag bits                          6
#   dimension                              1
#   goal embedding (/ 1000)                16
#   entity_count, cluster_count            2
#   entities: 8 x [kind, hostile, visible, player, distance, health]   48
#   clusters: 8 x [center_x, center_y, center_z, weight, kind, score]  48
OWN_SCALAR_FIELDS = (
    ("pos_x", abi.UNITS_PER_BLOCK),
    ("pos_y", abi.UNITS_PER_BLOCK),
    ("pos_z", abi.UNITS_PER_BLOCK),
    ("yaw_milli", abi.UNITS_PER_DEGREE),
    ("pitch_milli", abi.UNITS_PER_DEGREE),
    ("vel_x", abi.UNITS_PER_UNIT),
    ("vel_y", abi.UNITS_PER_UNIT),
    ("vel_z", abi.UNITS_PER_UNIT),
    ("health_milli", abi.UNITS_PER_UNIT),
    ("hunger_milli", abi.UNITS_PER_UNIT),
)

OWN_OFFSET = 0
OWN_FLAGS_OFFSET = OWN_OFFSET + len(OWN_SCALAR_FIELDS)  # 10
DIMENSION_OFFSET = OWN_FLAGS_OFFSET + len(abi.OWN_FLAG_BITS)  # 16
GOAL_OFFSET = DIMENSION_OFFSET + 1  # 17
COUNT_OFFSET = GOAL_OFFSET + abi.OBS_EMBEDDING_DIMS  # 33
ENTITY_FEATURE_DIMS = 6
CLUSTER_FEATURE_DIMS = 6
ENTITY_OFFSET = COUNT_OFFSET + 2  # 35
CLUSTER_OFFSET = ENTITY_OFFSET + abi.OBS_ENTITIES * ENTITY_FEATURE_DIMS  # 83
FEATURE_DIM = CLUSTER_OFFSET + abi.OBS_CLUSTERS * CLUSTER_FEATURE_DIMS  # 131


def _signed(word: int) -> int:
    word = int(word) & abi.UINT64_MASK
    return word - (1 << 64) if word >= (1 << 63) else word


class ObservationView:
    """Zero-copy view over one McObservationFrame's 152 u64 words."""

    def __init__(self, words):
        import numpy as np

        array = words if isinstance(words, np.ndarray) else np.asarray(words)
        if array.ndim != 1 or array.shape[0] != abi.OBS_WORDS:
            raise ValueError(f"an observation frame is {abi.OBS_WORDS} words, got shape {array.shape}")
        if array.dtype == np.uint64:
            self.words = array
        elif array.dtype == np.int64:
            self.words = array.view(np.uint64)
        else:
            raise ValueError(f"observation words must be uint64/int64, got {array.dtype}")

    # -- scalar words ---------------------------------------------------------

    def _u64(self, field: str) -> int:
        return int(self.words[abi.OBS_FIELDS[field]])

    def _i64(self, field: str) -> int:
        return _signed(int(self.words[abi.OBS_FIELDS[field]]))

    @property
    def seq(self) -> int:
        return self._u64("seq")

    @property
    def tick_ms(self) -> int:
        return self._u64("tick_ms")

    @property
    def pos_x_milli(self) -> int:
        return self._i64("pos_x")

    @property
    def pos_y_milli(self) -> int:
        return self._i64("pos_y")

    @property
    def pos_z_milli(self) -> int:
        return self._i64("pos_z")

    @property
    def yaw_milli(self) -> int:
        return self._i64("yaw_milli")

    @property
    def pitch_milli(self) -> int:
        return self._i64("pitch_milli")

    @property
    def vel_x_milli(self) -> int:
        return self._i64("vel_x")

    @property
    def vel_y_milli(self) -> int:
        return self._i64("vel_y")

    @property
    def vel_z_milli(self) -> int:
        return self._i64("vel_z")

    @property
    def health_milli(self) -> int:
        return self._i64("health_milli")

    @property
    def hunger_milli(self) -> int:
        return self._i64("hunger_milli")

    @property
    def own_flags(self) -> int:
        return self._u64("own_flags")

    @property
    def dimension(self) -> int:
        return self._u64("dimension")

    @property
    def entity_count(self) -> int:
        return min(self._u64("entity_count"), abi.OBS_ENTITIES)

    @property
    def cluster_count(self) -> int:
        return min(self._u64("cluster_count"), abi.OBS_CLUSTERS)

    @property
    def goal_dims(self) -> int:
        return self._u64("goal_dims")

    @property
    def goal_hash(self) -> int:
        return self._u64("goal_hash")

    @property
    def dead(self) -> bool:
        return bool(self.own_flags & abi.OWN_DEAD)

    # -- zero-copy structured views -------------------------------------------

    @property
    def goal_embedding(self):
        """Zero-copy int64 view (16,) of the goal embedding."""
        import numpy as np

        start = abi.OBS_WORD_GOAL_EMBEDDING
        return self.words[start : start + abi.OBS_EMBEDDING_DIMS].view(np.int64)

    @property
    def entity_view(self):
        """Zero-copy uint64 view (8, 8) of the entity rows."""
        start = abi.OBS_WORD_ENTITIES
        return self.words[start : start + abi.OBS_ENTITIES * abi.OBS_ENTITY_WORDS].reshape(
            abi.OBS_ENTITIES, abi.OBS_ENTITY_WORDS
        )

    @property
    def cluster_view(self):
        """Zero-copy uint64 view (8, 6) of the cluster rows."""
        start = abi.OBS_WORD_CLUSTERS
        return self.words[start : start + abi.OBS_CLUSTERS * abi.OBS_CLUSTER_WORDS].reshape(
            abi.OBS_CLUSTERS, abi.OBS_CLUSTER_WORDS
        )

    def entity(self, index: int) -> dict[str, int]:
        """Decoded fields of entity index (valid when index < entity_count)."""
        import numpy as np

        if not 0 <= index < abi.OBS_ENTITIES:
            raise IndexError(index)
        row = self.entity_view[index]
        signed = row.view(np.int64)
        return {
            "id": int(row[0]),
            "kind": int(signed[1]),
            "flags": int(row[2]),
            "pos_x": int(signed[3]),
            "pos_y": int(signed[4]),
            "pos_z": int(signed[5]),
            "distance_milli": int(signed[6]),
            "health_milli": int(signed[7]),
        }

    def cluster(self, index: int) -> dict[str, int]:
        """Decoded fields of cluster index (valid when index < cluster_count)."""
        import numpy as np

        if not 0 <= index < abi.OBS_CLUSTERS:
            raise IndexError(index)
        row = self.cluster_view[index]
        signed = row.view(np.int64)
        return {
            "center_x": int(signed[0]),
            "center_y": int(signed[1]),
            "center_z": int(signed[2]),
            "weight": int(row[3]),
            "kind": int(row[4]),
            "score_milli": int(signed[5]),
        }

    # -- feature vector and tensor --------------------------------------------

    def features(self):
        """Owned float32 feature vector of shape (FEATURE_DIM,)."""
        import numpy as np

        words = self.words
        signed = words.view(np.int64)
        out = np.zeros(FEATURE_DIM, dtype=np.float32)

        for index, (name, scale) in enumerate(OWN_SCALAR_FIELDS):
            out[OWN_OFFSET + index] = float(signed[abi.OBS_FIELDS[name]]) / float(scale)

        own_flags = int(words[abi.OBS_WORD_OWN_FLAGS])
        for index, bit in enumerate(abi.OWN_FLAG_BITS):
            out[OWN_FLAGS_OFFSET + index] = 1.0 if own_flags & bit else 0.0

        out[DIMENSION_OFFSET] = float(int(words[abi.OBS_WORD_DIMENSION]))

        # Only the first goal_dims embedding entries are valid; the rest stay 0.
        goal_dims = min(self.goal_dims, abi.OBS_EMBEDDING_DIMS)
        if goal_dims:
            goal = signed[
                abi.OBS_WORD_GOAL_EMBEDDING : abi.OBS_WORD_GOAL_EMBEDDING + goal_dims
            ]
            out[GOAL_OFFSET : GOAL_OFFSET + goal_dims] = goal.astype(np.float32) / float(
                abi.UNITS_PER_UNIT
            )

        entity_count = self.entity_count
        cluster_count = self.cluster_count
        out[COUNT_OFFSET] = float(entity_count)
        out[COUNT_OFFSET + 1] = float(cluster_count)

        entities = self.entity_view
        entity_words = entities.view(np.int64)
        for index in range(entity_count):
            base = ENTITY_OFFSET + index * ENTITY_FEATURE_DIMS
            flags = int(entities[index, 2])
            out[base + 0] = float(entity_words[index, 1])
            out[base + 1] = 1.0 if flags & abi.ENTITY_HOSTILE else 0.0
            out[base + 2] = 1.0 if flags & abi.ENTITY_VISIBLE else 0.0
            out[base + 3] = 1.0 if flags & abi.ENTITY_PLAYER else 0.0
            out[base + 4] = float(entity_words[index, 6]) / float(abi.UNITS_PER_UNIT)
            out[base + 5] = float(entity_words[index, 7]) / float(abi.UNITS_PER_UNIT)

        clusters = self.cluster_view
        cluster_words = clusters.view(np.int64)
        for index in range(cluster_count):
            base = CLUSTER_OFFSET + index * CLUSTER_FEATURE_DIMS
            out[base + 0] = float(cluster_words[index, 0]) / float(abi.UNITS_PER_BLOCK)
            out[base + 1] = float(cluster_words[index, 1]) / float(abi.UNITS_PER_BLOCK)
            out[base + 2] = float(cluster_words[index, 2]) / float(abi.UNITS_PER_BLOCK)
            out[base + 3] = float(int(clusters[index, 3]))
            out[base + 4] = float(int(clusters[index, 4]))
            out[base + 5] = float(cluster_words[index, 5]) / float(abi.UNITS_PER_UNIT)

        return out

    def tensor(self, dtype: str = "int64"):
        """Zero-copy torch tensor over the frame's words (shares this buffer)."""
        import numpy as np
        import torch

        np_dtype = np.dtype(dtype)
        if np_dtype == np.dtype("uint64"):
            raise ValueError("torch has no zero-copy uint64 storage; use 'int64' or 'float32'")
        if 8 % np_dtype.itemsize != 0:
            raise ValueError(f"dtype {np_dtype} cannot overlay u64 words")
        array = self.words.view(np_dtype)
        tensor = torch.from_numpy(array)
        if tensor.data_ptr() != self.words.ctypes.data:
            raise RuntimeError("torch.from_numpy copied the frame")
        return tensor

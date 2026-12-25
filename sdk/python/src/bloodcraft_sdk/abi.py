"""Layout constants mirrored from ffi-thin/include/mcbot_shm.h.

This module is the single place inside the SDK that names the channel ABI. It
mirrors the header word for word: the shared-memory geometry, ring selectors,
frame sizes, word indexes, field selectors, result codes and the fixed-point
scales. tests/sdk/test_header_contract.py parses the header out of the
checkout and fails the moment any constant here drifts from the C definitions.

Nothing in this module imports numpy, torch or gymnasium: it is safe to import
with the standard library alone.
"""

from __future__ import annotations

# ---- naming -----------------------------------------------------------------

NAME_PREFIX = "/mcb2_"
TOKEN_NAME_BYTES = 22  # name prefix plus 16 hex digits
MAX_HANDLES = 32

# ---- geometry ---------------------------------------------------------------

MAGIC = 0x4D434232  # 'M' 'C' 'B' '2'
ABI_VERSION = 1
HEADER_BYTES = 384
MAX_SLOTS = 1048576
MAX_SEGMENT_BYTES = 1409286528

RING_OBS = 0
RING_ACT = 1

WAIT_READY = 0
WAIT_SPACE = 1

# Fixed-point scales of the frame fields.
UNITS_PER_BLOCK = 1000
UNITS_PER_DEGREE = 1000
UNITS_PER_UNIT = 1000

# ---- result codes -----------------------------------------------------------

OK = 0
FULL = -1
EMPTY = -2
BAD_HANDLE = -3
BAD_ARGUMENT = -4
NO_SEGMENT = -5
BAD_MAGIC = -6
BAD_VERSION = -7
BAD_SIZE = -8
IO = -9
WRONG_ROLE = -10
CORRUPT = -11
NOT_PUBLISHED = -12
BUSY = -13

CODES = {
    "OK": OK,
    "FULL": FULL,
    "EMPTY": EMPTY,
    "BAD_HANDLE": BAD_HANDLE,
    "BAD_ARGUMENT": BAD_ARGUMENT,
    "NO_SEGMENT": NO_SEGMENT,
    "BAD_MAGIC": BAD_MAGIC,
    "BAD_VERSION": BAD_VERSION,
    "BAD_SIZE": BAD_SIZE,
    "IO": IO,
    "WRONG_ROLE": WRONG_ROLE,
    "CORRUPT": CORRUPT,
    "NOT_PUBLISHED": NOT_PUBLISHED,
    "BUSY": BUSY,
}

# The two codes of the creator's attach window: NO_SEGMENT before shm_open and
# NOT_PUBLISHED between shm_open and the header's magic being published. Both
# are transient and worth retrying; every other failure is a refusal.

ATTACH_RETRY_CODES = (NO_SEGMENT, NOT_PUBLISHED)


def code_name(code: int) -> str:
    """The MCBOT_SHM_* name of a result code."""
    for name, value in CODES.items():
        if value == code:
            return name
    return "code(%d)" % code


# ---- observation frame (McObservationFrame) ---------------------------------

OBS_ENTITIES = 8
OBS_CLUSTERS = 8
OBS_EMBEDDING_DIMS = 16
OBS_RESERVED_WORDS = 6
OBS_ENTITY_WORDS = 8
OBS_CLUSTER_WORDS = 6
OBS_WORDS = 152
OBSERVATION_BYTES = OBS_WORDS * 8

# Word indexes of McObservationFrame (MCBOT_SHM_OBS_WORD_*).
OBS_WORD_SEQ = 0
OBS_WORD_TICK_MS = 1
OBS_WORD_POS_X = 2
OBS_WORD_POS_Y = 3
OBS_WORD_POS_Z = 4
OBS_WORD_YAW_MILLI = 5
OBS_WORD_PITCH_MILLI = 6
OBS_WORD_VEL_X = 7
OBS_WORD_VEL_Y = 8
OBS_WORD_VEL_Z = 9
OBS_WORD_HEALTH_MILLI = 10
OBS_WORD_HUNGER_MILLI = 11
OBS_WORD_OWN_FLAGS = 12
OBS_WORD_DIMENSION = 13
OBS_WORD_ENTITY_COUNT = 14
OBS_WORD_CLUSTER_COUNT = 15
OBS_WORD_GOAL_DIMS = 16
OBS_WORD_GOAL_HASH = 17
OBS_WORD_GOAL_EMBEDDING = 18
OBS_WORD_ENTITIES = 34
OBS_WORD_CLUSTERS = 98
OBS_WORD_RESERVED = 146

OBS_FIELDS = {
    "seq": OBS_WORD_SEQ,
    "tick_ms": OBS_WORD_TICK_MS,
    "pos_x": OBS_WORD_POS_X,
    "pos_y": OBS_WORD_POS_Y,
    "pos_z": OBS_WORD_POS_Z,
    "yaw_milli": OBS_WORD_YAW_MILLI,
    "pitch_milli": OBS_WORD_PITCH_MILLI,
    "vel_x": OBS_WORD_VEL_X,
    "vel_y": OBS_WORD_VEL_Y,
    "vel_z": OBS_WORD_VEL_Z,
    "health_milli": OBS_WORD_HEALTH_MILLI,
    "hunger_milli": OBS_WORD_HUNGER_MILLI,
    "own_flags": OBS_WORD_OWN_FLAGS,
    "dimension": OBS_WORD_DIMENSION,
    "entity_count": OBS_WORD_ENTITY_COUNT,
    "cluster_count": OBS_WORD_CLUSTER_COUNT,
    "goal_dims": OBS_WORD_GOAL_DIMS,
    "goal_hash": OBS_WORD_GOAL_HASH,
    "goal_embedding": OBS_WORD_GOAL_EMBEDDING,
    "entities": OBS_WORD_ENTITIES,
    "clusters": OBS_WORD_CLUSTERS,
    "reserved": OBS_WORD_RESERVED,
}

#: Byte offset of every observation field inside a frame.
OBS_FIELD_OFFSETS = {name: index * 8 for name, index in OBS_FIELDS.items()}

# Entity fields (8 words each) and cluster fields (6 words each).
ENTITY_WORD_FIELDS = (
    "id",
    "kind",
    "flags",
    "pos_x",
    "pos_y",
    "pos_z",
    "distance_milli",
    "health_milli",
)
CLUSTER_WORD_FIELDS = (
    "center_x",
    "center_y",
    "center_z",
    "weight",
    "kind",
    "score_milli",
)

# ---- action frame (McActionFrame) -------------------------------------------

ACT_RESERVED_WORDS = 2
ACT_WORDS = 16
ACTION_BYTES = ACT_WORDS * 8

ACT_WORD_SEQ = 0
ACT_WORD_TICK_MS = 1
ACT_WORD_MOVE_FORWARD_MILLI = 2
ACT_WORD_MOVE_STRAFE_MILLI = 3
ACT_WORD_LOOK_YAW_MILLI = 4
ACT_WORD_LOOK_PITCH_MILLI = 5
ACT_WORD_BUTTONS = 6
ACT_WORD_ACTION_CODE = 7
ACT_WORD_FLAGS = 8
ACT_WORD_HOTBAR_SLOT = 9
ACT_WORD_TARGET_ENTITY = 10
ACT_WORD_TARGET_X = 11
ACT_WORD_TARGET_Y = 12
ACT_WORD_TARGET_Z = 13
ACT_WORD_RESERVED = 14

ACT_FIELDS = {
    "seq": ACT_WORD_SEQ,
    "tick_ms": ACT_WORD_TICK_MS,
    "move_forward_milli": ACT_WORD_MOVE_FORWARD_MILLI,
    "move_strafe_milli": ACT_WORD_MOVE_STRAFE_MILLI,
    "look_yaw_milli": ACT_WORD_LOOK_YAW_MILLI,
    "look_pitch_milli": ACT_WORD_LOOK_PITCH_MILLI,
    "buttons": ACT_WORD_BUTTONS,
    "action_code": ACT_WORD_ACTION_CODE,
    "flags": ACT_WORD_FLAGS,
    "hotbar_slot": ACT_WORD_HOTBAR_SLOT,
    "target_entity": ACT_WORD_TARGET_ENTITY,
    "target_x": ACT_WORD_TARGET_X,
    "target_y": ACT_WORD_TARGET_Y,
    "target_z": ACT_WORD_TARGET_Z,
    "reserved": ACT_WORD_RESERVED,
}

#: Byte offset of every action field inside a frame.
ACT_FIELD_OFFSETS = {name: index * 8 for name, index in ACT_FIELDS.items()}

# ---- channel header fields and offsets --------------------------------------

#: field -> (mcbot_shm_offset selector, byte offset inside McShmChannel)
CHANNEL_FIELDS = {
    "magic": (0, 0),
    "abi_version": (1, 4),
    "header_bytes": (2, 6),
    "obs_slots": (3, 8),
    "act_slots": (4, 12),
    "segment_bytes": (5, 16),
    "obs_offset": (6, 24),
    "act_offset": (7, 32),
    "flags": (8, 40),
    "owner_pid": (13, 44),
    "reserved1": (14, 48),
    "reserved2": (15, 56),
    "obs_head": (9, 64),
    "obs_tail": (10, 128),
    "act_head": (11, 192),
    "act_tail": (12, 256),
    "control_seq": (16, 320),
    "heartbeat": (17, 328),
    "heartbeat_ms": (18, 336),
    "policy_seq": (19, 344),
    "policy_ms": (20, 352),
    "policy_count": (21, 360),
    "default_count": (22, 368),
    "stale_count": (23, 376),
}

#: Byte width of every field in CHANNEL_FIELDS (mirrors the C struct member
#: types): 4 for magic/obs_slots/act_slots/flags/owner_pid, 2 for
#: abi_version/header_bytes, 8 for every other word. Reading a 32- or 16-bit
#: field as a 64-bit load would pull in the neighbouring bytes.
CHANNEL_FIELD_BYTES = {
    "magic": 4,
    "abi_version": 2,
    "header_bytes": 2,
    "obs_slots": 4,
    "act_slots": 4,
    "segment_bytes": 8,
    "obs_offset": 8,
    "act_offset": 8,
    "flags": 4,
    "owner_pid": 4,
    "reserved1": 8,
    "reserved2": 8,
    "obs_head": 8,
    "obs_tail": 8,
    "act_head": 8,
    "act_tail": 8,
    "control_seq": 8,
    "heartbeat": 8,
    "heartbeat_ms": 8,
    "policy_seq": 8,
    "policy_ms": 8,
    "policy_count": 8,
    "default_count": 8,
    "stale_count": 8,
}

# Control-block field selectors (mcbot_shm_control_get / _put / _snapshot).
CONTROL_FIELDS = {
    "seq": 0,
    "heartbeat": 1,
    "heartbeat_ms": 2,
    "policy_seq": 3,
    "policy_ms": 4,
    "policy_count": 5,
    "default_count": 6,
    "stale_count": 7,
}
CONTROL_WORDS = 8
CONTROL_OFFSET = 320
#: field name -> index in the 8-word control snapshot returned by the C side.
CONTROL_SNAPSHOT_FIELDS = tuple(
    sorted(CONTROL_FIELDS, key=lambda name: CONTROL_FIELDS[name])
)

# Field selectors for mcbot_shm_observation_offset / mcbot_shm_action_offset.
OBS_FIELD_SELECTORS = {
    "seq": 0,
    "tick_ms": 1,
    "pos_x": 2,
    "pos_y": 3,
    "pos_z": 4,
    "yaw_milli": 5,
    "pitch_milli": 6,
    "vel_x": 7,
    "vel_y": 8,
    "vel_z": 9,
    "health_milli": 10,
    "hunger_milli": 11,
    "own_flags": 12,
    "dimension": 13,
    "entity_count": 14,
    "cluster_count": 15,
    "goal_dims": 16,
    "goal_hash": 17,
    "goal_embedding": 18,
    "entities": 19,
    "clusters": 20,
    "reserved": 21,
    "entity_stride": 22,  # sizeof(McEntity), not an offset in a frame
    "cluster_stride": 23,  # sizeof(McCluster), not an offset in a frame
}

ACT_FIELD_SELECTORS = {
    "seq": 0,
    "tick_ms": 1,
    "move_forward_milli": 2,
    "move_strafe_milli": 3,
    "look_yaw_milli": 4,
    "look_pitch_milli": 5,
    "buttons": 6,
    "action_code": 7,
    "flags": 8,
    "hotbar_slot": 9,
    "target_entity": 10,
    "target_x": 11,
    "target_y": 12,
    "target_z": 13,
    "reserved": 14,
}

# ---- semantic constants -----------------------------------------------------

# Own-state bits (McObservationFrame.own_flags).
OWN_ON_GROUND = 1 << 0
OWN_IN_WATER = 1 << 1
OWN_IN_LAVA = 1 << 2
OWN_SNEAKING = 1 << 3
OWN_SPRINTING = 1 << 4
OWN_DEAD = 1 << 5

OWN_FLAG_BITS = (
    OWN_ON_GROUND,
    OWN_IN_WATER,
    OWN_IN_LAVA,
    OWN_SNEAKING,
    OWN_SPRINTING,
    OWN_DEAD,
)

# Entity bits (McEntity.flags).
ENTITY_HOSTILE = 1 << 0
ENTITY_VISIBLE = 1 << 1
ENTITY_PLAYER = 1 << 2

# Key bits (McActionFrame.buttons).
BUTTON_JUMP = 1 << 0
BUTTON_SNEAK = 1 << 1
BUTTON_SPRINT = 1 << 2
BUTTON_ATTACK = 1 << 3
BUTTON_USE = 1 << 4
BUTTON_INVENTORY = 1 << 5
BUTTON_DROP = 1 << 6
BUTTON_SWAP = 1 << 7

BUTTON_BITS = (
    BUTTON_JUMP,
    BUTTON_SNEAK,
    BUTTON_SPRINT,
    BUTTON_ATTACK,
    BUTTON_USE,
    BUTTON_INVENTORY,
    BUTTON_DROP,
    BUTTON_SWAP,
)
NUM_BUTTONS = len(BUTTON_BITS)

# Action codes (McActionFrame.action_code).
ACTION_NONE = 0
ACTION_WALK = 1
ACTION_JUMP = 2
ACTION_BREAK = 3
ACTION_PLACE = 4
ACTION_ATTACK = 5
ACTION_USE = 6
ACTION_LOOK = 7
ACTION_SWIM = 8
ACTION_RESPAWN = 9
NUM_ACTIONS = ACTION_RESPAWN + 1
NUM_HOTBAR_SLOTS = 9

# Action flags (McActionFrame.flags).
ACTION_FLAG_NONE = 0
ACTION_FLAG_SAFE_DEFAULT = 1 << 0

# Outcomes of mc_core.core_tick, mirrored for core-side reporting.
TICK_ANSWERED = 0
TICK_SAFE_DEFAULT = 1
TICK_OBS_FULL = 2
TICK_HEARTBEAT_FAILED = -1

UINT64_MASK = (1 << 64) - 1
INT64_MIN = -(1 << 63)
INT64_MAX = (1 << 63) - 1


def token_from_name(name: str) -> int:
    """FNV-1a 64-bit hash matching mc_core.token_from_name(name) for --shm NAME."""
    h = 14695981039346656037
    for byte in name.encode("utf-8"):
        h = ((h ^ byte) * 1099511628211) & UINT64_MASK
    return h

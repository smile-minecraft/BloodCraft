"""Python mirror of ffi-thin/include/mcbot_shm.h.

The Python peer is the policy: it consumes McObservationFrame on the obs ring
and produces McActionFrame on the act ring, and reads the sequence-locked
control block the Blood core writes. Everything below either mirrors a number
from the header (test_contract.py refuses drift) or wraps one mcbot_shm_*
entry point, so the peer never computes an address or an ordering itself: the
C side reserves, publishes, acquires and releases, and Python only fills and
reads the frame body the C side hands it.

No shm_open happens at import time; test_contract.py imports this module in
sandboxes where shared memory is refused.
"""

from __future__ import annotations

import ctypes
import os
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[2]
LIBRARY_DIR = ROOT / "build" / "ffi-thin"
HEADER_PATH = ROOT / "ffi-thin" / "include" / "mcbot_shm.h"
CORE_PATH = ROOT / "packages" / "mc_core" / "src" / "mc_core.blood"


def default_library() -> pathlib.Path:
    suffix = ".dylib" if sys.platform == "darwin" else ".so"
    return LIBRARY_DIR / ("libmcbot" + suffix)


# ---- constants mirrored from the header -----------------------------------

SHM_MAGIC = 0x4D434232  # 'M' 'C' 'B' '2'
SHM_ABI_VERSION = 1
SHM_HEADER_BYTES = 384
SHM_MAX_SLOTS = 1048576
SHM_MAX_SEGMENT_BYTES = 1409286528
NAME_PREFIX = "/mcb2_"
TOKEN_NAME_BYTES = 22  # NAME_PREFIX plus 16 hex digits
MAX_HANDLES = 32

RING_OBS = 0
RING_ACT = 1
WAIT_READY = 0
WAIT_SPACE = 1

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

# Byte offsets of the header words, and the field selector each one has in
# mcbot_shm_offset().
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

# McObservationFrame: 152 words, Top-K sizes and word indexes.
OBS_WORDS = 152
OBS_ENTITIES = 8
OBS_CLUSTERS = 8
OBS_EMBEDDING_DIMS = 16
OBS_ENTITY_WORDS = 8
OBS_CLUSTER_WORDS = 6
OBS_RESERVED_WORDS = 6

OBS_FIELDS = {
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
    "entities": 34,
    "clusters": 98,
    "reserved": 146,
}

# McActionFrame: 16 words.
ACT_WORDS = 16
ACT_RESERVED_WORDS = 2

ACT_FIELDS = {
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

# Field selectors of mcbot_shm_observation_offset / mcbot_shm_action_offset.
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
    "entity_stride": 22,
    "cluster_stride": 23,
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

# Semantic constants (own flags, entity flags, buttons, action codes, flags).
OWN_ON_GROUND = 1 << 0
OWN_IN_WATER = 1 << 1
OWN_IN_LAVA = 1 << 2
OWN_SNEAKING = 1 << 3
OWN_SPRINTING = 1 << 4
OWN_DEAD = 1 << 5

ENTITY_HOSTILE = 1 << 0
ENTITY_VISIBLE = 1 << 1
ENTITY_PLAYER = 1 << 2

BUTTON_JUMP = 1 << 0
BUTTON_SNEAK = 1 << 1
BUTTON_SPRINT = 1 << 2
BUTTON_ATTACK = 1 << 3
BUTTON_USE = 1 << 4
BUTTON_INVENTORY = 1 << 5
BUTTON_DROP = 1 << 6
BUTTON_SWAP = 1 << 7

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

ACTION_FLAG_NONE = 0
ACTION_FLAG_SAFE_DEFAULT = 1 << 0

# The peer's stress transform, mirrored from mc_core.ECHO_XOR.
ECHO_XOR = 0x0000AAAAAAAAAAAA
SELF_CHECK_SLOTS = 4


class ShmError(Exception):
    """A channel call was refused; the code is one of the MCBOT_SHM_* codes."""

    def __init__(self, what: str, code: int):
        super().__init__(f"{what} failed with {code}")
        self.what = what
        self.code = code


# ---- the ctypes mirror of the three frame structs --------------------------

c_u64 = ctypes.c_uint64
c_i64 = ctypes.c_int64
c_u32 = ctypes.c_uint32
c_i32 = ctypes.c_int32
c_u16 = ctypes.c_uint16


class Entity(ctypes.Structure):
    _fields_ = [
        ("id", c_u64),
        ("kind", c_i64),
        ("flags", c_u64),
        ("pos_x", c_i64),
        ("pos_y", c_i64),
        ("pos_z", c_i64),
        ("distance_milli", c_i64),
        ("health_milli", c_i64),
    ]


class Cluster(ctypes.Structure):
    _fields_ = [
        ("center_x", c_i64),
        ("center_y", c_i64),
        ("center_z", c_i64),
        ("weight", c_u64),
        ("kind", c_u64),
        ("score_milli", c_i64),
    ]


class Observation(ctypes.Structure):
    """McObservationFrame: every field is one 64-bit word."""

    _fields_ = [
        ("seq", c_u64),
        ("tick_ms", c_u64),
        ("pos_x", c_i64),
        ("pos_y", c_i64),
        ("pos_z", c_i64),
        ("yaw_milli", c_i64),
        ("pitch_milli", c_i64),
        ("vel_x", c_i64),
        ("vel_y", c_i64),
        ("vel_z", c_i64),
        ("health_milli", c_i64),
        ("hunger_milli", c_i64),
        ("own_flags", c_u64),
        ("dimension", c_u64),
        ("entity_count", c_u64),
        ("cluster_count", c_u64),
        ("goal_dims", c_u64),
        ("goal_hash", c_u64),
        ("goal_embedding", c_i64 * OBS_EMBEDDING_DIMS),
        ("entities", Entity * OBS_ENTITIES),
        ("clusters", Cluster * OBS_CLUSTERS),
        ("reserved", c_u64 * OBS_RESERVED_WORDS),
    ]


class Action(ctypes.Structure):
    """McActionFrame: movement, view, keys and the action code."""

    _fields_ = [
        ("seq", c_u64),
        ("tick_ms", c_u64),
        ("move_forward_milli", c_i64),
        ("move_strafe_milli", c_i64),
        ("look_yaw_milli", c_i64),
        ("look_pitch_milli", c_i64),
        ("buttons", c_u64),
        ("action_code", c_u64),
        ("flags", c_u64),
        ("hotbar_slot", c_u64),
        ("target_entity", c_u64),
        ("target_x", c_i64),
        ("target_y", c_i64),
        ("target_z", c_i64),
        ("reserved", c_u64 * ACT_RESERVED_WORDS),
    ]


# The words test_contract.py compares against the compiled library.
MIRRORED_FIELDS = {
    "observation": (Observation, OBS_FIELDS, OBS_FIELD_SELECTORS),
    "action": (Action, ACT_FIELDS, ACT_FIELD_SELECTORS),
}

# ---- frame content rules shared with the Blood side ------------------------


def mix_word(seq: int, word: int) -> int:
    """Mirror of mc_core.mix_word: bounded integer steps, no wraparound.

    low and high are 32-bit halves of seq multiplied by 32-bit odd constants
    (each product stays below 2^64), word is a frame word index below 152, and
    the three results combine with xor and a shift.
    """
    low = seq & 0xFFFFFFFF
    high = (seq >> 32) & 0xFFFFFFFF
    a = low * 0x9E3779B9
    b = high * 0x85EBCA6B
    c = word * 0x100000001
    return (a ^ ((b << 16) & 0xFFFFFFFFFFFFFFFF) ^ c) & 0xFFFFFFFFFFFFFFFF


def observation_pattern(seq: int) -> list:
    """The 152 words the core publishes for stress round seq.

    Word 0 is the sequence itself; every other word is mix_word(seq, word).
    Any word that disagrees with the sequence is a torn frame.
    """
    words = [seq & 0xFFFFFFFFFFFFFFFF] * OBS_WORDS
    for word in range(1, OBS_WORDS):
        words[word] = mix_word(seq, word)
    return words


def action_pattern(seq: int) -> list:
    """The 16 words the peer answers stress round seq with.

    Word 0 is the sequence it answers; every other word is
    mix_word(seq ^ ECHO_XOR, word).
    """
    echo = (seq & 0xFFFFFFFFFFFFFFFF) ^ ECHO_XOR
    words = [seq & 0xFFFFFFFFFFFFFFFF] * ACT_WORDS
    for word in range(1, ACT_WORDS):
        words[word] = mix_word(echo, word)
    return words


def observation_words_of(frame: Observation) -> list:
    """The raw 152 words of a mapped McObservationFrame."""
    return list(ctypes.string_at(ctypes.addressof(frame), ctypes.sizeof(Observation)))


def channel_name(token: int) -> str:
    return f"{NAME_PREFIX}{token & 0xFFFFFFFFFFFFFFFF:016x}"

# ---- ctypes bindings for ffi-thin's channel library ------------------------


class Shm:
    """Every mcbot_shm_* entry point, bound on one loaded library."""

    def __init__(self, path: pathlib.Path | str | None = None):
        self.path = pathlib.Path(path) if path is not None else default_library()
        if not self.path.exists():
            raise ShmError("load " + str(self.path), IO)
        self.lib = ctypes.CDLL(str(self.path))
        self._bind()

    # Every export returns a 32-bit code or a 64-bit value, so the arities and
    # argument types are fixed once here instead of at each call site.
    def _bind(self) -> None:
        u64 = ctypes.c_uint64
        i64 = ctypes.c_int64
        u32 = ctypes.c_uint32
        i32 = ctypes.c_int32
        sigs = {
            # introspection
            "mcbot_shm_magic": (u32, []),
            "mcbot_shm_channel_abi_version": (u32, []),
            "mcbot_shm_header_bytes": (u64, []),
            "mcbot_shm_channel_size": (u64, []),
            "mcbot_shm_observation_size": (u64, []),
            "mcbot_shm_action_size": (u64, []),
            "mcbot_shm_observation_words": (u64, []),
            "mcbot_shm_action_words": (u64, []),
            "mcbot_shm_control_words": (u64, []),
            "mcbot_shm_max_object_bytes": (u64, []),
            "mcbot_shm_offset": (i64, [i32]),
            "mcbot_shm_observation_offset": (i64, [u32]),
            "mcbot_shm_action_offset": (i64, [u32]),
            "mcbot_shm_control_offset": (i64, [u32]),
            # lifecycle
            "mcbot_shm_process_token": (u64, [u32]),
            "mcbot_shm_monotonic_ms": (u64, []),
            "mcbot_shm_create": (u64, [u64, u64, u64]),
            "mcbot_shm_open": (u64, [u64]),
            "mcbot_shm_destroy": (i32, [i64]),
            "mcbot_shm_unlink": (i32, [u64]),
            "mcbot_shm_last_error": (i32, []),
            "mcbot_shm_status": (i32, [i64]),
            "mcbot_shm_live_channels": (u64, []),
            "mcbot_shm_capacity": (u64, [i64, i32]),
            "mcbot_shm_base_address": (u64, [i64]),
            # rings
            "mcbot_shm_produce_reserve": (i32, [i64, i32]),
            "mcbot_shm_produce_address": (u64, [i64, i32]),
            "mcbot_shm_produce_put": (i32, [i64, i32, u32, u64]),
            "mcbot_shm_produce_commit": (i32, [i64, i32]),
            "mcbot_shm_produce_abort": (i32, [i64, i32]),
            "mcbot_shm_consume_ready": (i32, [i64, i32]),
            "mcbot_shm_consume_address": (u64, [i64, i32]),
            "mcbot_shm_consume_get": (u64, [i64, i32, u32]),
            "mcbot_shm_consume_release": (i32, [i64, i32]),
            "mcbot_shm_wait": (i32, [i64, i32, i32, u64]),
            # control block
            "mcbot_shm_heartbeat": (i32, [i64, u64]),
            "mcbot_shm_control_begin": (i32, [i64]),
            "mcbot_shm_control_put": (i32, [i64, u32, u64]),
            "mcbot_shm_control_commit": (i32, [i64]),
            "mcbot_shm_control_get": (u64, [i64, u32]),
            "mcbot_shm_control_snapshot": (i32, [i64, ctypes.POINTER(u64)]),
        }
        for name, (restype, argtypes) in sigs.items():
            fn = getattr(self.lib, name)
            fn.restype = restype
            fn.argtypes = argtypes
        self._libc = None

    # -- introspection -------------------------------------------------------

    def magic(self) -> int:
        return self.lib.mcbot_shm_magic()

    def abi_version(self) -> int:
        return self.lib.mcbot_shm_channel_abi_version()

    def header_bytes(self) -> int:
        return self.lib.mcbot_shm_header_bytes()

    def channel_size(self) -> int:
        return self.lib.mcbot_shm_channel_size()

    def observation_size(self) -> int:
        return self.lib.mcbot_shm_observation_size()

    def action_size(self) -> int:
        return self.lib.mcbot_shm_action_size()

    def observation_words(self) -> int:
        return self.lib.mcbot_shm_observation_words()

    def action_words(self) -> int:
        return self.lib.mcbot_shm_action_words()

    def control_words(self) -> int:
        return self.lib.mcbot_shm_control_words()

    def max_object_bytes(self) -> int:
        return self.lib.mcbot_shm_max_object_bytes()

    def monotonic_ms(self) -> int:
        return self.lib.mcbot_shm_monotonic_ms()

    def observation_offset(self, field: str) -> int:
        return self.lib.mcbot_shm_observation_offset(OBS_FIELD_SELECTORS[field])

    def action_offset(self, field: str) -> int:
        return self.lib.mcbot_shm_action_offset(ACT_FIELD_SELECTORS[field])

    def channel_offset(self, field: str) -> int:
        return self.lib.mcbot_shm_offset(CHANNEL_FIELDS[field][0])

    def control_offset(self, field: str) -> int:
        return self.lib.mcbot_shm_control_offset(CONTROL_FIELDS[field])

    def live_channels(self) -> int:
        return self.lib.mcbot_shm_live_channels()

    # -- lifecycle -----------------------------------------------------------

    def process_token(self, salt: int = 0) -> int:
        return self.lib.mcbot_shm_process_token(salt)

    def create(self, token: int, obs_slots: int, act_slots: int) -> int:
        return self.lib.mcbot_shm_create(token, obs_slots, act_slots)

    def open(self, token: int) -> int:
        return self.lib.mcbot_shm_open(token)

    def destroy(self, channel: int) -> int:
        return self.lib.mcbot_shm_destroy(channel)

    def unlink(self, token: int) -> int:
        return self.lib.mcbot_shm_unlink(token)

    def last_error(self) -> int:
        return self.lib.mcbot_shm_last_error()

    # -- channel facts -------------------------------------------------------

    def status(self, channel: int) -> int:
        return self.lib.mcbot_shm_status(channel)

    def capacity(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_capacity(channel, ring)

    def base_address(self, channel: int) -> int:
        return self.lib.mcbot_shm_base_address(channel)

    # -- frames --------------------------------------------------------------

    def produce_reserve(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_reserve(channel, ring)

    def produce_address(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_address(channel, ring)

    def produce_put(self, channel: int, ring: int, word: int, value: int) -> int:
        return self.lib.mcbot_shm_produce_put(channel, ring, word, value)

    def produce_commit(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_commit(channel, ring)

    def produce_abort(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_abort(channel, ring)

    def consume_ready(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_consume_ready(channel, ring)

    def consume_address(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_consume_address(channel, ring)

    def consume_get(self, channel: int, ring: int, word: int) -> int:
        return self.lib.mcbot_shm_consume_get(channel, ring, word)

    def consume_release(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_consume_release(channel, ring)

    def wait(self, channel: int, ring: int, what: int, timeout_ms: int) -> int:
        return self.lib.mcbot_shm_wait(channel, ring, what, timeout_ms)

    # -- control block -------------------------------------------------------

    def control_get(self, channel: int, field: str) -> int:
        """The sequence-locked read of one control field; 0 when refused
        (unknown field, unpublished header, or a writer held the lock)."""
        return self.lib.mcbot_shm_control_get(channel, CONTROL_FIELDS[field])

    def control_snapshot(self, channel: int) -> tuple:
        """(code, eight words): one consistent view of the whole control block."""
        out = (ctypes.c_uint64 * CONTROL_WORDS)()
        code = self.lib.mcbot_shm_control_snapshot(channel, out)
        return code, list(out)

    def control_begin(self, channel: int) -> int:
        return self.lib.mcbot_shm_control_begin(channel)

    def control_put(self, channel: int, field: str, value: int) -> int:
        return self.lib.mcbot_shm_control_put(channel, CONTROL_FIELDS[field], value)

    def control_commit(self, channel: int) -> int:
        return self.lib.mcbot_shm_control_commit(channel)

    def heartbeat(self, channel: int, tick: int) -> int:
        return self.lib.mcbot_shm_heartbeat(channel, tick)

    # -- raw mapping access, for the tamper cases ----------------------------

    def read_u32(self, address: int) -> int:
        return ctypes.c_uint32.from_address(address).value

    def read_u64(self, address: int) -> int:
        return ctypes.c_uint64.from_address(address).value

    def write_u32(self, address: int, value: int) -> None:
        ctypes.c_uint32.from_address(address).value = value & 0xFFFFFFFF

    def write_u16(self, address: int, value: int) -> None:
        ctypes.c_uint16.from_address(address).value = value & 0xFFFF

    def write_u64(self, address: int, value: int) -> None:
        ctypes.c_uint64.from_address(address).value = value & 0xFFFFFFFFFFFFFFFF

    # -- raw POSIX shm objects, for the malformed-segment cases --------------

    def _raw(self):
        """libc's shm_open, shm_unlink, ftruncate and close, for objects no
        mcbot_shm_* call would ever create."""
        if self._libc is None:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.shm_open.restype = ctypes.c_int
            libc.shm_open.argtypes = [ctypes.c_char_p, ctypes.c_int]
            libc.shm_unlink.restype = ctypes.c_int
            libc.shm_unlink.argtypes = [ctypes.c_char_p]
            libc.ftruncate.restype = ctypes.c_int
            libc.ftruncate.argtypes = [ctypes.c_int, ctypes.c_longlong]
            libc.close.restype = ctypes.c_int
            libc.close.argtypes = [ctypes.c_int]
            self._libc = libc
        return self._libc

    def raw_create(self, token: int, size: int) -> None:
        """Make a shm object of the channel's name with whatever size we like."""
        libc = self._raw()
        name = channel_name(token).encode()
        libc.shm_unlink(name)
        fd = libc.shm_open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        if fd < 0:
            raise ShmError("raw shm_open", IO)
        try:
            if libc.ftruncate(fd, size) != 0:
                raise ShmError("raw ftruncate", IO)
        finally:
            libc.close(fd)

    def raw_unlink(self, token: int) -> None:
        self._raw().shm_unlink(channel_name(token).encode())

# ---- one process's view of a channel --------------------------------------


class Channel:
    """A handle plus the addresses of the header words, for tests and peers."""

    def __init__(self, shm: Shm, token: int, handle: int):
        if handle == 0:
            raise ShmError(f"open({token:#x})", shm.last_error())
        self.shm = shm
        self.token = token
        self.handle = handle
        self.base = 0
        self.obs_slots = 0
        self.act_slots = 0
        self.refresh()

    def refresh(self) -> None:
        self.base = self.shm.base_address(self.handle)
        self.obs_slots = self.shm.capacity(self.handle, RING_OBS)
        self.act_slots = self.shm.capacity(self.handle, RING_ACT)

    def header(self, field: str) -> int:
        """Address of one header word, as a mapping the test may tamper with."""
        return self.base + self.shm.channel_offset(field)

    def control_address(self, field: str) -> int:
        return self.header("control_seq") + 8 * CONTROL_FIELDS[field]

    def close(self) -> int:
        code = self.shm.destroy(self.handle)
        self.handle = 0
        return code

    def __enter__(self) -> "Channel":
        return self

    def __exit__(self, *exc) -> None:
        if self.handle != 0:
            self.close()


def wait_until(predicate, timeout_s: float, step_s: float = 0.001) -> bool:
    """Python-side bounded wait; the C wait() is the primary path, this is for
    conditions only Python can see (a peer's map appearing, a file written)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step_s)
    return predicate()



def code_name(code: int) -> str:
    """The MCBOT_SHM_* name of a result code, for test and peer messages."""
    for name, value in CODES.items():
        if value == code:
            return name
    return "code(%d)" % code


def find_checkout() -> pathlib.Path:
    """The checkout root this module lives in."""
    return ROOT


def load_library(path=None) -> "Shm":
    """Load ffi-thin's channel library with every entry point bound."""
    return Shm(path)

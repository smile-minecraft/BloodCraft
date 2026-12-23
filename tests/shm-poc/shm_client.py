"""ctypes view of ffi-thin's shared-memory channel, for the phase 0 round trip.

Rules this module exists to keep:

  * Python never loads or stores a shared counter itself. Every ordering
    operation goes through the C code (mcbot_shm_ready / wait / next /
    consume / reserve / commit), which uses C11 acquire and release on the same
    counters the Blood side uses. arm64 is weakly ordered and Python has no
    atomics, so touching a counter from here would be an unordered access that
    happens to work until it does not.
  * Only the payload body is accessed from Python, through the address the C
    side returns. That is the zero-copy half: no buffer, no serialisation, no
    syscall per word.
  * The layout numbers below are the same numbers the C header proves with
    _Static_assert. test_contract.py compares them against the compiled
    library, so the two sides cannot drift apart silently.
"""

from __future__ import annotations

import ctypes
import os
import pathlib

# --- layout contract, mirrored from ffi-thin/include/mcbot_shm.h ------------

MAGIC = 0x4D434243
ABI_VERSION = 1
HEADER_BYTES = 320
MAX_SLOTS = 1048576
MAX_SEGMENT_BYTES = 16777536
LINE_BYTES = 64

# Field offsets inside the mapped header.
OFFSETS = {
    "magic": 0,
    "abi_version": 4,
    "header_bytes": 6,
    "obs_slots": 8,
    "act_slots": 12,
    "segment_bytes": 16,
    "obs_offset": 24,
    "act_offset": 32,
    "flags": 40,
    "owner_pid": 44,
    "reserved1": 48,
    "reserved2": 56,
    "obs_head": 64,
    "obs_tail": 128,
    "act_head": 192,
    "act_tail": 256,
}

# Field selectors of mcbot_shm_offset().
FIELD_SELECTORS = {
    "magic": 0,
    "abi_version": 1,
    "header_bytes": 2,
    "obs_slots": 3,
    "act_slots": 4,
    "segment_bytes": 5,
    "obs_offset": 6,
    "act_offset": 7,
    "flags": 8,
    "obs_head": 9,
    "obs_tail": 10,
    "act_head": 11,
    "act_tail": 12,
}

# --- result codes -----------------------------------------------------------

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

CODE_NAMES = {
    OK: "OK",
    FULL: "FULL",
    EMPTY: "EMPTY",
    BAD_HANDLE: "BAD_HANDLE",
    BAD_ARGUMENT: "BAD_ARGUMENT",
    NO_SEGMENT: "NO_SEGMENT",
    BAD_MAGIC: "BAD_MAGIC",
    BAD_VERSION: "BAD_VERSION",
    BAD_SIZE: "BAD_SIZE",
    IO: "IO",
    WRONG_ROLE: "WRONG_ROLE",
    CORRUPT: "CORRUPT",
    NOT_PUBLISHED: "NOT_PUBLISHED",
    BUSY: "BUSY",
}

RING_OBS = 0
RING_ACT = 1
WAIT_READY = 0
WAIT_SPACE = 1

# Frame kinds of the words the round trip carries (tools/codegen/spec).
FRAME_OBSERVATION_ID = 2
FRAME_ACTION_ID = 3
PAYLOAD_MASK = 0x0000FFFFFFFFFFFF
# The peer's only transformation: it proves the payload came back, not just
# the sequence number.
ECHO_XOR = 0x0000AAAAAAAAAAAA


def code_name(code: int) -> str:
    return CODE_NAMES.get(code, "UNKNOWN")


class ShmError(RuntimeError):
    """A refusal from ffi-thin, carrying the MCBOT_SHM_* code it returned."""

    def __init__(self, what: str, code: int) -> None:
        super().__init__(f"{what}: {code_name(code)} ({code})")
        self.code = code


def find_checkout(start: pathlib.Path | None = None) -> pathlib.Path:
    current = (start or pathlib.Path(__file__)).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "ffi-thin" / "include" / "mcbot_shm.h").is_file():
            return candidate
    raise FileNotFoundError("could not locate the checkout: no ffi-thin/include/mcbot_shm.h above this file")


def library_path() -> pathlib.Path:
    configured = os.environ.get("MCBOT_SHM_LIB")
    if configured:
        return pathlib.Path(configured)
    checkout = find_checkout()
    suffix = "dylib" if os.uname().sysname == "Darwin" else "so"
    return checkout / "build" / "ffi-thin" / f"libmcbot.{suffix}"


def load_library(path: pathlib.Path | None = None) -> ctypes.CDLL:
    target = path or library_path()
    if not target.is_file():
        raise ShmError(f"shared library {target} is missing; run 'make ffi-thin-lib'", IO)
    library = ctypes.CDLL(str(target))
    u64 = ctypes.c_uint64
    i32 = ctypes.c_int32
    i64 = ctypes.c_int64
    u32 = ctypes.c_uint32

    def bind(name: str, restype: object, argtypes: list[object]) -> None:
        function = getattr(library, name)
        function.restype = restype
        function.argtypes = argtypes

    bind("mcbot_shm_create", u64, [u64, u64, u64])
    bind("mcbot_shm_open", u64, [u64])
    bind("mcbot_shm_destroy", i32, [i64])
    bind("mcbot_shm_unlink", i32, [u64])
    bind("mcbot_shm_last_error", i32, [])
    bind("mcbot_shm_push", i32, [i64, i32, u64])
    bind("mcbot_shm_pop", u64, [i64, i32])
    bind("mcbot_shm_reserve", u64, [i64, i32])
    bind("mcbot_shm_commit", i32, [i64, i32])
    bind("mcbot_shm_next", u64, [i64, i32])
    bind("mcbot_shm_consume", i32, [i64, i32])
    bind("mcbot_shm_ready", i32, [i64, i32])
    bind("mcbot_shm_wait", i32, [i64, i32, i32, u64])
    bind("mcbot_shm_capacity", u64, [i64, i32])
    bind("mcbot_shm_live_channels", u64, [])
    bind("mcbot_shm_status", i32, [i64])
    bind("mcbot_shm_base_address", u64, [i64])
    bind("mcbot_shm_magic", u32, [])
    bind("mcbot_shm_channel_abi_version", u32, [])
    bind("mcbot_shm_header_bytes", u64, [])
    bind("mcbot_shm_channel_size", u64, [])
    bind("mcbot_shm_offset", i64, [i32])
    return library


# --- zero-copy body access --------------------------------------------------

def read_word(address: int) -> int:
    """Reads one mapped word in place: no copy, no buffer, no syscall."""
    return ctypes.c_uint64.from_address(address).value


def write_word(address: int, value: int) -> None:
    """Writes one mapped word in place."""
    ctypes.c_uint64.from_address(address).value = value


def numpy_witness() -> str | None:
    """Returns None when numpy can read a mapped word, else the reason it cannot.

    numpy is optional: it is only a second, independent witness that the body is
    addressed in place. The round trip never depends on it, and a missing or
    unusable numpy is reported as such instead of being counted as evidence.
    """
    try:
        import numpy  # noqa: PLC0415 - optional, imported on purpose
    except ImportError as error:
        return f"absent ({error})"
    probe = (ctypes.c_uint64 * 1)(0x1122334455667788)
    address = ctypes.addressof(probe)
    try:
        if read_word_numpy(address) != 0x1122334455667788:
            return "unusable (numpy view disagreed with a known word)"
    except Exception as error:  # noqa: BLE001 - any numpy failure means no witness
        return f"unusable ({type(error).__name__}: {error})"
    return None


def read_word_numpy(address: int) -> int:
    """Same read through a zero-copy numpy view of the same mapped word."""
    import numpy  # noqa: PLC0415 - optional dependency, imported on purpose

    view = numpy.ctypeslib.as_array((ctypes.c_uint64 * 1).from_address(address))
    return int(view[0])


def frame_word(kind: int, payload: int) -> int:
    return ((kind & 0xFFFF) << 48) | (payload & PAYLOAD_MASK)


def frame_kind(word: int) -> int:
    return (word >> 48) & 0xFFFF


def frame_payload(word: int) -> int:
    return word & PAYLOAD_MASK


class Channel:
    """One process's handle on a channel, with the role ffi-thin gave it.

    create() -> obs producer / act consumer (the owner, unlinks on destroy)
    open()   -> obs consumer / act producer (the peer)
    """

    def __init__(self, library: ctypes.CDLL, handle: int, role: str) -> None:
        self.library = library
        self.handle = handle
        self.role = role

    # -- lifecycle ---------------------------------------------------------

    @classmethod
    def create(cls, library: ctypes.CDLL, token: int, obs_slots: int, act_slots: int) -> "Channel":
        handle = library.mcbot_shm_create(token, obs_slots, act_slots)
        if handle == 0:
            raise ShmError(f"create(token={token})", library.mcbot_shm_last_error())
        return cls(library, int(handle), "creator")

    @classmethod
    def open(cls, library: ctypes.CDLL, token: int) -> "Channel":
        handle = library.mcbot_shm_open(token)
        if handle == 0:
            raise ShmError(f"open(token={token})", library.mcbot_shm_last_error())
        return cls(library, int(handle), "peer")

    def destroy(self) -> int:
        code = int(self.library.mcbot_shm_destroy(self.handle))
        self.handle = 0
        return code

    # -- sends and receives ------------------------------------------------

    def send(self, ring: int, word: int) -> None:
        """Zero-copy send: reserve the slot, write the body, publish it."""
        address = int(self.library.mcbot_shm_reserve(self.handle, ring))
        if address == 0:
            raise ShmError(f"reserve(ring={ring})", int(self.library.mcbot_shm_status(self.handle)))
        write_word(address, word)
        code = int(self.library.mcbot_shm_commit(self.handle, ring))
        if code != OK:
            raise ShmError("commit", code)

    def send_wait(self, ring: int, word: int, timeout_ms: int) -> None:
        """Zero-copy send that waits for room, bounded by timeout_ms."""
        import time

        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            address = int(self.library.mcbot_shm_reserve(self.handle, ring))
            if address != 0:
                write_word(address, word)
                code = int(self.library.mcbot_shm_commit(self.handle, ring))
                if code != OK:
                    raise ShmError("commit", code)
                return
            waited = int(self.library.mcbot_shm_wait(self.handle, ring, WAIT_SPACE, 5))
            if waited < 0:
                raise ShmError("wait(space)", waited)
            if time.monotonic() >= deadline:
                raise TimeoutError(f"no room on ring {ring} within {timeout_ms} ms")

    def receive(self, ring: int, timeout_ms: int) -> int:
        """Zero-copy receive: wait, read the mapped word, release the slot."""
        waited = int(self.library.mcbot_shm_wait(self.handle, ring, WAIT_READY, timeout_ms))
        if waited == 0:
            raise TimeoutError(f"no word on ring {ring} within {timeout_ms} ms")
        if waited < 0:
            raise ShmError("wait", waited)
        address = int(self.library.mcbot_shm_next(self.handle, ring))
        if address == 0:
            raise ShmError(f"next(ring={ring})", int(self.library.mcbot_shm_status(self.handle)))
        word = read_word(address)
        code = int(self.library.mcbot_shm_consume(self.handle, ring))
        if code != OK:
            raise ShmError("consume", code)
        return word

    def try_receive(self, ring: int) -> int | None:
        ready = int(self.library.mcbot_shm_ready(self.handle, ring))
        if ready < 0:
            raise ShmError(f"ready(ring={ring})", ready)
        if ready == 0:
            return None
        address = int(self.library.mcbot_shm_next(self.handle, ring))
        if address == 0:
            raise ShmError(f"next(ring={ring})", int(self.library.mcbot_shm_status(self.handle)))
        word = read_word(address)
        code = int(self.library.mcbot_shm_consume(self.handle, ring))
        if code != OK:
            raise ShmError("consume", code)
        return word

    # -- introspection -----------------------------------------------------

    def capacity(self, ring: int) -> int:
        return int(self.library.mcbot_shm_capacity(self.handle, ring))

    def base_address(self) -> int:
        return int(self.library.mcbot_shm_base_address(self.handle))

    def status(self) -> int:
        return int(self.library.mcbot_shm_status(self.handle))


def open_with_retry(
    library: ctypes.CDLL,
    token: int,
    timeout_ms: int,
    sleep_ms: float = 1.0,
) -> Channel:
    """Attaches to a channel, waiting at most timeout_ms for the creator.

    A missing segment and a not-yet-published header are the two states a
    creator passes through, so both retry; every other refusal (wrong magic,
    wrong version, wrong size) is a hard error reported with its code.
    """
    import time

    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        handle = int(library.mcbot_shm_open(token))
        if handle != 0:
            return Channel(library, handle, "peer")
        code = int(library.mcbot_shm_last_error())
        if code not in (NO_SEGMENT, NOT_PUBLISHED):
            raise ShmError(f"open(token={token})", code)
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"no published segment for token {token} within {timeout_ms} ms (last: {code_name(code)})"
            )
        time.sleep(sleep_ms / 1000.0)

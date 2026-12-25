"""A shared-memory channel handle and typed ring operations.

ShmChannel wraps one libmcbot handle. The creator (the Blood core) owns the
obs producer side, the act consumer side and the sequence-locked control
block; a peer (the Python policy) owns the obs consumer side and the act
producer side. Every counter access, wait, reserve, commit, acquire and
release is a call into ffi-thin's C library so the ordering stays in C; this
class only adds the attach retry window (NO_SEGMENT and NOT_PUBLISHED are
transient while the creator sets the segment up) and readable Python wrappers.
"""

from __future__ import annotations

import ctypes
import math
import time

from . import abi
from .library import ShmError, ShmTimeoutError, ShmLibrary, load_library


class ShmChannel:
    """One mapped McShmChannel, plus the C calls that move its rings."""

    def __init__(self, library: ShmLibrary, handle: int, *, creator: bool, token: int | None = None):
        if handle == 0:
            raise ShmError("bind channel handle", abi.BAD_HANDLE)
        self.library = library
        self.handle = int(handle)
        self.creator = bool(creator)
        self.token = token
        self._base = library.base_address(self.handle)
        self._obs_slots = library.capacity(self.handle, abi.RING_OBS)
        self._act_slots = library.capacity(self.handle, abi.RING_ACT)
        if self._base == 0 or self._obs_slots == 0 or self._act_slots == 0:
            code = library.status(self.handle)
            library.destroy(self.handle)
            self.handle = 0
            raise ShmError("describe channel geometry", code)

    # -- lifecycle ------------------------------------------------------------

    @classmethod
    def create(
        cls,
        token: int,
        obs_slots: int = 16,
        act_slots: int = 16,
        *,
        library: ShmLibrary | None = None,
    ) -> "ShmChannel":
        """Create the segment as its creator (obs producer, act consumer)."""
        lib = library or load_library()
        handle = lib.create(token, obs_slots, act_slots)
        if handle == 0:
            raise ShmError(f"create(token={token:#x})", lib.last_error())
        return cls(lib, handle, creator=True, token=token)

    @classmethod
    def attach(
        cls,
        token: int,
        *,
        timeout_ms: int = 20000,
        poll_s: float = 0.001,
        library: ShmLibrary | None = None,
    ) -> "ShmChannel":
        """Attach to a creator's segment, retrying NO_SEGMENT/NOT_PUBLISHED.

        Anything else (bad magic, bad version, bad size, busy) is a refusal
        and is raised at once rather than waited out.
        """
        lib = library or load_library()
        deadline = time.monotonic() + timeout_ms / 1000.0
        while True:
            handle = lib.open(token)
            if handle != 0:
                return cls(lib, handle, creator=False, token=token)
            code = lib.last_error()
            if code not in abi.ATTACH_RETRY_CODES:
                raise ShmError(f"open(token={token:#x})", code)
            if time.monotonic() >= deadline:
                raise ShmError(f"open(token={token:#x}) within {timeout_ms} ms", code)
            time.sleep(poll_s)

    open = attach

    @classmethod
    def attach_name(
        cls,
        name: str,
        *,
        timeout_ms: int = 20000,
        poll_s: float = 0.001,
        library: ShmLibrary | None = None,
    ) -> "ShmChannel":
        """Attach to the segment named by --shm NAME (FNV-1a 64-bit token)."""
        return cls.attach(
            abi.token_from_name(name),
            timeout_ms=timeout_ms,
            poll_s=poll_s,
            library=library,
        )

    def close(self) -> int:
        """Unmap this handle (the creator also unlinks the segment)."""
        if self.handle == 0:
            return abi.OK
        handle = self.handle
        self.handle = 0
        return self.library.destroy(handle)

    def __enter__(self) -> "ShmChannel":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- geometry and header facts -------------------------------------------

    _HEADER_FIELD_CTYPES = {
        2: ctypes.c_uint16,
        4: ctypes.c_uint32,
        8: ctypes.c_uint64,
    }

    @property
    def base_address(self) -> int:
        """Address of the mapping base, in this process."""
        return self._base

    @property
    def obs_slots(self) -> int:
        return self._obs_slots

    @property
    def act_slots(self) -> int:
        return self._act_slots

    @property
    def role(self) -> str:
        return "creator" if self.creator else "peer"

    def header_field(self, field: str) -> int:
        """Read one header field at the width its C struct member declares.

        The header packs 16-, 32- and 64-bit members next to each other
        (obs_slots and act_slots share one 64-bit word at offset 8), so a
        field must be loaded with its own declared width; a 64-bit load of a
        32-bit member would read the neighbour's bytes into the high half.
        """
        if field not in abi.CHANNEL_FIELD_BYTES:
            raise KeyError(f"unknown channel field {field!r}")
        offset = self.library.channel_offset(field)
        if offset < 0:
            raise KeyError(f"unknown channel field {field!r}")
        ctype = self._HEADER_FIELD_CTYPES[abi.CHANNEL_FIELD_BYTES[field]]
        return ctype.from_address(self._base + offset).value

    @property
    def segment_bytes(self) -> int:
        return self.header_field("segment_bytes")

    @property
    def obs_offset(self) -> int:
        return self.header_field("obs_offset")

    @property
    def act_offset(self) -> int:
        return self.header_field("act_offset")

    def contains_address(self, address: int) -> bool:
        """True when address falls inside this handle's mapped segment."""
        return self._base <= address < self._base + self.segment_bytes

    # -- producer side --------------------------------------------------------

    def reserve(self, ring: int, *, timeout_ms: int | float | None = None) -> int:
        """Reserve the next slot of a ring this handle produces.

        Returns the slot address for a zero-copy writer. A full ring is waited
        out with the C wait() up to timeout_ms; without a timeout it raises.
        """
        deadline = None if timeout_ms is None else time.monotonic() + float(timeout_ms) / 1000.0
        while True:
            code = self.library.produce_reserve(self.handle, ring)
            if code == abi.OK:
                address = self.library.produce_address(self.handle, ring)
                if address == 0:
                    raise ShmError(f"produce_address(ring={ring})", abi.BAD_ARGUMENT)
                return address
            if code != abi.FULL:
                raise ShmError(f"produce_reserve(ring={ring})", code)
            if deadline is None:
                raise ShmError(f"produce_reserve(ring={ring})", abi.FULL)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ShmTimeoutError(f"produce_reserve(ring={ring}) timed out after {timeout_ms} ms")
            wait_ms = max(1, math.ceil(remaining * 1000.0))
            waited = self.library.wait(self.handle, ring, abi.WAIT_SPACE, wait_ms)
            if waited < 0:
                raise ShmError(f"wait(space, ring={ring})", waited)

    def put_word(self, ring: int, word: int, value: int) -> None:
        code = self.library.produce_put(self.handle, ring, word, value & abi.UINT64_MASK)
        if code != abi.OK:
            raise ShmError(f"produce_put(ring={ring}, word={word})", code)

    def commit(self, ring: int) -> None:
        """Publish the reserved slot (release store of the head counter)."""
        code = self.library.produce_commit(self.handle, ring)
        if code != abi.OK:
            raise ShmError(f"produce_commit(ring={ring})", code)

    def abort(self, ring: int) -> None:
        """Drop the reservation without publishing it."""
        code = self.library.produce_abort(self.handle, ring)
        if code != abi.OK:
            raise ShmError(f"produce_abort(ring={ring})", code)

    # -- consumer side --------------------------------------------------------

    def ready(self, ring: int) -> bool:
        """True when the consumed ring has a frame waiting."""
        code = self.library.consume_ready(self.handle, ring)
        if code < 0:
            raise ShmError(f"consume_ready(ring={ring})", code)
        return code == 1

    def consume_address(self, ring: int) -> int:
        """Address of the frame waiting to be consumed, or 0 when empty."""
        return self.library.consume_address(self.handle, ring)

    def consume_word(self, ring: int, word: int) -> int:
        return self.library.consume_get(self.handle, ring, word)

    def release(self, ring: int) -> None:
        """Retire the frame at the head (release store of the tail counter)."""
        code = self.library.consume_release(self.handle, ring)
        if code != abi.OK:
            raise ShmError(f"consume_release(ring={ring})", code)

    # -- bounded waiting ------------------------------------------------------

    def wait(self, ring: int, what: int, timeout_ms: int) -> bool:
        """Wait up to timeout_ms for READY or SPACE; True when it holds."""
        code = self.library.wait(self.handle, ring, what, timeout_ms)
        if code < 0:
            raise ShmError(f"wait(what={what}, ring={ring})", code)
        return code == 1

    def wait_ready(self, ring: int, timeout_ms: int) -> bool:
        return self.wait(ring, abi.WAIT_READY, timeout_ms)

    def wait_space(self, ring: int, timeout_ms: int) -> bool:
        return self.wait(ring, abi.WAIT_SPACE, timeout_ms)

    # -- control block --------------------------------------------------------

    def heartbeat(self, tick: int) -> None:
        """Creator: record the core heartbeat in one seqlock update."""
        code = self.library.heartbeat(self.handle, int(tick))
        if code != abi.OK:
            raise ShmError("heartbeat", code)

    def control_get(self, field: str) -> int:
        return self.library.control_get(self.handle, field)

    def control_snapshot(self) -> dict[str, int]:
        """One consistent sequence-locked read of the whole control block."""
        code, snapshot = self.library.control_snapshot(self.handle)
        if code != abi.OK:
            raise ShmError("control_snapshot", code)
        return snapshot

    def record_control(self, **values: int) -> None:
        """Creator: write several control words as one seqlock update."""
        code = self.library.control_begin(self.handle)
        if code != abi.OK:
            raise ShmError("control_begin", code)
        for field, value in values.items():
            if field not in abi.CONTROL_FIELDS or field == "seq":
                self.library.control_commit(self.handle)
                raise KeyError(f"{field!r} is not a writable control field")
            code = self.library.control_put(self.handle, field, int(value))
            if code != abi.OK:
                self.library.control_commit(self.handle)
                raise ShmError(f"control_put({field})", code)
        code = self.library.control_commit(self.handle)
        if code != abi.OK:
            raise ShmError("control_commit", code)

    def status(self) -> int:
        return self.library.status(self.handle)

    def __repr__(self) -> str:
        return (
            f"ShmChannel(role={self.role}, token={self.token}, handle={self.handle}, "
            f"obs_slots={self._obs_slots}, act_slots={self._act_slots})"
        )

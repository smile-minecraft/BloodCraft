#!/usr/bin/env python3
"""Negative cases for the shared-memory channel: a header rewritten from outside.

Review finding this exists to keep fixed: push/pop used to trust the capacities
in the shared header, so a peer that raised them made the writer run past the
end of the ring (observed on the 2043rd word) and a peer that zeroed them made
the reader divide by zero. ffi-thin now validates the geometry once at
create/open, caches it per process and treats the head and tail counters as
untrusted on every access.

Each case below maps a live segment, rewrites a header word *from outside the
protocol* (a plain ctypes store into the mapping, which is exactly what a
hostile or buggy third process can do) and then asserts that ffi-thin refuses
with a code instead of touching memory it does not own. The canary case proves
the absence of an out-of-bounds write, not just the presence of an error code.
"""

from __future__ import annotations

import _posixshmem
import ctypes
import os
import subprocess
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import shm_client as shm  # noqa: E402

# Unique per process, so parallel checkouts never share a segment name.
TOKEN_BASE = (os.getpid() << 32) | 0x6D636279


def _base(library: ctypes.CDLL, channel: shm.Channel) -> int:
    base = channel.base_address()
    if base == 0:
        raise shm.ShmError("base_address", shm.BAD_HANDLE)
    return base


def _write_u16(library: ctypes.CDLL, channel: shm.Channel, field: str, value: int) -> None:
    ctypes.c_uint16.from_address(_base(library, channel) + shm.OFFSETS[field]).value = value


def _write_u32(library: ctypes.CDLL, channel: shm.Channel, field: str, value: int) -> None:
    ctypes.c_uint32.from_address(_base(library, channel) + shm.OFFSETS[field]).value = value


def _write_u64(library: ctypes.CDLL, channel: shm.Channel, field: str, value: int) -> None:
    ctypes.c_uint64.from_address(_base(library, channel) + shm.OFFSETS[field]).value = value


def _fill(library: ctypes.CDLL, channel: shm.Channel, ring: int, count: int) -> int:
    """Pushes count words (1..count); returns the last code it saw."""
    code = shm.OK
    for value in range(1, count + 1):
        code = int(library.mcbot_shm_push(channel.handle, ring, value))
        if code != shm.OK:
            break
    return code


def _pair(library: ctypes.CDLL, token: int, slots: int) -> tuple[shm.Channel, shm.Channel]:
    creator = shm.Channel.create(library, token, slots, slots)
    peer = shm.Channel.open(library, token)
    return creator, peer


def _destroy(*channels: shm.Channel) -> None:
    for channel in channels:
        if channel.handle != 0:
            channel.destroy()


def case_capacity_zeroed(library: ctypes.CDLL) -> tuple[bool, str]:
    """obs_slots = 0 must not divide by zero or let one more word through."""
    creator, peer = _pair(library, TOKEN_BASE + 1, 8)
    try:
        if _fill(library, creator, shm.RING_OBS, 8) != shm.OK:
            return False, "could not fill the ring"
        if int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 99)) != shm.FULL:
            return False, "the ninth push should be FULL"
        _write_u32(library, creator, "obs_slots", 0)
        code = int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 99))
        if code != shm.FULL:
            return False, f"a zeroed capacity let a push through: {shm.code_name(code)}"
        cached = int(library.mcbot_shm_capacity(creator.handle, shm.RING_OBS))
        if cached != 8:
            return False, f"the cached capacity changed to {cached}"
        drained = []
        for _ in range(8):
            word = int(library.mcbot_shm_pop(peer.handle, shm.RING_OBS))
            if word == 0:
                return False, "the peer could not drain the ring after the tamper"
            drained.append(word)
        if drained != list(range(1, 9)):
            return False, f"drained words changed: {drained}"
        return True, "zeroed capacity: no divide by zero, cached capacity still 8, ring drained in order"
    finally:
        _destroy(peer, creator)


def case_capacity_huge(library: ctypes.CDLL) -> tuple[bool, str]:
    """A raised capacity must not write past the obs ring into the act ring."""
    creator, peer = _pair(library, TOKEN_BASE + 2, 8)
    try:
        canary_address = int(library.mcbot_shm_reserve(peer.handle, shm.RING_ACT))
        if canary_address == 0:
            return False, "could not reserve the canary slot"
        canary = 0x0C0FFEE0DEADBEEF
        shm.write_word(canary_address, canary)
        if _fill(library, creator, shm.RING_OBS, 8) != shm.OK:
            return False, "could not fill the ring"
        _write_u32(library, creator, "obs_slots", 0xFFFFFFFF)
        code = int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 99))
        if code != shm.FULL:
            return False, f"a raised capacity let a push through: {shm.code_name(code)}"
        if shm.read_word(canary_address) != canary:
            return False, "the tampered push overwrote the neighbouring act slot"
        return True, "raised capacity: push still FULL, act-ring canary untouched"
    finally:
        _destroy(peer, creator)


def case_head_huge(library: ctypes.CDLL) -> tuple[bool, str]:
    """A garbage head counter must be refused, not turned into an index."""
    creator, peer = _pair(library, TOKEN_BASE + 3, 8)
    try:
        if _fill(library, creator, shm.RING_OBS, 1) != shm.OK:
            return False, "could not push one word"
        _write_u64(library, creator, "obs_head", 0xFFFFFFFFFFFFFFFF)
        code = int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 99))
        if code != shm.CORRUPT:
            return False, f"push with a garbage head returned {shm.code_name(code)}"
        ready = int(library.mcbot_shm_ready(peer.handle, shm.RING_OBS))
        if ready != shm.CORRUPT:
            return False, f"ready with a garbage head returned {shm.code_name(ready)}"
        if int(library.mcbot_shm_next(peer.handle, shm.RING_OBS)) != 0:
            return False, "next handed out an address for a garbage head"
        if int(library.mcbot_shm_pop(peer.handle, shm.RING_OBS)) != 0:
            return False, "pop returned a word for a garbage head"
        return True, "garbage head: push, ready, next and pop all refuse with CORRUPT"
    finally:
        _destroy(peer, creator)


def case_head_gap(library: ctypes.CDLL) -> tuple[bool, str]:
    """More words in flight than the ring holds is corrupt, not a wrapped index."""
    creator, peer = _pair(library, TOKEN_BASE + 4, 4)
    try:
        if _fill(library, creator, shm.RING_OBS, 2) != shm.OK:
            return False, "could not push two words"
        _write_u64(library, creator, "obs_head", 7)
        code = int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 99))
        if code != shm.CORRUPT:
            return False, f"push with an oversized gap returned {shm.code_name(code)}"
        ready = int(library.mcbot_shm_ready(peer.handle, shm.RING_OBS))
        if ready != shm.CORRUPT:
            return False, f"ready with an oversized gap returned {shm.code_name(ready)}"
        return True, "oversized gap: push and ready refuse with CORRUPT"
    finally:
        _destroy(peer, creator)


def case_tail_ahead(library: ctypes.CDLL) -> tuple[bool, str]:
    """A tail past the head is corrupt on both sides."""
    creator, peer = _pair(library, TOKEN_BASE + 5, 8)
    try:
        if _fill(library, creator, shm.RING_OBS, 1) != shm.OK:
            return False, "could not push one word"
        _write_u64(library, creator, "obs_tail", 5)
        code = int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 99))
        if code != shm.CORRUPT:
            return False, f"push with tail ahead of head returned {shm.code_name(code)}"
        ready = int(library.mcbot_shm_ready(peer.handle, shm.RING_OBS))
        if ready != shm.CORRUPT:
            return False, f"ready with tail ahead of head returned {shm.code_name(ready)}"
        return True, "tail ahead of head: push and ready refuse with CORRUPT"
    finally:
        _destroy(peer, creator)


def case_magic_rewritten(library: ctypes.CDLL) -> tuple[bool, str]:
    """A rewritten magic is refused on the live handle and on a fresh open."""
    creator, peer = _pair(library, TOKEN_BASE + 6, 8)
    try:
        _write_u32(library, creator, "magic", 0xDEADBEEF)
        code = int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 1))
        if code != shm.BAD_MAGIC:
            return False, f"push after a rewritten magic returned {shm.code_name(code)}"
        status = int(library.mcbot_shm_status(creator.handle))
        if status != shm.BAD_MAGIC:
            return False, f"status after a rewritten magic returned {shm.code_name(status)}"
        handle = int(library.mcbot_shm_open(TOKEN_BASE + 6))
        if handle != 0:
            library.mcbot_shm_destroy(handle)
            return False, "open accepted a rewritten magic"
        last = int(library.mcbot_shm_last_error())
        if last != shm.BAD_MAGIC:
            return False, f"open reported {shm.code_name(last)} for a rewritten magic"
        return True, "rewritten magic: push, status and open all refuse with BAD_MAGIC"
    finally:
        _destroy(peer, creator)


def case_version_mismatch(library: ctypes.CDLL) -> tuple[bool, str]:
    """A header from another ABI revision is a clear BAD_VERSION, not a hang."""
    creator, peer = _pair(library, TOKEN_BASE + 7, 8)
    try:
        _write_u16(library, creator, "abi_version", 99)
        handle = int(library.mcbot_shm_open(TOKEN_BASE + 7))
        if handle != 0:
            library.mcbot_shm_destroy(handle)
            return False, "open accepted an unknown ABI revision"
        last = int(library.mcbot_shm_last_error())
        if last != shm.BAD_VERSION:
            return False, f"open reported {shm.code_name(last)} for a wrong version"
        return True, "wrong abi_version: open refuses with BAD_VERSION"
    finally:
        _destroy(peer, creator)


def case_size_mismatch(library: ctypes.CDLL) -> tuple[bool, str]:
    """Geometry that no longer matches the segment is a clear BAD_SIZE."""
    creator, peer = _pair(library, TOKEN_BASE + 8, 8)
    try:
        _write_u32(library, creator, "act_slots", 7)
        handle = int(library.mcbot_shm_open(TOKEN_BASE + 8))
        if handle != 0:
            library.mcbot_shm_destroy(handle)
            return False, "open accepted a geometry that does not fit the segment"
        last = int(library.mcbot_shm_last_error())
        if last != shm.BAD_SIZE:
            return False, f"open reported {shm.code_name(last)} for a stale geometry"
        _write_u32(library, creator, "act_slots", 8)
        _write_u64(library, creator, "segment_bytes", 999999)
        handle = int(library.mcbot_shm_open(TOKEN_BASE + 8))
        if handle != 0:
            library.mcbot_shm_destroy(handle)
            return False, "open accepted a segment_bytes that does not match the mapping"
        last = int(library.mcbot_shm_last_error())
        if last != shm.BAD_SIZE:
            return False, f"open reported {shm.code_name(last)} for a wrong segment_bytes"
        return True, "wrong slots or segment_bytes: open refuses with BAD_SIZE"
    finally:
        _destroy(peer, creator)


def case_not_published(library: ctypes.CDLL) -> tuple[bool, str]:
    """A creator that has not published its header yet is retried, not fatal."""
    creator, peer = _pair(library, TOKEN_BASE + 9, 8)
    try:
        _write_u32(library, creator, "magic", 0)
        handle = int(library.mcbot_shm_open(TOKEN_BASE + 9))
        if handle != 0:
            library.mcbot_shm_destroy(handle)
            return False, "open accepted an unpublished header"
        last = int(library.mcbot_shm_last_error())
        if last != shm.NOT_PUBLISHED:
            return False, f"open reported {shm.code_name(last)} for an unpublished header"
        return True, "unpublished header: open reports NOT_PUBLISHED so a peer can retry"
    finally:
        _destroy(peer, creator)


def case_zero_word_and_roles(library: ctypes.CDLL) -> tuple[bool, str]:
    """0 is never a word, and a handle may only touch the rings it owns."""
    creator, peer = _pair(library, TOKEN_BASE + 10, 4)
    try:
        if int(library.mcbot_shm_push(creator.handle, shm.RING_OBS, 0)) != shm.BAD_ARGUMENT:
            return False, "push accepted the 0 sentinel"
        if int(library.mcbot_shm_push(creator.handle, shm.RING_ACT, 1)) != shm.WRONG_ROLE:
            return False, "the creator pushed on the act ring"
        if int(library.mcbot_shm_ready(creator.handle, shm.RING_OBS)) != shm.WRONG_ROLE:
            return False, "the creator consumed its own obs ring"
        if int(library.mcbot_shm_push(peer.handle, shm.RING_OBS, 1)) != shm.WRONG_ROLE:
            return False, "the peer pushed on the obs ring"
        return True, "0 refused as a word; both handles refused on the other ring"
    finally:
        _destroy(peer, creator)


def case_absent_segment(library: ctypes.CDLL) -> tuple[bool, str]:
    """An absent segment is NO_SEGMENT for open and unlink, never a hang."""
    token = TOKEN_BASE + 11
    library.mcbot_shm_unlink(token)
    handle = int(library.mcbot_shm_open(token))
    if handle != 0:
        library.mcbot_shm_destroy(handle)
        return False, "open found a segment that was never created"
    last = int(library.mcbot_shm_last_error())
    if last != shm.NO_SEGMENT:
        return False, f"open reported {shm.code_name(last)} for an absent segment"
    if int(library.mcbot_shm_unlink(token)) != shm.NO_SEGMENT:
        return False, "unlink did not report NO_SEGMENT for an absent segment"
    return True, "absent segment: open and unlink both report NO_SEGMENT"


def case_live_owner_is_not_replaced(library: ctypes.CDLL) -> tuple[bool, str]:
    """A second create() on a live channel is BUSY and leaves the first intact."""
    token = TOKEN_BASE + 12
    creator, peer = _pair(library, token, 4)
    try:
        second = int(library.mcbot_shm_create(token, 4, 4))
        if second != 0:
            library.mcbot_shm_destroy(second)
            return False, "a second create() took over a live segment"
        last = int(library.mcbot_shm_last_error())
        if last != shm.BUSY:
            return False, f"the second create() reported {shm.code_name(last)}"
        again = shm.Channel.open(library, token)
        again.destroy()
        return True, "live owner: second create() reports BUSY, first segment still opens"
    finally:
        _destroy(peer, creator)


def case_dead_owner_is_reclaimed(library: ctypes.CDLL) -> tuple[bool, str]:
    """A segment left by a process that exited without destroy() is replaced."""
    token = TOKEN_BASE + 13
    child = (
        "import os, sys; sys.path.insert(0, sys.argv[1]); import shm_client as shm;"
        "lib = shm.load_library(); shm.Channel.create(lib, int(sys.argv[2]), 4, 4); os._exit(0)"
    )
    here = os.path.dirname(os.path.abspath(__file__))
    subprocess.run([sys.executable, "-c", child, here, str(token)], check=True, timeout=30)
    creator = int(library.mcbot_shm_create(token, 4, 4))
    if creator == 0:
        last = int(library.mcbot_shm_last_error())
        library.mcbot_shm_unlink(token)
        return False, f"a dead owner's segment was not reclaimed: {shm.code_name(last)}"
    library.mcbot_shm_destroy(creator)
    return True, "dead owner: the abandoned segment is replaced"


def case_unsized_object(library: ctypes.CDLL) -> tuple[bool, str]:
    """shm_open before ftruncate is a state to retry, not a size error."""
    token = TOKEN_BASE + 14
    name = f"/mcb2_{token:016x}"
    os.close(_posixshmem.shm_open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600))
    try:
        handle = int(library.mcbot_shm_open(token))
        if handle != 0:
            library.mcbot_shm_destroy(handle)
            return False, "open accepted an unsized object"
        last = int(library.mcbot_shm_last_error())
        if last != shm.NOT_PUBLISHED:
            return False, f"open reported {shm.code_name(last)} for an unsized object"
        if int(library.mcbot_shm_create(token, 4, 4)) != 0:
            return False, "create() replaced an object whose owner it cannot know"
        return True, "unsized object: open says retry, create() leaves it alone"
    finally:
        library.mcbot_shm_unlink(token)


CASES = [
    ("capacity zeroed", case_capacity_zeroed),
    ("capacity raised above the segment", case_capacity_huge),
    ("head counter garbage", case_head_huge),
    ("head to tail gap larger than the ring", case_head_gap),
    ("tail ahead of head", case_tail_ahead),
    ("magic rewritten", case_magic_rewritten),
    ("abi version mismatch", case_version_mismatch),
    ("size mismatch", case_size_mismatch),
    ("header not published yet", case_not_published),
    ("zero word and wrong roles", case_zero_word_and_roles),
    ("absent segment", case_absent_segment),
    ("live owner is not replaced", case_live_owner_is_not_replaced),
    ("dead owner is reclaimed", case_dead_owner_is_reclaimed),
    ("unsized object", case_unsized_object),
]


def run(library: ctypes.CDLL) -> list[tuple[str, bool, str]]:
    results: list[tuple[str, bool, str]] = []
    for name, function in CASES:
        try:
            passed, detail = function(library)
        except Exception as error:  # noqa: BLE001 - a crash is a failure, not an abort
            passed, detail = False, f"{type(error).__name__}: {error}"
        results.append((name, passed, detail))
    return results


def main() -> int:
    library = shm.load_library()
    results = run(library)
    failures = 0
    for name, passed, detail in results:
        mark = "ok" if passed else "FAIL"
        print(f"negative: {mark} {name}: {detail}")
        if not passed:
            failures += 1
    if failures:
        print(f"negative: {failures} of {len(results)} case(s) failed")
        return 1
    print(f"negative: {len(results)} header-tampering case(s) refused as expected")
    return 0


if __name__ == "__main__":
    sys.exit(main())

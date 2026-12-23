#!/usr/bin/env python3
"""The policy process of the shared-memory stress round trip.

Blood creates the channel and pushes one McObservationFrame per round; this
process maps the same segment, waits for each observation, verifies every one
of its 152 words against the sequence number, releases the slot, writes the
answer as a 16-word McActionFrame on the act ring and commits it.

Every counter access, every acquire and every release goes through ffi-thin's
C entry points (shm_client binds them); Python only fills and reads the frame
body the C side hands it, in place, with no copy and no allocation per round.
A single word that disagrees with the sequence is reported as a torn read and
fails the run.
"""

from __future__ import annotations

import argparse
import ctypes
import pathlib
import resource
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import shm_client as shm  # noqa: E402


def peak_rss_bytes() -> int:
    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # ru_maxrss is KiB on Linux and bytes on macOS.
    return usage if sys.platform == "darwin" else usage * 1024


#: The two codes of the creator's attach window, both worth retrying:
#: NO_SEGMENT before the creator has called shm_open, and NOT_PUBLISHED after
#: it has but before the header's magic is published. Anything else (bad magic,
#: bad version, bad size) is a refusal the peer must not wait out.
ATTACH_RETRY_CODES = (shm.NO_SEGMENT, shm.NOT_PUBLISHED)


def attach(library: shm.Shm, token: int, timeout_ms: int) -> int:
    """Open the channel Blood creates, tolerating the attach window."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        handle = library.open(token)
        if handle != 0:
            return handle
        code = library.last_error()
        if code not in ATTACH_RETRY_CODES:
            raise shm.ShmError("open", code)
        if time.monotonic() >= deadline:
            raise shm.ShmError("open within attach timeout", code)
        time.sleep(0.001)


def check_observation(words, seq: int) -> tuple | None:
    """(word, got, expected) of the first word that disagrees with seq, or None."""
    if words[0] != seq:
        return (0, words[0], seq)
    for word in range(1, shm.OBS_WORDS):
        expected = shm.mix_word(seq, word)
        if words[word] != expected:
            return (word, words[word], expected)
    return None


def answer(library: shm.Shm, channel: int, seq: int, timeout_ms: int) -> int:
    """Publish the McActionFrame that answers observation seq."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        code = library.produce_reserve(channel, shm.RING_ACT)
        if code == shm.OK:
            break
        if code != shm.FULL:
            return code
        if library.wait(channel, shm.RING_ACT, shm.WAIT_SPACE, timeout_ms) != 1:
            return shm.FULL
        if time.monotonic() >= deadline:
            return shm.FULL
    echo = seq ^ shm.ECHO_XOR
    for word in range(shm.ACT_WORDS):
        value = seq if word == 0 else shm.mix_word(echo, word)
        code = library.produce_put(channel, shm.RING_ACT, word, value)
        if code != shm.OK:
            library.produce_abort(channel, shm.RING_ACT)
            return code
    return library.produce_commit(channel, shm.RING_ACT)


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", required=True)
    parser.add_argument("--count", type=int, default=100000)
    parser.add_argument("--attach-timeout-ms", type=int, default=20000)
    parser.add_argument("--op-timeout-ms", type=int, default=30000)
    parser.add_argument("--library", default=None)
    args = parser.parse_args(argv)
    token = int(args.token, 0)

    library = shm.load_library(args.library)
    try:
        handle = attach(library, token, args.attach_timeout_ms)
    except shm.ShmError as problem:
        print(f"peer: cannot attach: {problem.what} -> {shm.code_name(problem.code)}")
        return 2
    channel = handle
    obs_slots = library.capacity(channel, shm.RING_OBS)
    act_slots = library.capacity(channel, shm.RING_ACT)
    base = library.base_address(channel)
    if obs_slots == 0 or act_slots == 0 or base == 0:
        print("peer: channel reported no rings")
        library.destroy(channel)
        return 2
    start_peak = peak_rss_bytes()
    started = time.monotonic()
    status = 0
    done = 0
    while done < args.count and status == 0:
        seq = done + 1
        waited = library.wait(channel, shm.RING_OBS, shm.WAIT_READY, args.op_timeout_ms)
        if waited != 1:
            print(f"peer: observation {seq} never arrived ({shm.code_name(waited)})")
            status = 1
            break
        address = library.consume_address(channel, shm.RING_OBS)
        if address == 0:
            print(f"peer: observation {seq} had no address ({shm.code_name(library.last_error())})")
            status = 1
            break
        words = (ctypes.c_uint64 * shm.OBS_WORDS).from_address(address)
        torn = check_observation(words, seq)
        released = library.consume_release(channel, shm.RING_OBS)
        if torn is not None:
            print(f"peer: torn read at seq={seq} word={torn[0]} got={torn[1]:#x} expected={torn[2]:#x}")
            status = 1
            break
        if released != shm.OK:
            print(f"peer: observation {seq} release failed ({shm.code_name(released)})")
            status = 1
            break
        code = answer(library, channel, seq, args.op_timeout_ms)
        if code != shm.OK:
            print(f"peer: answer {seq} failed ({shm.code_name(code)})")
            status = 1
            break
        done = done + 1
    elapsed_ms = int((time.monotonic() - started) * 1000)
    end_peak = peak_rss_bytes()
    closed = library.destroy(channel)
    if closed != shm.OK and status == 0:
        print(f"peer: destroy failed ({shm.code_name(closed)})")
        status = 1
    cleaned = "no"
    if status == 0:
        deadline = time.monotonic() + args.attach_timeout_ms / 1000.0
        while True:
            leftover = library.open(token)
            if leftover != 0:
                library.destroy(leftover)
            elif library.last_error() == shm.NO_SEGMENT:
                cleaned = "yes"
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.001)
        if cleaned != "yes":
            print("peer: the creator did not unlink the segment")
            status = 1
    rate = 0 if elapsed_ms <= 0 else int(done * 1000 / elapsed_ms)
    print(
        f"peer: ok token={token} count={done} obs_slots={obs_slots} act_slots={act_slots}"
        f" elapsed_ms={elapsed_ms} rate_per_s={rate} peak_rss_start={start_peak}"
        f" peak_rss_end={end_peak} segment_cleaned={cleaned} torn_reads=0"
    )
    return status


if __name__ == "__main__":
    sys.exit(main())

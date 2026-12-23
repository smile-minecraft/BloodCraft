#!/usr/bin/env python3
"""Header-tampering, ownership and concurrency cases for the shared-memory channel.

Run by 'make shm-roundtrip' (off the hot path, after the 100,000 rounds) and
callable on its own:

    python3 tests/shm-poc/negative.py

Every case builds a real channel on a token of its own, tampers with the mapped
header the way a crashing peer or a stale writer would, and asserts that
ffi-thin refuses the segment with a named MCBOT_SHM_* code instead of trusting
it. Two cases spawn processes: reclaiming a segment whose owner has died, and
racing N creators on one dead segment, which must leave exactly one winner.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import shm_client as shm  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
RACERS = 4
RACE_ROUNDS = 30

DEAD_OWNER_CHILD = (
    "import sys, shm_client as sc\n"
    "lib = sc.load_library()\n"
    "token = int(sys.argv[1])\n"
    "handle = lib.create(token, 4, 4)\n"
    "print('child', handle, lib.last_error(), flush=True)\n"
)

# One racer: it creates once and then holds its channel until the harness has
# read every racer's answer and closed stdin. A creator that has already exited
# leaves an abandoned segment that the next racer legitimately reclaims
# (create() replaces a name whose recorded owner is provably gone), so a racer
# that exits right after create() turns one concurrent round into a chain of
# successive creators. Holding the channel is what makes "exactly one winner"
# the right assertion for a round.
RACER = (
    "import sys, time, shm_client as sc\n"
    "lib = sc.load_library()\n"
    "token = int(sys.argv[1])\n"
    "start = float(sys.argv[2])\n"
    "while time.time() < start:\n"
    "    time.sleep(0.0002)\n"
    "handle = lib.create(token, 4, 4)\n"
    "print('racer', handle, lib.last_error(), flush=True)\n"
    "sys.stdin.readline()\n"
)


def _env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(HERE) + os.pathsep + env.get("PYTHONPATH", "")
    return env


def fresh_token(library: shm.Shm, salt: int) -> int:
    """A token no other case uses, with any leftover segment of that name gone."""
    token = (library.process_token(salt) | 1) & 0x7FFFFFFFFFFFFFFF
    library.unlink(token)
    return token


def run_child(library: shm.Shm, code: str, *extra: str) -> str:
    done = subprocess.run(
        [sys.executable, "-c", code, *extra],
        capture_output=True,
        text=True,
        env=_env(),
        timeout=60,
    )
    if done.returncode != 0:
        raise RuntimeError(f"child exited {done.returncode}: {done.stderr.strip()}")
    return done.stdout.strip()


def die_leaving_segment(library: shm.Shm, token: int) -> int:
    """Create a channel in a child that exits without destroying it; return its pid."""
    done = subprocess.Popen(
        [sys.executable, "-c", DEAD_OWNER_CHILD, str(token)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_env(),
    )
    out, err = done.communicate(timeout=60)
    if done.returncode != 0 or not out.startswith("child"):
        raise RuntimeError(f"dead-owner child failed: {out!r} {err!r}")
    handle = int(out.split()[1])
    if handle == 0:
        raise RuntimeError("dead-owner child could not create the channel")
    return done.pid


def case_absent_segment(library: shm.Shm):
    token = fresh_token(library, 101)
    handle = library.open(token)
    code = library.last_error()
    return handle == 0 and code == shm.NO_SEGMENT, f"open -> {shm.code_name(code)}"


def case_zero_sized_object(library: shm.Shm):
    token = fresh_token(library, 102)
    library.raw_create(token, 0)
    opened = library.open(token)
    open_code = library.last_error()
    created = library.create(token, 4, 4)
    create_code = library.last_error()
    library.raw_unlink(token)
    passed = opened == 0 and open_code == shm.NOT_PUBLISHED and created == 0 and create_code == shm.BUSY
    return passed, f"open -> {shm.code_name(open_code)}, create -> {shm.code_name(create_code)}"


def case_undersized_object(library: shm.Shm):
    token = fresh_token(library, 103)
    library.raw_create(token, 64)
    opened = library.open(token)
    open_code = library.last_error()
    created = library.create(token, 4, 4)
    create_code = library.last_error()
    library.raw_unlink(token)
    # macOS rounds a shm object up to a whole page, so 64 bytes reads back as a
    # full page of zeros there: indistinguishable from an unpublished header.
    expected = shm.NOT_PUBLISHED if sys.platform == "darwin" else shm.BAD_SIZE
    passed = opened == 0 and open_code == expected and created == 0 and create_code == shm.BUSY
    return passed, f"open -> {shm.code_name(open_code)}, create -> {shm.code_name(create_code)}"


def case_header_tamper(library: shm.Shm):
    """magic, abi_version, header_bytes, geometry, slots: each refusal expected."""
    token = fresh_token(library, 104)
    creator = library.create(token, 4, 4)
    if creator == 0:
        return False, f"create -> {shm.code_name(library.last_error())}"
    peer = library.open(token)
    if peer == 0:
        library.destroy(creator)
        return False, f"open -> {shm.code_name(library.last_error())}"
    base = library.base_address(creator)
    problems = []
    magic = base + library.channel_offset("magic")
    version = base + library.channel_offset("abi_version")
    header_bytes = base + library.channel_offset("header_bytes")
    act_offset = base + library.channel_offset("act_offset")
    obs_slots = base + library.channel_offset("obs_slots")
    try:
        for name, address, size, value, expected in (
            ("magic", magic, 4, 0xDEADBEEF, shm.BAD_MAGIC),
            ("abi_version", version, 2, shm.SHM_ABI_VERSION + 1, shm.BAD_VERSION),
            ("header_bytes", header_bytes, 2, shm.SHM_HEADER_BYTES - 64, shm.BAD_VERSION),
            ("act_offset", act_offset, 8, library.read_u64(act_offset) + 64, shm.BAD_SIZE),
            ("obs_slots", obs_slots, 4, 0, shm.BAD_SIZE),
        ):
            if size == 4:
                saved = library.read_u32(address)
                library.write_u32(address, value)
            elif size == 2:
                saved = int.from_bytes(address_bytes(address, 2), "little")
                library.write_u16(address, value)
            else:
                saved = library.read_u64(address)
                library.write_u64(address, value)
            opened = library.open(token)
            code = library.last_error()
            status = library.status(creator)
            if opened != 0:
                library.destroy(opened)
                problems.append(f"{name} accepted")
            elif code != expected:
                problems.append(f"{name} -> {shm.code_name(code)} not {shm.code_name(expected)}")
            if status != expected:
                problems.append(f"{name} status -> {shm.code_name(status)}")
            if size == 4:
                library.write_u32(address, saved)
            elif size == 2:
                library.write_u16(address, saved)
            else:
                library.write_u64(address, saved)
        reopened = library.open(token)
        if reopened == 0:
            problems.append(f"restored header refused: {shm.code_name(library.last_error())}")
        else:
            library.destroy(reopened)
    finally:
        library.destroy(peer)
        library.destroy(creator)
        library.unlink(token)
    return not problems, "; ".join(problems) if problems else "all five tampers refused with their codes"


def address_bytes(address: int, count: int) -> bytes:
    return (shm.ctypes.c_ubyte * count).from_address(address)[:]


def case_role_refusals(library: shm.Shm):
    token = fresh_token(library, 105)
    creator = library.create(token, 4, 4)
    peer = library.open(token)
    if creator == 0 or peer == 0:
        return False, "could not create and open"
    try:
        checks = (
            ("creator consumes obs", library.consume_ready(creator, shm.RING_OBS), shm.WRONG_ROLE),
            ("creator produces act", library.produce_reserve(creator, shm.RING_ACT), shm.WRONG_ROLE),
            ("peer produces obs", library.produce_reserve(peer, shm.RING_OBS), shm.WRONG_ROLE),
            ("peer consumes act", library.consume_ready(peer, shm.RING_ACT), shm.WRONG_ROLE),
            ("peer heartbeats", library.heartbeat(peer, 1), shm.WRONG_ROLE),
            ("peer opens control", library.control_begin(peer), shm.WRONG_ROLE),
            ("peer control_put", library.control_put(peer, "default_count", 1), shm.BAD_ARGUMENT),
        )
        problems = [
            f"{what} -> {shm.code_name(code)} not {shm.code_name(expected)}"
            for what, code, expected in checks
            if code != expected
        ]
    finally:
        library.destroy(peer)
        library.destroy(creator)
        library.unlink(token)
    return not problems, "; ".join(problems) if problems else "every wrong-role call refused"


def case_word_range(library: shm.Shm):
    token = fresh_token(library, 106)
    creator = library.create(token, 4, 4)
    peer = library.open(token)
    if creator == 0 or peer == 0:
        return False, "could not create and open"
    problems = []
    try:
        if library.produce_reserve(creator, shm.RING_OBS) != shm.OK:
            problems.append("reserve failed")
        if library.produce_put(creator, shm.RING_OBS, shm.OBS_WORDS, 1) != shm.BAD_ARGUMENT:
            problems.append("word one past the frame was accepted")
        if library.produce_put(creator, shm.RING_OBS, shm.OBS_FIELDS["seq"], 9) != shm.OK:
            problems.append("in-range word refused")
        if library.produce_commit(creator, shm.RING_OBS) != shm.OK:
            problems.append("commit failed")
        if library.consume_get(peer, shm.RING_OBS, shm.OBS_WORDS + 3) != 0:
            problems.append("out-of-range read returned data")
        if library.consume_get(peer, shm.RING_OBS, shm.OBS_FIELDS["seq"]) != 9:
            problems.append("in-range read returned the wrong word")
        if library.consume_release(peer, shm.RING_OBS) != shm.OK:
            problems.append("release failed")
    finally:
        library.destroy(peer)
        library.destroy(creator)
        library.unlink(token)
    return not problems, "; ".join(problems) if problems else "word bounds enforced on both sides"


def case_max_geometry_open(library: shm.Shm):
    """The largest legal geometry must stay openable, and anything larger refused.

    macOS reports a POSIX shm object rounded up to whole pages, so the object a
    peer sees for the largest legal geometry is the geometry cap rounded to one
    page. open() accepts an object up to that rounded cap and then validates the
    geometry the header claims; an object past the cap is BAD_SIZE, and create()
    treats it as busy rather than reclaiming it.
    """
    page = os.sysconf("SC_PAGESIZE")
    token = fresh_token(library, 112)
    creator = library.create(token, shm.SHM_MAX_SLOTS, shm.SHM_MAX_SLOTS)
    create_code = library.last_error()
    if creator == 0:
        return False, f"create(max slots) -> {shm.code_name(create_code)}"
    peer = library.open(token)
    open_code = library.last_error()
    geometry_ok = (
        peer != 0
        and library.capacity(peer, shm.RING_OBS) == shm.SHM_MAX_SLOTS
        and library.capacity(peer, shm.RING_ACT) == shm.SHM_MAX_SLOTS
    )
    library.destroy(peer)
    library.destroy(creator)
    oversized = fresh_token(library, 113)
    library.raw_create(oversized, shm.SHM_MAX_SEGMENT_BYTES + 2 * page)
    refused = library.open(oversized)
    refused_code = library.last_error()
    claimed = library.create(oversized, 4, 4)
    claim_code = library.last_error()
    library.raw_unlink(oversized)
    passed = (
        geometry_ok
        and refused == 0
        and refused_code == shm.BAD_SIZE
        and claimed == 0
        and claim_code == shm.BUSY
    )
    return passed, (
        f"max open -> {shm.code_name(open_code)}, oversized open -> {shm.code_name(refused_code)},"
        f" create -> {shm.code_name(claim_code)}"
    )


def case_corrupt_counters(library: shm.Shm):
    token = fresh_token(library, 107)
    creator = library.create(token, 4, 4)
    peer = library.open(token)
    if creator == 0 or peer == 0:
        return False, "could not create and open"
    base = library.base_address(creator)
    head = base + library.channel_offset("obs_head")
    tail = base + library.channel_offset("obs_tail")
    saved = library.read_u64(tail)
    problems = []
    try:
        library.write_u64(tail, library.read_u64(head) + 5)
        if library.consume_ready(peer, shm.RING_OBS) != shm.CORRUPT:
            problems.append("tail past head was not refused")
        if library.produce_reserve(creator, shm.RING_OBS) != shm.CORRUPT:
            problems.append("producer did not refuse a tail past head")
    finally:
        library.write_u64(tail, saved)
        library.destroy(peer)
        library.destroy(creator)
        library.unlink(token)
    return not problems, "; ".join(problems) if problems else "counters out of order refused"


def case_control_block(library: shm.Shm):
    token = fresh_token(library, 108)
    creator = library.create(token, 4, 4)
    peer = library.open(token)
    if creator == 0 or peer == 0:
        return False, "could not create and open"
    problems = []
    try:
        if library.heartbeat(creator, 77) != shm.OK:
            problems.append("heartbeat failed")
        if library.control_get(creator, "heartbeat") != 77:
            problems.append("creator did not read its own heartbeat")
        if library.control_get(peer, "heartbeat") != 77:
            problems.append("peer could not read the heartbeat")
        if library.control_begin(creator) != shm.OK:
            problems.append("control_begin failed")
        if library.heartbeat(creator, 78) != shm.BAD_ARGUMENT:
            problems.append("heartbeat inside an open control block was accepted")
        if library.control_put(creator, "default_count", 3) != shm.OK:
            problems.append("control_put failed")
        if library.control_put(creator, "seq", 1) != shm.BAD_ARGUMENT:
            problems.append("the seq word was writable through control_put")
        if library.control_commit(creator) != shm.OK:
            problems.append("control_commit failed")
        code, words = library.control_snapshot(peer)
        if code != shm.OK:
            problems.append(f"snapshot -> {shm.code_name(code)}")
        elif words[shm.CONTROL_FIELDS["heartbeat"]] != 77 or words[shm.CONTROL_FIELDS["default_count"]] != 3:
            problems.append(f"snapshot contents {words}")
        elif words[shm.CONTROL_FIELDS["seq"]] % 2 != 0:
            problems.append("snapshot taken while the seqlock was odd")
    finally:
        library.destroy(peer)
        library.destroy(creator)
        library.unlink(token)
    return not problems, "; ".join(problems) if problems else "seqlock and field rules held"


def case_destroy_twice(library: shm.Shm):
    token = fresh_token(library, 109)
    creator = library.create(token, 4, 4)
    if creator == 0:
        return False, "create failed"
    first = library.destroy(creator)
    second = library.destroy(creator)
    handle_after = library.status(creator)
    library.unlink(token)
    passed = first == shm.OK and second == shm.BAD_HANDLE and handle_after == shm.BAD_HANDLE
    return passed, f"first {shm.code_name(first)}, second {shm.code_name(second)}"


def case_dead_owner_reclaim(library: shm.Shm):
    token = fresh_token(library, 110)
    try:
        owner_pid = die_leaving_segment(library, token)
    except RuntimeError as problem:
        return False, str(problem)
    viewer = library.open(token)
    if viewer == 0:
        library.unlink(token)
        return False, f"could not open the abandoned segment: {shm.code_name(library.last_error())}"
    problems = []
    base = library.base_address(viewer)
    owner = base + library.channel_offset("owner_pid")
    recorded = library.read_u32(owner)
    try:
        if recorded != owner_pid:
            problems.append(f"owner_pid {recorded} is not the child pid {owner_pid}")
        # A negative pid must never reach kill(); the segment stays owned.
        library.write_u32(owner, 0xFFFFFFFF)
        forged = library.create(token, 4, 4)
        forged_code = library.last_error()
        if forged != 0:
            library.destroy(forged)
            problems.append("create accepted a segment whose owner_pid was 0xFFFFFFFF")
        elif forged_code != shm.BUSY:
            problems.append(f"forged owner_pid -> {shm.code_name(forged_code)} not BUSY")
        library.write_u32(owner, 0)
        zeroed = library.create(token, 4, 4)
        if zeroed != 0:
            library.destroy(zeroed)
            problems.append("create accepted a segment whose owner_pid was 0")
        # With the dead owner back in place, create must reclaim the segment.
        library.write_u32(owner, recorded)
        reclaimed = library.create(token, 4, 4)
        reclaim_code = library.last_error()
        if reclaimed == 0:
            problems.append(f"dead owner not reclaimed: {shm.code_name(reclaim_code)}")
        else:
            library.destroy(reclaimed)
    finally:
        library.destroy(viewer)
        library.unlink(token)
    return not problems, "; ".join(problems) if problems else "dead owner reclaimed, forged pids refused"


def case_orphan_unlink(library: shm.Shm):
    token = fresh_token(library, 111)
    try:
        die_leaving_segment(library, token)
    except RuntimeError as problem:
        return False, str(problem)
    unlinked = library.unlink(token)
    opened = library.open(token)
    open_code = library.last_error()
    passed = unlinked == shm.OK and opened == 0 and open_code == shm.NO_SEGMENT
    return passed, f"unlink {shm.code_name(unlinked)}, open -> {shm.code_name(open_code)}"


def case_concurrent_create(library: shm.Shm):
    """N processes race to create over one dead segment: exactly one may win.

    The racers keep their channel (and themselves) alive until every one of
    them has reported, so the round is decided while all of its creators
    exist. Letting a racer exit first would hand its segment back as an
    abandoned name that a later racer reclaims, which is one creator after
    another and not two concurrent winners.
    """
    token = fresh_token(library, 112)
    problems = []
    rounds = RACE_ROUNDS
    for round_index in range(rounds):
        try:
            die_leaving_segment(library, token)
        except RuntimeError as problem:
            return False, str(problem)
        start = time.time() + 0.35
        racers = [
            subprocess.Popen(
                [sys.executable, "-c", RACER, str(token), repr(start)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=_env(),
            )
            for _ in range(RACERS)
        ]
        winners = 0
        codes = []
        try:
            for racer in racers:
                out = racer.stdout.readline()
                fields = out.split()
                if len(fields) < 3 or fields[0] != "racer":
                    problems.append(f"round {round_index}: racer said {out.strip()!r}")
                    continue
                handle = int(fields[1])
                code = int(fields[2])
                codes.append(shm.code_name(code))
                if handle != 0:
                    winners += 1
                elif code != shm.BUSY:
                    problems.append(f"round {round_index}: refused creator -> {shm.code_name(code)} not BUSY")
        finally:
            for racer in racers:
                try:
                    racer.stdin.write("\n")
                    racer.stdin.flush()
                    racer.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass
            for racer in racers:
                try:
                    racer.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    racer.kill()
                    racer.wait(timeout=5)
                    problems.append(f"round {round_index}: a racer did not exit")
                racer.stdout.close()
                racer.stderr.close()
        library.unlink(token)
        if winners != 1:
            problems.append(f"round {round_index}: {winners} winners ({','.join(codes)})")
    if problems:
        return False, "; ".join(problems[:3])
    return True, f"{rounds} rounds of {RACERS} live racers, one winner each"


CASES = (
    ("absent_segment", case_absent_segment),
    ("zero_sized_object", case_zero_sized_object),
    ("undersized_object", case_undersized_object),
    ("header_tamper", case_header_tamper),
    ("role_refusals", case_role_refusals),
    ("word_range", case_word_range),
    ("max_geometry_open", case_max_geometry_open),
    ("corrupt_counters", case_corrupt_counters),
    ("control_block", case_control_block),
    ("destroy_twice", case_destroy_twice),
    ("dead_owner_reclaim", case_dead_owner_reclaim),
    ("orphan_unlink", case_orphan_unlink),
    ("concurrent_create", case_concurrent_create),
)


def run(library: shm.Shm) -> list:
    results = []
    for name, case in CASES:
        try:
            passed, detail = case(library)
        except shm.ShmError as problem:
            passed, detail = False, f"{problem.what} -> {shm.code_name(problem.code)}"
        results.append((name, bool(passed), detail))
    return results


def main() -> int:
    library = shm.load_library()
    results = run(library)
    failed = 0
    for name, passed, detail in results:
        print(f"negative: {'ok' if passed else 'FAIL'} {name}: {detail}")
        if not passed:
            failed += 1
    print(f"negative: {len(results) - failed}/{len(results)} cases passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

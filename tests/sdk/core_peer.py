#!/usr/bin/env python3
"""Independent reference core process for SDK end-to-end tests and benchmarks.

It mirrors the sequence mc_core.core_tick performs over the same C ABI:

    heartbeat(seq) -> one produce_reserve(obs) attempt -> fill and commit obs
    -> wait for act until the tick deadline -> drop up to 4 stale answers
    -> record_policy / record_default and the stale count in the control block

Every call and every control update follows packages/mc_core/src/mc_core.blood
(heartbeat, write_observation, core_tick, wait_within, record_policy,
record_default, record_stale): one deadline per tick, the observation tick is
the core's monotonic clock, policy_ms is the heartbeat timestamp of the tick
that was answered, an unanswered tick (including one whose observation ring
was full, TICK_OBS_FULL) records the safe default, and a heartbeat failure is
the only path that leaves the control block untouched.

It is not the Blood core; the bloodcraft binary currently exposes only the fixed
--shm-roundtrip stress loop and no general live/training channel driver, so
this reference core lets the Python SDK be exercised against an independent
process. Observations are deterministic functions of (seed, seq), and after
the configured ticks it publishes one final observation with the dead flag so
the policy env terminates cleanly.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import sys
import time

import numpy as np

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python" / "src"))

from bloodcraft_sdk import abi, zerocopy
from bloodcraft_sdk.library import ShmError, load_library

MASK = abi.UINT64_MASK


def s64(value: int) -> int:
    return int(value) & MASK


def mix(seed: int, a: int, b: int = 0) -> int:
    return (seed * 2654435761 + a * 40503 + b * 2246822519) & 0xFFFFFFFF


def build_observation(seed: int, seq: int, tick_ms: int, final: bool = False) -> list[int]:
    """Deterministic McObservationFrame content for (seed, seq)."""
    words = [0] * abi.OBS_WORDS
    words[abi.OBS_WORD_SEQ] = seq & MASK
    words[abi.OBS_WORD_TICK_MS] = tick_ms & MASK

    if final:
        words[abi.OBS_WORD_OWN_FLAGS] = abi.OWN_DEAD
        words[abi.OBS_WORD_GOAL_DIMS] = abi.OBS_EMBEDDING_DIMS
        return words

    words[abi.OBS_WORD_POS_X] = s64((mix(seed, seq, 1) % 1_024_000) - 512_000)
    words[abi.OBS_WORD_POS_Y] = s64(64_000 + ((seq * 1000 + seed) % 50_000))
    words[abi.OBS_WORD_POS_Z] = s64((mix(seed, seq, 3) % 1_024_000) - 512_000)
    words[abi.OBS_WORD_YAW_MILLI] = s64((mix(seed, seq, 4) % 360_000) - 180_000)
    words[abi.OBS_WORD_PITCH_MILLI] = s64((mix(seed, seq, 5) % 180_000) - 90_000)
    words[abi.OBS_WORD_VEL_X] = s64((mix(seed, seq, 6) % 4_000) - 2_000)
    words[abi.OBS_WORD_VEL_Y] = 0
    words[abi.OBS_WORD_VEL_Z] = s64((mix(seed, seq, 7) % 4_000) - 2_000)
    words[abi.OBS_WORD_HEALTH_MILLI] = s64(20_000 - (seq % 17) * 100)
    words[abi.OBS_WORD_HUNGER_MILLI] = s64(15_000 + (seq % 50) * 100)
    own_flags = abi.OWN_ON_GROUND
    if seq % 2 == 0:
        own_flags |= abi.OWN_SPRINTING
    if seq % 7 == 0:
        own_flags |= abi.OWN_SNEAKING
    words[abi.OBS_WORD_OWN_FLAGS] = own_flags
    words[abi.OBS_WORD_DIMENSION] = seq % 3

    entity_count = 2 + (seq % 7)  # 2..8
    cluster_count = 1 + (seq % 8)  # 1..8
    words[abi.OBS_WORD_ENTITY_COUNT] = entity_count
    words[abi.OBS_WORD_CLUSTER_COUNT] = cluster_count
    words[abi.OBS_WORD_GOAL_DIMS] = abi.OBS_EMBEDDING_DIMS
    words[abi.OBS_WORD_GOAL_HASH] = (mix(seed, seq, 11) | (mix(seed, seq, 12) << 32)) & MASK

    for i in range(abi.OBS_EMBEDDING_DIMS):
        value = (mix(seed, seq, 100 + i) % 2001) - 1000
        words[abi.OBS_WORD_GOAL_EMBEDDING + i] = s64(value)

    for i in range(entity_count):
        base = abi.OBS_WORD_ENTITIES + i * abi.OBS_ENTITY_WORDS
        words[base + 0] = (seq * 16 + i) & MASK
        words[base + 1] = i % 4
        flags = abi.ENTITY_VISIBLE
        if i % 2 == 0:
            flags |= abi.ENTITY_HOSTILE
        if i % 3 == 1:
            flags |= abi.ENTITY_PLAYER
        words[base + 2] = flags
        words[base + 3] = s64(((mix(seed, seq, 21 + i * 5) % 400) - 200) * 1000)
        words[base + 4] = s64((i + 1) * 1000)
        words[base + 5] = s64(-((i + 1) * 700))
        words[base + 6] = s64((i + 1) * 2500)
        words[base + 7] = s64(20_000 - i * 100)

    for i in range(cluster_count):
        base = abi.OBS_WORD_CLUSTERS + i * abi.OBS_CLUSTER_WORDS
        words[base + 0] = s64(((mix(seed, seq, 50 + i) % 2000) - 1000) * 1000)
        words[base + 1] = s64(i * 1000)
        words[base + 2] = s64(-i * 1000)
        words[base + 3] = i + 1 + (seq % 3)
        words[base + 4] = i % 3
        words[base + 5] = s64(1000 * (i + 1))

    return words


def record_policy(lib, handle: int, seq: int) -> int:
    """mc_core.record_policy: policy_seq/policy_ms/policy_count in one seqlock update.

    policy_ms is the heartbeat timestamp the core took for this tick (read
    back from the control block), never a fresh clock read.
    """
    seen = lib.control_get(handle, abi.CONTROL_FIELDS["policy_count"])
    now = lib.control_get(handle, abi.CONTROL_FIELDS["heartbeat_ms"])
    if lib.control_begin(handle) != abi.OK:
        return abi.CORRUPT
    seq_written = lib.control_put(handle, abi.CONTROL_FIELDS["policy_seq"], seq)
    ms_written = lib.control_put(handle, abi.CONTROL_FIELDS["policy_ms"], now)
    count_written = lib.control_put(handle, abi.CONTROL_FIELDS["policy_count"], seen + 1)
    committed = lib.control_commit(handle)
    for code in (seq_written, ms_written, count_written):
        if code != abi.OK:
            return code
    return committed


def bump_control(lib, handle: int, field: str) -> int:
    """mc_core.record_default / record_stale: one counter under the seqlock."""
    seen = lib.control_get(handle, abi.CONTROL_FIELDS[field])
    if lib.control_begin(handle) != abi.OK:
        return abi.CORRUPT
    written = lib.control_put(handle, abi.CONTROL_FIELDS[field], seen + 1)
    committed = lib.control_commit(handle)
    if written != abi.OK:
        return written
    return committed


def write_observation_words(lib, handle: int, words: list[int]) -> bool:
    """Fill the reserved obs slot and publish it; False when it was not published.

    The frame body goes in through mcbot_shm_produce_address, the same
    zero-copy slot path the policy uses for action frames: the same words are
    written to the same slot, and the reserve/commit ordering still happens in
    C, but the reference core is not bottlenecked by 152 per-word ctypes calls
    per tick. A refused slot or word aborts the reservation (frame_abort) so
    the ring is left as it was; a refused commit leaves published=0, as
    core_tick does.
    """
    address = lib.produce_address(handle, abi.RING_OBS)
    if address == 0:
        lib.produce_abort(handle, abi.RING_OBS)
        return False
    zerocopy.observation_view(address)[:] = np.asarray(words, dtype=np.uint64)
    return lib.produce_commit(handle, abi.RING_OBS) == abi.OK


def publish_observation(lib, handle: int, words: list[int], timeout_ms: int) -> bool:
    """Publish one frame, waiting up to timeout_ms for room (the final frame)."""
    deadline = time.monotonic() + timeout_ms / 1000.0
    while True:
        code = lib.produce_reserve(handle, abi.RING_OBS)
        if code == abi.OK:
            break
        if code != abi.FULL:
            raise ShmError("produce_reserve(obs)", code)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        waited = lib.wait(
            handle, abi.RING_OBS, abi.WAIT_SPACE, max(1, math.ceil(remaining * 1000.0))
        )
        if waited < 0:
            raise ShmError("wait(space, obs)", waited)
    return write_observation_words(lib, handle, words)


def wait_within(lib, handle: int, deadline_ms: int) -> int:
    """mc_core.wait_within: wait for an act frame until the tick deadline."""
    now = lib.monotonic_ms()
    remaining = 0 if now >= deadline_ms else deadline_ms - now
    return lib.wait(handle, abi.RING_ACT, abi.WAIT_READY, remaining)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(math.ceil(p / 100.0 * len(ordered))) - 1))
    return ordered[index]


def latency_summary(latencies_ns: list[int]) -> dict:
    if not latencies_ns:
        return {"count": 0, "mean": 0.0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0}
    us = [value / 1000.0 for value in latencies_ns]
    return {
        "count": len(us),
        "mean": round(sum(us) / len(us), 3),
        "p50": round(percentile(us, 50.0), 3),
        "p95": round(percentile(us, 95.0), 3),
        "p99": round(percentile(us, 99.0), 3),
        "max": round(max(us), 3),
    }


def run_tick(
    lib,
    handle: int,
    seq: int,
    seed: int,
    timeout_ms: int,
    counters: dict,
    latencies: list[int],
    hasher,
    record_latency: bool,
) -> int:
    """One mc_core.core_tick over the shared-memory ABI."""
    if lib.heartbeat(handle, seq) != abi.OK:
        counters["heartbeat_failed"] += 1
        return abi.TICK_HEARTBEAT_FAILED

    # core_tick reserves once: a full obs ring is published=0, never a wait.
    published = 0
    published_ns = 0
    if lib.produce_reserve(handle, abi.RING_OBS) == abi.OK:
        # write_observation stamps the sequence and the monotonic clock; the
        # gameplay fields are filled by the caller between reserve and commit.
        words = build_observation(seed, seq, lib.monotonic_ms())
        if write_observation_words(lib, handle, words):
            published = 1
            published_ns = time.perf_counter_ns()

    deadline = lib.monotonic_ms() + timeout_ms
    answered = False
    answered_ns = 0
    action_words: list[int] = []
    drops = 0
    waited = wait_within(lib, handle, deadline)
    while waited == 1 and not answered and drops < 4:
        answer_seq = lib.consume_get(handle, abi.RING_ACT, abi.ACT_WORD_SEQ)
        if answer_seq == seq:
            action_words = [
                lib.consume_get(handle, abi.RING_ACT, word) for word in range(abi.ACT_WORDS)
            ]
            action_words[abi.ACT_WORD_SEQ] = answer_seq
        if lib.consume_release(handle, abi.RING_ACT) != abi.OK:
            waited = 0
            action_words = []
        elif answer_seq == seq:
            answered = True
            answered_ns = time.perf_counter_ns()
        else:
            code = bump_control(lib, handle, "stale_count")
            if code != abi.OK:
                raise ShmError("record_stale", code)
            counters["stale"] += 1
            drops += 1
            if drops < 4:
                waited = wait_within(lib, handle, deadline)

    if answered:
        code = record_policy(lib, handle, seq)
        if code != abi.OK:
            raise ShmError("record_policy", code)
        counters["answered"] += 1
        if record_latency and published:
            latencies.append(answered_ns - published_ns)
        for word in (0, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13):
            hasher.update(action_words[word].to_bytes(8, "little"))
        return abi.TICK_ANSWERED

    code = bump_control(lib, handle, "default_count")
    if code != abi.OK:
        raise ShmError("record_default", code)
    counters["safe_default"] += 1
    if published:
        return abi.TICK_SAFE_DEFAULT
    counters["obs_full"] += 1
    return abi.TICK_OBS_FULL


def emit(summary: dict, result_path: str | None) -> None:
    if result_path:
        path = pathlib.Path(result_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, sort_keys=True), encoding="utf-8")
    print("core-peer: " + json.dumps(summary, sort_keys=True), flush=True)


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", required=True, type=lambda text: int(text, 0))
    parser.add_argument("--mode", choices=("live", "train", "bench"), default="live")
    parser.add_argument("--ticks", type=int, default=20)
    parser.add_argument("--hz", type=float, default=20.0)
    parser.add_argument("--timeout-ms", type=int, default=40)
    parser.add_argument("--obs-slots", type=int, default=16)
    parser.add_argument("--act-slots", type=int, default=16)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--start-delay-ms", type=int, default=100)
    parser.add_argument("--final-grace-ms", type=int, default=10)
    parser.add_argument("--library", default=None)
    parser.add_argument("--result", default=None)
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    library = load_library(args.library)
    handle = library.create(args.token, args.obs_slots, args.act_slots)
    if handle == 0:
        emit(
            {
                "ok": False,
                "error": f"create failed with {abi.code_name(library.last_error())}",
            },
            args.result,
        )
        return 2

    summary: dict = {"ok": False, "mode": args.mode, "ticks": args.ticks}
    try:
        if args.start_delay_ms > 0:
            time.sleep(args.start_delay_ms / 1000.0)
        counters = {
            "answered": 0,
            "safe_default": 0,
            "stale": 0,
            "heartbeat_failed": 0,
            "obs_full": 0,
        }
        latencies: list[int] = []
        hasher = hashlib.sha256()
        record_latency = args.mode in ("bench", "live")
        period_ns = int(1_000_000_000 / args.hz) if args.hz > 0 else 0
        started = time.perf_counter_ns()
        for seq in range(1, args.ticks + 1):
            tick_start = time.perf_counter_ns()
            run_tick(
                library,
                handle,
                seq,
                args.seed,
                args.timeout_ms,
                counters,
                latencies,
                hasher,
                record_latency,
            )
            if args.mode in ("live", "bench") and period_ns > 0:
                next_start = tick_start + period_ns
                now = time.perf_counter_ns()
                if next_start > now:
                    time.sleep((next_start - now) / 1_000_000_000)
        elapsed_ns = time.perf_counter_ns() - started

        final_words = build_observation(args.seed, args.ticks + 1, library.monotonic_ms(), final=True)
        publish_observation(library, handle, final_words, max(args.timeout_ms, 100))
        if args.final_grace_ms > 0:
            time.sleep(args.final_grace_ms / 1000.0)
        library.destroy(handle)
        handle = 0

        elapsed_s = elapsed_ns / 1_000_000_000 if elapsed_ns > 0 else 1e-9
        summary = {
            "ok": True,
            "mode": args.mode,
            "ticks": args.ticks,
            "answered": counters["answered"],
            "safe_default": counters["safe_default"],
            "stale": counters["stale"],
            "heartbeat_failed": counters["heartbeat_failed"],
            "obs_full": counters["obs_full"],
            "elapsed_ms": round(elapsed_ns / 1_000_000.0, 3),
            "ticks_per_s": round(args.ticks / elapsed_s, 2),
            "latency_us": latency_summary(latencies) if record_latency else None,
            "actions_sha256": hasher.hexdigest(),
            "obs_sha256": hashlib.sha256(
                b"".join(
                    value.to_bytes(8, "little")
                    for seq in range(1, args.ticks + 1)
                    for value in build_observation(args.seed, seq, 0)[: abi.OBS_WORD_RESERVED]
                )
            ).hexdigest(),
        }
    except Exception as error:
        summary = {"ok": False, "mode": args.mode, "ticks": args.ticks, "error": f"{type(error).__name__}: {error}"}
    finally:
        if handle:
            library.destroy(handle)
    emit(summary, args.result)
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())

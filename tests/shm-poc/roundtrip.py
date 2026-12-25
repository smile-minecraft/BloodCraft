#!/usr/bin/env python3
"""Cross-process acceptance: Blood and an independent Python process, 100,000 rounds.

Run by 'make shm-roundtrip'. The run has three participants:

    bloodcraft --shm-roundtrip <token>  creates the channel, pushes one
                                    McObservationFrame per round, waits for the
                                    answer, checks every answer word
    peer.py --token <token>         the other process: verifies every
                                    observation word, writes the answer
    negative.run(library)           header tampering, dead-owner reclaim and
                                    concurrent create cases, in this process

This script is a harness, not a participant: it never touches a ring or a
counter. It asserts that both processes agree on the token, the round count
and the ring sizes, that both exited 0, that the segment is gone afterwards,
and it reports the numbers it measured. Anything it could not verify is
printed as such rather than counted as a pass.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import secrets
import subprocess
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import negative  # noqa: E402
import shm_client as shm  # noqa: E402

ROUNDTRIP_OK = re.compile(r"shm-roundtrip: ok token=(\d+) rounds=(\d+) slots=(\d+)")
ROUNDTRIP_FAILED = re.compile(r"shm-roundtrip: failed stage=(-?\d+) token=(\d+) rounds=(\d+) slots=(\d+)")
PEER_OK = re.compile(r"peer: ok token=(\d+) count=(\d+) obs_slots=(\d+) act_slots=(\d+)")
KV_PATTERN = re.compile(r"(\w+)=(\S+)")

WALL_TIMEOUT_S = 600.0
SAMPLE_INTERVAL_S = 0.05


def resolve_bloodcraft(explicit: str | None) -> pathlib.Path:
    path = pathlib.Path(explicit) if explicit else shm.find_checkout() / "build" / "bin" / "bloodcraft"
    if not path.is_file():
        raise SystemExit(f"roundtrip: bloodcraft binary not found at {path}; run 'make build'")
    return path


def rss_kib(pid: int) -> int | None:
    """Resident set of a live process, in KiB, or None when ps cannot tell."""
    try:
        done = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    text = done.stdout.strip()
    return int(text) if text.isdigit() else None


def kv(line: str) -> dict:
    return {key: value for key, value in KV_PATTERN.findall(line)}


def main(argv: list | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bloodcraft", default=None)
    parser.add_argument("--count", type=int, default=100000)
    parser.add_argument("--attach-timeout-ms", type=int, default=20000)
    parser.add_argument("--op-timeout-ms", type=int, default=30000)
    parser.add_argument("--wall-timeout-s", type=float, default=WALL_TIMEOUT_S)
    args = parser.parse_args(argv)

    bloodcraft = resolve_bloodcraft(args.bloodcraft)
    library = shm.load_library()
    here = pathlib.Path(__file__).resolve().parent
    token = secrets.randbits(63) | 1
    print(f"roundtrip: bloodcraft={bloodcraft} token={token} count={args.count}")

    failures: list = []
    rss_samples: list = []
    peer = subprocess.Popen(
        [
            sys.executable,
            str(here / "peer.py"),
            "--token",
            str(token),
            "--count",
            str(args.count),
            "--attach-timeout-ms",
            str(args.attach_timeout_ms),
            "--op-timeout-ms",
            str(args.op_timeout_ms),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    blood = subprocess.Popen(
        [str(bloodcraft), "--shm-roundtrip", str(token)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    started = time.monotonic()
    try:
        while blood.poll() is None or peer.poll() is None:
            sample = rss_kib(blood.pid) if blood.poll() is None else None
            if sample is not None:
                rss_samples.append(sample)
            if time.monotonic() - started > args.wall_timeout_s:
                failures.append(f"both processes did not finish within {args.wall_timeout_s:.0f} s")
                blood.kill()
                peer.kill()
                break
            time.sleep(SAMPLE_INTERVAL_S)
        bloodcraft_output, _ = blood.communicate(timeout=30)
        peer_output, _ = peer.communicate(timeout=30)
    finally:
        for process in (blood, peer):
            if process.poll() is None:
                process.kill()
                process.communicate()

    elapsed = time.monotonic() - started
    print(f"roundtrip: bloodcraft exit={blood.returncode} peer exit={peer.returncode} wall_s={elapsed:.1f}")
    for line in bloodcraft_output.strip().splitlines():
        print(f"roundtrip: bloodcraft> {line}")
    for line in peer_output.strip().splitlines():
        print(f"roundtrip: peer>  {line}")
    if blood.returncode != 0:
        failures.append(f"bloodcraft exited {blood.returncode}")
    if peer.returncode != 0:
        failures.append(f"peer exited {peer.returncode}")

    blood_match = ROUNDTRIP_OK.search(bloodcraft_output)
    peer_match = PEER_OK.search(peer_output)
    if blood_match is None:
        failed = ROUNDTRIP_FAILED.search(bloodcraft_output)
        failures.append(
            "bloodcraft did not report a completed round trip"
            + (f" (stage {failed.group(1)})" if failed else " and printed no summary")
        )
    if peer_match is None:
        failures.append("peer did not report a completed round trip")
    if blood_match and peer_match:
        blood_token, blood_rounds, blood_slots = (int(value) for value in blood_match.groups())
        peer_token, peer_count, peer_obs, peer_act = (int(value) for value in peer_match.groups())
        if {blood_token, peer_token} != {token}:
            failures.append(f"token mismatch: harness={token} bloodcraft={blood_token} peer={peer_token}")
        if blood_rounds != args.count or peer_count != args.count:
            failures.append(f"round count mismatch: expected={args.count} bloodcraft={blood_rounds} peer={peer_count}")
        if blood_slots != peer_obs or blood_slots != peer_act:
            failures.append(f"ring size mismatch: bloodcraft={blood_slots} peer obs={peer_obs} act={peer_act}")
        fields = kv(peer_output)
        print(
            "roundtrip: peer numbers: elapsed_ms={} rate_per_s={} peak_rss_start={} peak_rss_end={}"
            " torn_reads={} segment_cleaned={}".format(
                fields.get("elapsed_ms", "?"),
                fields.get("rate_per_s", "?"),
                fields.get("peak_rss_start", "?"),
                fields.get("peak_rss_end", "?"),
                fields.get("torn_reads", "?"),
                fields.get("segment_cleaned", "?"),
            )
        )
        if fields.get("torn_reads") != "0":
            failures.append("the peer reported a torn read")
        if fields.get("segment_cleaned") != "yes":
            failures.append("the peer did not observe the segment being cleaned up")
        try:
            growth = int(fields["peak_rss_end"]) - int(fields["peak_rss_start"])
            print(f"roundtrip: peer peak RSS growth over {args.count} rounds: {growth} bytes")
            if growth > 4 * 1024 * 1024:
                failures.append(f"peer peak RSS grew by {growth} bytes during the round trip")
        except (KeyError, ValueError):
            failures.append("the peer did not report its peak RSS")
    if rss_samples:
        spread = (max(rss_samples) - min(rss_samples)) * 1024
        print(f"roundtrip: bloodcraft RSS samples (n={len(rss_samples)}): min_kib={min(rss_samples)} max_kib={max(rss_samples)}")
        if spread > 4 * 1024 * 1024:
            failures.append(f"bloodcraft resident memory grew by {spread} bytes")
    else:
        print("roundtrip: bloodcraft RSS could not be sampled (ps unavailable in this environment)")

    leftover = library.open(token)
    if leftover != 0:
        library.destroy(leftover)
        failures.append("the shared memory segment survived the round trip")
    else:
        last = library.last_error()
        print(f"roundtrip: segment after the run: {shm.code_name(last)}")
        if last != shm.NO_SEGMENT:
            failures.append(f"unexpected open result after the run: {shm.code_name(last)}")

    case_results = negative.run(library)
    for name, passed, detail in case_results:
        print(f"roundtrip: negative {'ok' if passed else 'FAIL'} {name}: {detail}")
        if not passed:
            failures.append(f"negative case failed: {name}")

    if failures:
        print(f"roundtrip: FAILED ({len(failures)} problem(s))")
        for problem in failures:
            print(f"roundtrip:   - {problem}")
        return 1
    print(
        f"roundtrip: ok {args.count} rounds between Blood and an independent Python process,"
        f" {len(case_results)} header-tampering cases refused, segment cleaned"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""The other process of the phase 0 shared-memory round trip.

Blood creates the channel and pushes one observation per round; this process
maps the same segment, reads each observation out of the mapping, writes the
answer into the act ring and retires the slot. Every counter access goes
through ffi-thin's C code, which is what gives Python the acquire/release
ordering it has no atomics for; only the payload words are touched here, in
place, with no copy and no syscall per word.

It is a separate OS process on purpose: nothing is shared with Blood except the
mapped bytes, so a stale cache or a missing barrier shows up as a wrong word
rather than as a passing single-process test.
"""

from __future__ import annotations

import argparse
import pathlib
import resource
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import shm_client as shm  # noqa: E402


def peak_rss_bytes() -> int:
    """Peak resident set of this process. macOS reports bytes, Linux KiB."""
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(value) if sys.platform == "darwin" else int(value) * 1024


class PeerFailure(RuntimeError):
    def __init__(self, reason: str, code: int | None = None) -> None:
        super().__init__(reason if code is None else f"{reason} ({shm.code_name(code)})")
        self.reason = reason
        self.code = code


def run(args: argparse.Namespace) -> int:
    library = shm.load_library()
    try:
        channel = shm.open_with_retry(library, args.token, args.attach_timeout_ms)
    except TimeoutError as error:
        print(f"peer: failed reason=attach-timeout detail={error}")
        return 2
    except shm.ShmError as error:
        print(f"peer: failed reason=attach-refused code={shm.code_name(error.code)} detail={error}")
        return 3

    obs_capacity = channel.capacity(shm.RING_OBS)
    act_capacity = channel.capacity(shm.RING_ACT)

    witness_problem = shm.numpy_witness()
    numpy_witness = witness_problem is None
    # One bare token for the summary line; the detail goes on its own line.
    numpy_note = "present" if numpy_witness else witness_problem.split(" ")[0]
    if not numpy_witness:
        print(f"peer: note numpy witness not used: {witness_problem}")

    peak_at_start = peak_rss_bytes()
    peak_samples: list[int] = []
    checkpoint = max(1, args.count // 10)
    started = time.monotonic()
    status = 0

    try:
        for seq in range(1, args.count + 1):
            expect_ready = int(library.mcbot_shm_ready(channel.handle, shm.RING_OBS))
            if expect_ready < 0:
                raise PeerFailure("ready-failed", expect_ready)
            address = int(library.mcbot_shm_next(channel.handle, shm.RING_OBS))
            if address == 0:
                waited = int(library.mcbot_shm_wait(channel.handle, shm.RING_OBS, shm.WAIT_READY, args.op_timeout_ms))
                if waited != 1:
                    raise PeerFailure("obs-timeout", waited if waited < 0 else None)
                address = int(library.mcbot_shm_next(channel.handle, shm.RING_OBS))
                if address == 0:
                    raise PeerFailure("next-empty", int(library.mcbot_shm_status(channel.handle)))
            word = shm.read_word(address)
            if numpy_witness and seq <= 64:
                # Second, independent view of the same mapped bytes.
                if shm.read_word_numpy(address) != word:
                    raise PeerFailure("numpy-view-mismatch")
            code = int(library.mcbot_shm_consume(channel.handle, shm.RING_OBS))
            if code != shm.OK:
                raise PeerFailure("consume-failed", code)

            kind = shm.frame_kind(word)
            payload = shm.frame_payload(word)
            if kind != shm.FRAME_OBSERVATION_ID or payload != seq:
                raise PeerFailure(f"unexpected-obs seq={seq} kind={kind} payload={payload}")

            answer = shm.frame_word(shm.FRAME_ACTION_ID, payload ^ shm.ECHO_XOR)
            channel.send_wait(shm.RING_ACT, answer, args.op_timeout_ms)

            if seq % checkpoint == 0:
                peak_samples.append(peak_rss_bytes())
    except TimeoutError as error:
        print(f"peer: failed reason=act-timeout detail={error}")
        status = 4
    except PeerFailure as failure:
        code = "" if failure.code is None else f" code={shm.code_name(failure.code)}"
        print(f"peer: failed reason={failure.reason}{code} detail={failure}")
        status = 5
    except shm.ShmError as error:
        print(f"peer: failed reason=shm-error code={shm.code_name(error.code)} detail={error}")
        status = 5
    elapsed_ms = (time.monotonic() - started) * 1000.0
    peak_at_end = peak_rss_bytes()

    if status == 0:
        # The creator unlinks on destroy; a segment still there is a leak.
        cleaned = False
        deadline = time.monotonic() + args.cleanup_timeout_ms / 1000.0
        while time.monotonic() < deadline:
            probe = int(library.mcbot_shm_open(args.token))
            if probe == 0:
                if int(library.mcbot_shm_last_error()) == shm.NO_SEGMENT:
                    cleaned = True
                    break
                continue
            library.mcbot_shm_destroy(probe)
            time.sleep(0.001)
        if not cleaned:
            print(f"peer: failed reason=segment-left-behind code={shm.code_name(shm.OK)} token={args.token}")
            library.mcbot_shm_unlink(args.token)
            status = 6

    if channel.handle != 0:
        channel.destroy()

    if status == 0:
        rate = args.count / (elapsed_ms / 1000.0) if elapsed_ms > 0 else 0.0
        samples = ",".join(str(value) for value in peak_samples) or "0"
        print(
            "peer: ok token={token} count={count} obs_slots={obs} act_slots={act} elapsed_ms={elapsed:.1f}"
            " rate_per_s={rate:.0f} peak_rss_start={start} peak_rss_end={end} peak_rss_samples={samples}"
            " numpy={numpy} segment_cleaned=yes".format(
                token=args.token,
                count=args.count,
                obs=obs_capacity,
                act=act_capacity,
                elapsed=elapsed_ms,
                rate=rate,
                start=peak_at_start,
                end=peak_at_end,
                samples=samples,
                numpy=numpy_note,
            )
        )
    else:
        library.mcbot_shm_unlink(args.token)
    return status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token", type=int, required=True)
    parser.add_argument("--count", type=int, default=100000)
    parser.add_argument("--attach-timeout-ms", type=int, default=20000)
    parser.add_argument("--op-timeout-ms", type=int, default=30000)
    parser.add_argument("--cleanup-timeout-ms", type=int, default=10000)
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())

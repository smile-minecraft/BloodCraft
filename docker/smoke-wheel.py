#!/usr/bin/env python3
"""Smoke test for the installed wheel: it must load its own library and use it.

In the image this runs with no checkout and no `$BLOODCRAFT_LIBRARY`, so the only
libmcbot reachable is the one the wheel installs inside its own package. That is
the acceptance test the specification states: a clean container that never had
Blood can call the C ABI.

The same file runs on a build host (`make image-smoke` does), because a script
that only ever executes inside a Docker build is a script nobody checks.

Exit codes: 0 pass, 1 a failed assertion.
"""

from __future__ import annotations

import os
import pathlib
import sys


def main() -> int:
    # The point is the wheel's own copy, so an inherited BLOODCRAFT_LIBRARY would
    # make the run prove nothing. It is reported rather than ignored silently.
    inherited = os.environ.pop("BLOODCRAFT_LIBRARY", None)
    if inherited:
        print(f"smoke-wheel: ignoring BLOODCRAFT_LIBRARY={inherited!r}", file=sys.stderr)

    import bloodcraft_sdk
    from bloodcraft_sdk import abi

    path = bloodcraft_sdk.default_library_path()
    packaged = pathlib.Path(bloodcraft_sdk.__file__).resolve().parent / "lib"
    inside_package = packaged in path.resolve().parents
    if not inside_package:
        print(f"smoke-wheel: {path} is not the wheel's own library under {packaged}", file=sys.stderr)
        return 1

    library = bloodcraft_sdk.load_library()
    if library.magic() != abi.MAGIC:
        print(f"smoke-wheel: magic {library.magic():#x} != {abi.MAGIC:#x}", file=sys.stderr)
        return 1
    if library.abi_version() != abi.ABI_VERSION:
        print(f"smoke-wheel: abi {library.abi_version()} != {abi.ABI_VERSION}", file=sys.stderr)
        return 1
    if library.channel_offset("magic") != 0:
        print("smoke-wheel: the magic word is not at offset 0", file=sys.stderr)
        return 1

    # A real channel round trip: the creator publishes, an independently opened
    # peer reads the sequence, answers on the action ring, and both are closed.
    # The token comes from this process, so a parallel run cannot collide.
    token = library.process_token(9)
    creator = library.create(token, 4, 4)
    if creator == 0:
        print(f"smoke-wheel: create failed with {abi.code_name(library.last_error())}", file=sys.stderr)
        return 1
    peer = library.open(token)
    if peer == 0:
        library.destroy(creator)
        print(f"smoke-wheel: open failed with {abi.code_name(library.last_error())}", file=sys.stderr)
        return 1

    failures: list[str] = []

    def step(name: str, ok: bool) -> bool:
        if not ok:
            failures.append(name)
        return ok

    try:
        step("produce_reserve", library.produce_reserve(creator, abi.RING_OBS) == abi.OK)
        step("produce_put", library.produce_put(creator, abi.RING_OBS, 0, 7) == abi.OK)
        step("produce_commit", library.produce_commit(creator, abi.RING_OBS) == abi.OK)
        # consume_ready reports 1 for "a frame is waiting", 0 for empty and a
        # negative code for an error: it is not an MCBOT_SHM_OK/0 call.
        step("consume_ready", library.consume_ready(peer, abi.RING_OBS) == 1)
        step("consume_get", library.consume_get(peer, abi.RING_OBS, 0) == 7)
        step("consume_release", library.consume_release(peer, abi.RING_OBS) == abi.OK)
        step("answer_reserve", library.produce_reserve(peer, abi.RING_ACT) == abi.OK)
        step("answer_put", library.produce_put(peer, abi.RING_ACT, 0, 7) == abi.OK)
        step("answer_commit", library.produce_commit(peer, abi.RING_ACT) == abi.OK)
        step("creator_ready", library.consume_ready(creator, abi.RING_ACT) == 1)
        step("creator_get", library.consume_get(creator, abi.RING_ACT, 0) == 7)
        step("creator_release", library.consume_release(creator, abi.RING_ACT) == abi.OK)
    finally:
        library.destroy(peer)
        library.destroy(creator)

    if failures:
        print(f"smoke-wheel: the channel round trip failed: {', '.join(failures)}", file=sys.stderr)
        return 1
    print(
        f"smoke-wheel: ok ({path.name}, magic {library.magic():#x}, "
        f"12 ring steps, round trip 7)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

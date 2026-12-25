#!/usr/bin/env python3
"""Prove an installed wheel can call the C ABI, with no checkout in reach.

This is the acceptance check the specification states for the wheel: a clean
environment that never had Blood installs `bloodcraft_sdk` and calls the C ABI. It
runs against whatever interpreter starts it, so the caller picks the environment
(`python -m venv` on a scratch disk, a container, a user's machine).

Three properties are asserted, and each one is reported separately so a partial
run never reads as a pass:

  1. **The library comes from the wheel.** `bloodcraft_sdk.default_library_path()`
     must resolve inside the installed package, not to a build directory and
     not through `$BLOODCRAFT_LIBRARY`.
  2. **The layout matches the headers.** Every geometry constant the SDK
     mirrors is compared with what the loaded library reports, so a wheel whose
     library and Python module came from different revisions fails here.
  3. **A real channel round trip works through ctypes.** The creator publishes
     a frame, an independently opened peer reads it, answers on the action ring
     and both are destroyed - the same call sequence the Blood core performs.

Exit codes: 0 pass, 1 a failed assertion, 2 the run was refused (wrong
environment).
"""

from __future__ import annotations

import argparse
import pathlib
import sys


def report(name: str, ok: bool, detail: str = "") -> bool:
    print(f"wheel-abi: {'ok  ' if ok else 'FAIL'} {name}{(' - ' + detail) if detail else ''}")
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--require-packaged",
        action="store_true",
        help="refuse the run unless the library resolves inside the installed package",
    )
    parser.add_argument(
        "--allow-untracked",
        action="store_true",
        help="accept a library outside the package (skips the wheel-origin assertion)",
    )
    args = parser.parse_args(argv)

    import os

    if os.environ.get("BLOODCRAFT_LIBRARY"):
        print(
            "wheel-abi: refused - BLOODCRAFT_LIBRARY is set, so the wheel's own library would not be used",
            file=sys.stderr,
        )
        return 2

    import bloodcraft_sdk
    from bloodcraft_sdk import abi

    package_root = pathlib.Path(bloodcraft_sdk.__file__).resolve().parent
    library_path = bloodcraft_sdk.default_library_path()
    inside_package = package_root in library_path.resolve().parents
    if args.require_packaged and not inside_package:
        print(
            f"wheel-abi: refused - {library_path} is not inside {package_root}",
            file=sys.stderr,
        )
        return 2
    if not inside_package and not args.allow_untracked:
        print(
            f"wheel-abi: refused - {library_path} is not inside {package_root}; "
            "pass --allow-untracked to check a checkout build instead",
            file=sys.stderr,
        )
        return 2

    failures = 0
    if not report("the library resolves inside the installed package", inside_package, str(library_path)):
        failures += 1

    library = bloodcraft_sdk.load_library()

    # 2. Every header-mirrored constant against the loaded library.
    geometry = {
        "magic": (library.magic(), abi.MAGIC),
        "channel abi_version": (library.abi_version(), abi.ABI_VERSION),
        "header_bytes": (library.header_bytes(), abi.HEADER_BYTES),
        "channel_size": (library.channel_size(), None),
        "observation_size": (library.observation_size(), abi.OBSERVATION_BYTES),
        "action_size": (library.action_size(), abi.ACTION_BYTES),
        "observation_words": (library.observation_words(), abi.OBS_WORDS),
        "action_words": (library.action_words(), abi.ACT_WORDS),
        "control_words": (library.control_words(), abi.CONTROL_WORDS),
    }
    for name, (observed, expected) in geometry.items():
        if expected is None:
            if not report(f"{name} is positive", observed > 0, str(observed)):
                failures += 1
            continue
        if not report(f"{name} matches the header", observed == expected, f"{observed} == {expected}"):
            failures += 1

    # 3. A real round trip: two handles, one obs frame out, one act frame back.
    token = library.process_token(31)
    creator = library.create(token, 4, 4)
    if creator == 0:
        print(f"wheel-abi: create refused with {abi.code_name(library.last_error())}", file=sys.stderr)
        return 1
    peer = library.open(token)
    if peer == 0:
        library.destroy(creator)
        print(f"wheel-abi: open refused with {abi.code_name(library.last_error())}", file=sys.stderr)
        return 1
    try:
        steps: list[tuple[str, bool, str]] = []
        steps.append(("produce_reserve", library.produce_reserve(creator, abi.RING_OBS) == abi.OK, ""))
        steps.append(("produce_put", library.produce_put(creator, abi.RING_OBS, 0, 99) == abi.OK, ""))
        steps.append(("produce_commit", library.produce_commit(creator, abi.RING_OBS) == abi.OK, ""))
        # consume_ready reports 1 for "a frame is waiting", 0 for empty and a
        # negative code for an error, so it is compared with 1 rather than OK.
        steps.append(("consume_ready", library.consume_ready(peer, abi.RING_OBS) == 1, ""))
        seen = library.consume_get(peer, abi.RING_OBS, 0)
        steps.append(("consume_get", seen == 99, f"seq word {seen}"))
        steps.append(("consume_release", library.consume_release(peer, abi.RING_OBS) == abi.OK, ""))
        steps.append(("answer reserve", library.produce_reserve(peer, abi.RING_ACT) == abi.OK, ""))
        steps.append(("answer put", library.produce_put(peer, abi.RING_ACT, 0, 99) == abi.OK, ""))
        steps.append(("answer commit", library.produce_commit(peer, abi.RING_ACT) == abi.OK, ""))
        steps.append(("creator ready", library.consume_ready(creator, abi.RING_ACT) == 1, ""))
        answered = library.consume_get(creator, abi.RING_ACT, 0)
        steps.append(("creator get", answered == 99, f"seq word {answered}"))
        steps.append(("creator release", library.consume_release(creator, abi.RING_ACT) == abi.OK, ""))
        for name, ok, detail in steps:
            if not report(name, ok, detail):
                failures += 1
    finally:
        library.destroy(peer)
        library.destroy(creator)
        leftover = library.last_error()
    if not report("both handles destroyed", library.live_channels() == 0, f"live {library.live_channels()}"):
        failures += 1
    del leftover

    if failures:
        print(f"wheel-abi: {failures} assertion(s) failed", file=sys.stderr)
        return 1
    print(f"wheel-abi: the installed wheel called the C ABI ({library_path.name}, token {token})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

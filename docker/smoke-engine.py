#!/usr/bin/env python3
"""Build-time smoke test for the Blood half of the C ABI.

libmcbot_engine is compiled from Blood with `--emit cdylib`, so its three
exports are answered by compiled Blood code. Calling them proves the artifact
carries the engine and not just ffi-thin.

The library path is an argument rather than a constant, so the same file runs
inside the image and on a build host (`make package-verify` runs both, because
a script that only executes during a Docker build is never checked).
"""

from __future__ import annotations

import argparse
import ctypes
import pathlib
import sys

# Where the slim and render images install it.
DEFAULT_ENGINE = pathlib.Path("/usr/local/lib/bloodcraft/libmcbot_engine.so")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "--engine",
        type=pathlib.Path,
        default=DEFAULT_ENGINE,
        help=f"the engine shared library (default: {DEFAULT_ENGINE})",
    )
    args = parser.parse_args(argv)
    engine_path = args.engine
    if not engine_path.is_file():
        print(f"smoke-engine: {engine_path} is missing", file=sys.stderr)
        return 1
    engine = ctypes.CDLL(str(engine_path.resolve()))
    # A foreign thread adopts its arena through this entry point; the runtime
    # asks for it before the first call that allocates.
    engine.blood_thread_enter.restype = ctypes.c_int32
    engine.blood_thread_leave.restype = None
    engine.mcbot_engine_abi_version.restype = ctypes.c_uint32
    engine.mcbot_engine_frame_count.restype = ctypes.c_uint32
    engine.mcbot_engine_self_check.restype = ctypes.c_int32

    if engine.blood_thread_enter() != 0:
        print("smoke-engine: blood_thread_enter refused", file=sys.stderr)
        return 1
    try:
        abi_version = engine.mcbot_engine_abi_version()
        frames = engine.mcbot_engine_frame_count()
        status = engine.mcbot_engine_self_check()
    finally:
        engine.blood_thread_leave()

    if abi_version == 0:
        print("smoke-engine: abi version is 0", file=sys.stderr)
        return 1
    if frames == 0:
        print("smoke-engine: the frame table is empty", file=sys.stderr)
        return 1
    if status != 0:
        print(f"smoke-engine: self check failed with stage {status}", file=sys.stderr)
        return 1
    print(f"smoke-engine: ok (abi {abi_version}, frames {frames}, self check 0)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

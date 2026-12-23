#!/usr/bin/env python3
"""Zero-warning gate for the C in ffi-thin.

The Blood side compiles ffi-thin's sources when it links a package that
declares an ffi block, but that compile happens as part of a Blood build and
does not fail on warnings. This gate runs the same compiler over the same
sources with -Werror so a warning can never sneak in through the C door.

--self-test compiles a clean file, a file with an unused variable and a file
with a type error, so the gate proves it both accepts and rejects.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRATCH = ROOT / "build" / "self-test-c"

CLEAN_SOURCE = """#include "mcbot.h"

unsigned sample_abi(void) {
    return (unsigned)mcbot_abi_version();
}
"""

WARNING_SOURCE = """#include "mcbot.h"

unsigned sample_abi(void) {
    int unused_local = 1;
    return (unsigned)mcbot_abi_version();
}
"""

ERROR_SOURCE = """#include "mcbot.h"

unsigned sample_abi(void) {
    return "not a number";
}
"""


def compiler() -> str:
    configured = os.environ.get("CC")
    if configured:
        return configured
    found = shutil.which("clang") or shutil.which("cc")
    if not found:
        raise SystemExit("c-warnings: no C compiler found; set CC")
    return found


def base_flags() -> list[str]:
    configured = os.environ.get("MCBOT_CFLAGS")
    if configured:
        return configured.split()
    flags = ["-std=c11", "-Wall", "-Wextra", "-Werror"]
    if sys.platform == "darwin":
        target = os.environ.get("MACOSX_DEPLOYMENT_TARGET", "15.0")
        flags.extend(["-mmacosx-version-min=" + target])
    return flags


def compile_file(path: pathlib.Path, include_dirs: list[pathlib.Path]) -> tuple[int, str]:
    command = [compiler(), *base_flags(), "-fsyntax-only"]
    for directory in include_dirs:
        command.extend(["-I", str(directory)])
    command.append(str(path))
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=600, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"c-warnings: cannot run {command[0]}: {error}") from error
    return result.returncode, (result.stdout + result.stderr).strip()


def sources(root: pathlib.Path) -> list[pathlib.Path]:
    source_dir = root / "ffi-thin" / "src"
    return sorted(source_dir.glob("*.c"))


def include_dirs(root: pathlib.Path) -> list[pathlib.Path]:
    return [root / "ffi-thin" / "include", root / "ffi-thin" / "src"]


def self_test() -> int:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)
    SCRATCH.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []

    clean = SCRATCH / "clean.c"
    clean.write_text(CLEAN_SOURCE, encoding="utf-8")
    code, output = compile_file(clean, include_dirs(ROOT))
    if code != 0:
        failures.append(f"a clean file was rejected: {output.splitlines()[0] if output else code}")

    warning = SCRATCH / "warning.c"
    warning.write_text(WARNING_SOURCE, encoding="utf-8")
    code, output = compile_file(warning, include_dirs(ROOT))
    if code == 0:
        failures.append("a file with an unused variable passed -Werror")

    broken = SCRATCH / "error.c"
    broken.write_text(ERROR_SOURCE, encoding="utf-8")
    code, output = compile_file(broken, include_dirs(ROOT))
    if code == 0:
        failures.append("a file with a type error compiled")

    shutil.rmtree(SCRATCH, ignore_errors=True)
    if failures:
        for failure in failures:
            print(f"  selftest FAIL: {failure}", file=sys.stderr)
        print(f"c-warnings: {len(failures)} self-test case(s) failed", file=sys.stderr)
        return 1
    print("c-warnings: self-test ok (clean accepted, warning and error rejected)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    files = sources(ROOT)
    if not files:
        print("c-warnings: ffi-thin/src holds no sources", file=sys.stderr)
        return 1

    failures = 0
    for path in files:
        code, output = compile_file(path, include_dirs(ROOT))
        if code != 0:
            failures += 1
            print(f"c-warnings: {path.relative_to(ROOT)} failed -Werror", file=sys.stderr)
            for line in output.splitlines():
                print(f"  {line}", file=sys.stderr)
    if failures:
        return 1
    print(f"c-warnings: {len(files)} ffi-thin source(s) compile warning-free ({' '.join(base_flags())})")
    return 0


if __name__ == "__main__":
    sys.exit(main())

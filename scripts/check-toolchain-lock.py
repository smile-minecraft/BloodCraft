#!/usr/bin/env python3
"""Toolchain pin gate.

Fails when the Blood toolchain is not exactly the version this repository was
written against, or when the ABI revisions recorded in scripts/toolchain.lock
drift from workspace.blood, ffi-thin's headers or the committed codegen output.

Everything is expressed as a pure audit() over text and environment so
--self-test can prove the gate rejects each kind of mismatch without needing a
second compiler installation.
"""

from __future__ import annotations

import argparse
import os
import pathlib
import re
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
LOCK_PATH = ROOT / "scripts" / "toolchain.lock"
WORKSPACE_PATH = ROOT / "workspace.blood"
HEADER_PATH = ROOT / "ffi-thin" / "include" / "mcbot.h"
SHM_HEADER_PATH = ROOT / "ffi-thin" / "include" / "mcbot_shm.h"
GENERATED_PATH = ROOT / "packages" / "mc_proto" / "src" / "generated.blood"

REQUIRED_KEYS = ("blood_version", "mcbot_abi_version", "mcbot_shm_abi_version", "frame_abi")
CACHE_VARS = ("BLOOD_CACHE_DIR", "TMPDIR")

PIN_PATTERN = re.compile(r'\btoolchain\s*:\s*"([^"]*)"')
INSTALLED_PATTERN = re.compile(r"^blood\s+(\d+\.\d+\.\d+)\b", re.MULTILINE)
PROBE_ENV = {"BLOOD_TOOLCHAIN": "local"}
SELF_TEST_SCRATCH = ROOT / "build" / "self-test-toolchain"
GENERATED_ABI_PATTERN = re.compile(r"pub\s+const\s+FRAME_ABI\s*:\s*u32\s*=\s*(\d+)u32")


def parse_lock(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, separator, value = stripped.partition("=")
        if not separator:
            continue
        values[key.strip()] = value.strip()
    return values


def parse_pin(text: str) -> str | None:
    match = PIN_PATTERN.search(text)
    return match.group(1) if match else None


def parse_macro(text: str, name: str) -> int | None:
    match = re.search(rf"^\s*#\s*define\s+{re.escape(name)}\s+(\d+)\s*$", text, re.MULTILINE)
    return int(match.group(1)) if match else None


def parse_generated_abi(text: str) -> int | None:
    match = GENERATED_ABI_PATTERN.search(text)
    return int(match.group(1)) if match else None


def parse_installed(text: str) -> str | None:
    """Read the version from a `blood -V` line, never from a substring of it.

    Only stdout is ever passed here, and the line must start with the binary
    naming itself and its version. A toolchain notice such as "toolchain 9.9.9
    pinned by ./workspace.blood; auto-installing..." is not a version report.
    """
    match = INSTALLED_PATTERN.search(text)
    return match.group(1) if match else None


def cache_violations(env: dict[str, str], root: pathlib.Path) -> list[str]:
    problems: list[str] = []
    resolved_root = root.resolve()
    for name in CACHE_VARS:
        value = env.get(name)
        if not value:
            problems.append(f"{name} is unset; every cache and temporary file must stay inside the checkout")
            continue
        try:
            resolved = pathlib.Path(value).resolve()
        except OSError:
            problems.append(f"{name}={value} is not a usable path")
            continue
        if resolved != resolved_root and resolved_root not in resolved.parents:
            problems.append(f"{name}={value} escapes the checkout; set it inside {resolved_root}")
    return problems


def audit(
    *,
    lock_text: str,
    workspace_text: str,
    installed_version: str | None,
    header_text: str,
    shm_header_text: str,
    generated_text: str,
    env: dict[str, str],
    root: pathlib.Path = ROOT,
) -> list[str]:
    problems: list[str] = []
    lock = parse_lock(lock_text)
    for key in REQUIRED_KEYS:
        if key not in lock:
            problems.append(f"scripts/toolchain.lock is missing {key}")
    if problems:
        return problems

    pin = parse_pin(workspace_text)
    if pin is None:
        problems.append('workspace.blood does not pin a toolchain: add toolchain: "<version>" inside Workspace { ... }')
    elif pin != lock["blood_version"]:
        problems.append(
            f"workspace.blood pins {pin} but scripts/toolchain.lock pins {lock['blood_version']}"
        )

    if installed_version is None:
        problems.append("could not read the installed Blood version (blood -V produced nothing usable)")
    elif installed_version != lock["blood_version"]:
        problems.append(
            f"the installed Blood compiler is {installed_version} but this repository requires {lock['blood_version']}; "
            "install the pinned toolchain instead of loosening the pin"
        )

    expected_abi = int(lock["mcbot_abi_version"])
    actual_abi = parse_macro(header_text, "MCBOT_ABI_VERSION")
    if actual_abi is None:
        problems.append("ffi-thin/include/mcbot.h does not define MCBOT_ABI_VERSION")
    elif actual_abi != expected_abi:
        problems.append(f"mcbot.h declares MCBOT_ABI_VERSION {actual_abi} but the lock pins {expected_abi}")

    expected_shm_abi = int(lock["mcbot_shm_abi_version"])
    actual_shm_abi = parse_macro(shm_header_text, "MCBOT_SHM_ABI_VERSION")
    if actual_shm_abi is None:
        problems.append("ffi-thin/include/mcbot_shm.h does not define MCBOT_SHM_ABI_VERSION")
    elif actual_shm_abi != expected_shm_abi:
        problems.append(
            f"mcbot_shm.h declares MCBOT_SHM_ABI_VERSION {actual_shm_abi} but the lock pins {expected_shm_abi}"
        )

    expected_frame_abi = int(lock["frame_abi"])
    actual_frame_abi = parse_generated_abi(generated_text)
    if actual_frame_abi is None:
        problems.append("packages/mc_proto/src/generated.blood does not declare FRAME_ABI")
    elif actual_frame_abi != expected_frame_abi:
        problems.append(
            f"generated.blood declares frame ABI {actual_frame_abi} but the lock pins {expected_frame_abi}"
        )

    problems.extend(cache_violations(env, root))
    return problems


def installed_version(binary: pathlib.Path) -> str | None:
    """Probe the installed compiler without letting it act on the workspace pin.

    BLOOD_TOOLCHAIN=local keeps the probe offline: a mismatched pin must be
    reported by the gate, never repaired by the compiler reaching out to the
    network and writing to ~/.blood. A non-zero exit is not a version report,
    and neither is anything printed on stderr, so only a successful run's
    stdout is parsed.
    """
    env = dict(os.environ)
    env.update(PROBE_ENV)
    for args in (["-V"], ["--version"]):
        try:
            result = subprocess.run(
                [str(binary), *args],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=env,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        parsed = parse_installed(result.stdout)
        if parsed:
            return parsed
    return None


def write_fake_binary(directory: pathlib.Path, name: str, body: str) -> pathlib.Path:
    path = directory / name
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def self_test() -> int:
    good_lock = LOCK_PATH.read_text(encoding="utf-8")
    good_workspace = 'Workspace {\n    members: []\n    toolchain: "0.0.19"\n}\n'
    good_header = "#define MCBOT_ABI_VERSION 1\n"
    good_shm = "#define MCBOT_SHM_ABI_VERSION 1\n"
    good_generated = "namespace mc_proto\n\npub const FRAME_ABI: u32 = 1u32\n"
    good_env = {"BLOOD_CACHE_DIR": str(ROOT / ".tmp" / "cache"), "TMPDIR": str(ROOT / ".tmp" / "tmp")}

    def run(
        *,
        lock_text: str = good_lock,
        workspace_text: str = good_workspace,
        installed_version: str | None = "0.0.19",
        header_text: str = good_header,
        shm_header_text: str = good_shm,
        generated_text: str = good_generated,
        env: dict[str, str] | None = None,
    ) -> list[str]:
        return audit(
            lock_text=lock_text,
            workspace_text=workspace_text,
            installed_version=installed_version,
            header_text=header_text,
            shm_header_text=shm_header_text,
            generated_text=generated_text,
            env=dict(good_env) if env is None else env,
            root=ROOT,
        )

    cases: list[tuple[str, list[str]]] = [
        ("a matching pin passes", []),
        ("a missing pin is rejected", run(workspace_text="Workspace {\n    members: []\n}\n")),
        (
            "a different pin is rejected",
            run(workspace_text='Workspace {\n    toolchain: "0.0.20"\n}\n'),
        ),
        ("a different compiler build is rejected", run(installed_version="0.0.20")),
        ("an unreadable compiler version is rejected", run(installed_version=None)),
        ("an ABI drift in mcbot.h is rejected", run(header_text="#define MCBOT_ABI_VERSION 2\n")),
        ("a missing ABI macro is rejected", run(header_text="#define OTHER 1\n")),
        ("a SHM ABI drift is rejected", run(shm_header_text="#define MCBOT_SHM_ABI_VERSION 9\n")),
        ("a frame ABI drift is rejected", run(generated_text="pub const FRAME_ABI: u32 = 4u32\n")),
        ("a lock without keys is rejected", run(lock_text="blood_version = 0.0.19\n")),
        (
            "a cache outside the checkout is rejected",
            run(env={"BLOOD_CACHE_DIR": "/tmp/blood-cache", "TMPDIR": str(ROOT / ".tmp" / "tmp")}),
        ),
        ("an unset cache variable is rejected", run(env={"TMPDIR": str(ROOT / ".tmp" / "tmp")})),
    ]

    # The probe is tested with fake compilers: the installed version must come
    # from a successful run's stdout, never from the pin notice a workspace
    # mismatch prints.
    scratch = SELF_TEST_SCRATCH
    if scratch.exists():
        shutil.rmtree(scratch)
    scratch.mkdir(parents=True, exist_ok=True)

    probe_cases: list[tuple[str, str, str | None]] = [
        (
            "a compiler that only prints the pinned toolchain notice has no installed version",
            "echo 'toolchain 9.9.9 pinned by ./workspace.blood; auto-installing...' >&2\nexit 1\n",
            None,
        ),
        (
            "a compiler that reports its version on stdout is read",
            "echo 'blood 0.0.19 (#fake0000, store vintage #00000000)'\n",
            "0.0.19",
        ),
        (
            "a compiler that exits non-zero is not believed even with a version on stdout",
            "echo 'blood 0.0.19 (#fake0000)'\nexit 3\n",
            None,
        ),
        (
            "a compiler that prints its version on stderr only is not read",
            "echo 'blood 0.0.19 (#fake0000)' >&2\n",
            None,
        ),
        (
            "the probe forces BLOOD_TOOLCHAIN=local so a pin mismatch cannot trigger a download",
            "if [ x${BLOOD_TOOLCHAIN}x != xlocalx ]; then echo 'blood 0.0.20'; exit 0; fi\necho 'blood 0.0.19'\n",
            "0.0.19",
        ),
    ]

    doctored_lock = good_lock.replace("blood_version = 0.0.19", "blood_version = 9.9.9")
    doctored_workspace = 'Workspace {\n    members: []\n    toolchain: "9.9.9"\n}\n'
    notice_binary = write_fake_binary(
        scratch,
        "fake-pin-notice.sh",
        "echo 'toolchain 9.9.9 pinned by ./workspace.blood; auto-installing...' >&2\nexit 1\n",
    )
    cases.append(
        (
            "a pin, a lock and a compiler that only announces the pin are rejected",
            run(
                lock_text=doctored_lock,
                workspace_text=doctored_workspace,
                installed_version=installed_version(notice_binary),
            ),
        )
    )

    failures = 0
    for label, body, expected in probe_cases:
        observed = installed_version(write_fake_binary(scratch, f"fake-{len(cases)}-{expected}.sh", body))
        if observed != expected:
            print(f"  selftest FAIL: {label} -> probed {observed!r}, expected {expected!r}")
            failures += 1

    for label, problems in cases:
        expected_clean = label == "a matching pin passes"
        if expected_clean and problems:
            print(f"  selftest FAIL: {label} -> {problems}")
            failures += 1
        elif not expected_clean and not problems:
            print(f"  selftest FAIL: {label} was accepted")
            failures += 1
    shutil.rmtree(scratch, ignore_errors=True)
    if failures:
        print(f"toolchain-lock: {failures} self-test case(s) failed")
        return 1
    total = len(cases) + len(probe_cases)
    print(f"toolchain-lock: self-test ok ({total} cases)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    binary = pathlib.Path(os.environ.get("BLOOD") or (pathlib.Path.home() / ".blood" / "default" / "blood"))
    problems = audit(
        lock_text=LOCK_PATH.read_text(encoding="utf-8"),
        workspace_text=WORKSPACE_PATH.read_text(encoding="utf-8"),
        installed_version=installed_version(binary),
        header_text=HEADER_PATH.read_text(encoding="utf-8"),
        shm_header_text=SHM_HEADER_PATH.read_text(encoding="utf-8"),
        generated_text=GENERATED_PATH.read_text(encoding="utf-8"),
        env=dict(os.environ),
    )
    if problems:
        print("toolchain-lock: refused", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    locked = parse_lock(LOCK_PATH.read_text(encoding="utf-8")).get("blood_version", "the pinned version")
    print(f"toolchain-lock: pinned toolchain {locked} and ABI revisions match")
    return 0


if __name__ == "__main__":
    sys.exit(main())

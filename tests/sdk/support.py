"""Shared helpers for the Python SDK tests."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SDK_SRC = ROOT / "sdk" / "python" / "src"
TESTS_DIR = pathlib.Path(__file__).resolve().parent
BLOODCRAFT = pathlib.Path(os.environ.get("BLOODCRAFT", ROOT / "build" / "bin" / "bloodcraft"))
# The Python reference core stays importable for its deterministic
# observation builder (build_observation), but no test launches it: the
# process under test is bloodcraft's shm-core driver.
CORE_REFERENCE = TESTS_DIR / "core_peer.py"
BENCH_LATENCY = TESTS_DIR / "bench_latency.py"


def ensure_paths() -> None:
    for entry in (str(SDK_SRC), str(TESTS_DIR)):
        if entry not in sys.path:
            sys.path.insert(0, entry)


ensure_paths()


def detect_shared_memory() -> tuple[bool, str]:
    """Try one create/destroy cycle to learn whether this process may shm_open."""
    try:
        from bloodcraft_sdk import abi
        from bloodcraft_sdk.library import load_library
    except Exception as error:  # pragma: no cover - depends on the sandbox
        return False, f"SDK import failed: {error}"
    try:
        library = load_library()
    except Exception as error:
        return False, f"libmcbot unavailable: {error}"
    token = library.process_token(int.from_bytes(os.urandom(4), "little"))
    handle = library.create(token, 2, 2)
    if handle == 0:
        code = library.last_error()
        return False, f"shm_open/create refused with {abi.code_name(code)} ({code})"
    library.destroy(handle)
    return True, ""


SHM_AVAILABLE, SHM_REASON = detect_shared_memory()
REQUIRE_SHM = os.environ.get("BLOODCRAFT_REQUIRE_SHM") == "1"


def requires_shm(cls):
    """Skip shm tests when the sandbox forbids shm_open unless strict mode is on."""
    if SHM_AVAILABLE:
        return cls
    if REQUIRE_SHM:
        raise RuntimeError(f"BLOODCRAFT_REQUIRE_SHM=1 but shared memory is unavailable: {SHM_REASON}")
    return unittest.skip(f"shared memory unavailable: {SHM_REASON}")(cls)


def fresh_token(library) -> int:
    salt = int.from_bytes(os.urandom(4), "little")
    token = library.process_token(salt)
    if token == 0:
        token = library.process_token(salt ^ 0xA5A5A5A5)
    return token


def core_peer_command(token: int, *, mode: str, ticks: int, **options) -> list[str]:
    """The command line that starts bloodcraft's shm-core driver for a test."""
    command = [
        str(BLOODCRAFT),
        "shm-core",
        "--token",
        str(token),
        "--mode",
        mode,
        "--ticks",
        str(ticks),
    ]
    for key, value in options.items():
        if value is None:
            continue
        flag = "--" + key.replace("_", "-")
        command.extend([flag, str(value)])
    return command


def assert_bloodcraft_binary(command: list[str]) -> None:
    """Refuse anything but the built bloodcraft binary as the core under test."""
    executable = pathlib.Path(command[0]).resolve()
    expected = BLOODCRAFT.resolve()
    if executable != expected:
        raise AssertionError(f"core driver is {executable}, expected {expected}")
    if not (expected.is_file() and os.access(expected, os.X_OK)):
        raise AssertionError(f"no executable bloodcraft binary at {expected}; run make build")


def start_core_peer(token: int, *, mode: str, ticks: int, **options) -> subprocess.Popen:
    """Spawn bloodcraft's shm-core driver for an end-to-end test."""
    command = core_peer_command(token, mode=mode, ticks=ticks, **options)
    assert_bloodcraft_binary(command)
    return subprocess.Popen(
        command,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def finish_core_peer(process: subprocess.Popen, *, timeout: float = 30.0) -> dict:
    """Wait for the core driver and return the JSON summary it printed."""
    stdout, stderr = process.communicate(timeout=timeout)
    payload = None
    for line in stdout.splitlines():
        if line.startswith("core-peer: "):
            payload = json.loads(line[len("core-peer: ") :])
    if payload is None:
        raise AssertionError(
            f"core peer printed no summary (exit {process.returncode})\nstdout:\n{stdout}\nstderr:\n{stderr}"
        )
    if process.returncode != 0 or not payload.get("ok"):
        raise AssertionError(
            f"core peer failed (exit {process.returncode}): {payload}\nstderr:\n{stderr}"
        )
    return payload


def deterministic_action(index: int, seed: int = 0, obs=None) -> dict:
    """A cheap reproducible action dict that depends on (seed, index) and optionally obs.

    Pure Python on purpose: the live end-to-end test measures the action
    round trip, so the policy side cannot spend hundreds of microseconds
    constructing a numpy generator per step.
    """
    state = ((int(seed) * 1_000_003 + int(index)) & 0xFFFFFFFF) | 1

    def unit() -> float:
        nonlocal state
        state ^= (state << 13) & 0xFFFFFFFF
        state ^= state >> 17
        state ^= (state << 5) & 0xFFFFFFFF
        state &= 0xFFFFFFFF
        return state / 4294967295.0 * 2.0 - 1.0

    def fold(value) -> float:
        x = float(value)
        return 0.25 * x / (64.0 + abs(x))

    move = [unit(), unit()]
    look = [unit(), unit()]
    if obs is not None:
        # Fold the observation in so a different core seed changes the action.
        # x / (64 + |x|) is bounded and strictly increasing, so distinct
        # feature values stay distinct without saturating like tanh would.
        features = obs
        move[0] = max(-1.0, min(1.0, move[0] + fold(features[0])))
        move[1] = max(-1.0, min(1.0, move[1] + fold(features[2])))
        look[0] = max(-1.0, min(1.0, look[0] + fold(features[3])))
        look[1] = max(-1.0, min(1.0, look[1] + fold(features[4])))
    buttons = [1 if unit() > 0.0 else 0 for _ in range(8)]
    action_code = min(9, int((unit() + 1.0) * 5.0))
    hotbar_slot = min(8, int((unit() + 1.0) * 4.5))
    return {
        "move": move,
        "look": look,
        "buttons": buttons,
        "action_code": action_code,
        "hotbar_slot": hotbar_slot,
    }

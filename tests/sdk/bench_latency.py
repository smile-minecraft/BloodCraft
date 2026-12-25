#!/usr/bin/env python3
"""Rerunnable 20 Hz round-trip latency benchmark for the SDK live path.

The benchmark spawns bloodcraft's shm-core driver (the real mc_core tick path in
build/bin/bloodcraft) in bench mode: it paces ticks at --hz (default 20 Hz),
publishes an observation, and measures from the moment the observation
commit returns to the moment the policy's matching action frame becomes
visible (mcbot_shm_wait + consume). A BloodCraftEnv(live) in this process answers
every tick through the normal SDK path.

Prints one JSON line with p50/p95/p99/max in microseconds and exits non-zero
unless p95 < --threshold-us (default 1000 us = 1 ms). Run it with the venv
that has numpy, torch and gymnasium installed:

    <venv>/bin/python tests/sdk/bench_latency.py --ticks 200 --hz 20
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python" / "src"))

from bloodcraft_sdk.env import LIVE, BloodCraftEnv, default_action
from bloodcraft_sdk.library import load_library

BLOODCRAFT = ROOT / "build" / "bin" / "bloodcraft"


def parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ticks", type=int, default=200)
    parser.add_argument("--hz", type=float, default=20.0)
    parser.add_argument("--timeout-ms", type=int, default=40)
    parser.add_argument("--threshold-us", type=float, default=1000.0)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--obs-slots", type=int, default=16)
    parser.add_argument("--act-slots", type=int, default=16)
    parser.add_argument("--start-delay-ms", type=int, default=400)
    parser.add_argument("--final-grace-ms", type=int, default=20)
    parser.add_argument("--library", default=None)
    parser.add_argument("--json", default=None, help="also write the report JSON to this path")
    return parser.parse_args(argv)


def parse_core_summary(stdout: str, result_path: pathlib.Path) -> dict:
    if result_path.is_file():
        return json.loads(result_path.read_text(encoding="utf-8"))
    for line in stdout.splitlines():
        if line.startswith("core-peer: "):
            return json.loads(line[len("core-peer: ") :])
    return {}


def run_benchmark(args) -> dict:
    library = load_library(args.library)
    salt = int.from_bytes(os.urandom(4), "little")
    token = library.process_token(salt)
    if token == 0:
        token = library.process_token(salt ^ 0xA5A5A5A5)

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="bloodcraft-bench-"))
    result_path = workdir / "core.json"
    if not (BLOODCRAFT.is_file() and os.access(BLOODCRAFT, os.X_OK)):
        raise RuntimeError(f"no executable bloodcraft binary at {BLOODCRAFT}; run make build")
    command = [
        str(BLOODCRAFT),
        "shm-core",
        "--mode",
        "bench",
        "--token",
        str(token),
        "--ticks",
        str(args.ticks),
        "--hz",
        str(args.hz),
        "--timeout-ms",
        str(args.timeout_ms),
        "--seed",
        str(args.seed),
        "--obs-slots",
        str(args.obs_slots),
        "--act-slots",
        str(args.act_slots),
        "--start-delay-ms",
        str(args.start_delay_ms),
        "--final-grace-ms",
        str(args.final_grace_ms),
        "--result",
        str(result_path),
    ]
    if args.library:
        command.extend(["--library", args.library])

    process = subprocess.Popen(
        command,
        cwd=str(ROOT),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    env = BloodCraftEnv(
        token,
        mode=LIVE,
        library_path=args.library,
        obs_timeout_ms=max(1000, args.timeout_ms * 20),
        act_timeout_ms=max(200, args.timeout_ms * 10),
    )
    steps = 0
    dropped = 0
    action = default_action()
    try:
        env.reset(seed=args.seed)
        while True:
            _, _, terminated, truncated, info = env.step(action)
            steps += 1
            dropped += int(info["dropped"])
            if terminated or truncated:
                break
            if steps > args.ticks + 5:
                raise RuntimeError("benchmark policy overran the core's ticks")
    finally:
        env.close()
        try:
            stdout, stderr = process.communicate(
                timeout=max(30.0, args.ticks / max(args.hz, 0.01) * 3.0 + 30.0)
            )
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate()
    core = parse_core_summary(stdout, result_path)
    shutil.rmtree(workdir, ignore_errors=True)
    if process.returncode != 0 or not core.get("ok"):
        raise RuntimeError(
            f"core peer failed (exit {process.returncode}): {core}\nstderr:\n{stderr}"
        )
    latency = core["latency_us"]
    assert latency is not None, "bench mode must report latency_us"
    ok = (
        core["answered"] == args.ticks
        and core["safe_default"] == 0
        and core["stale"] == 0
        and core["heartbeat_failed"] == 0
        and latency["count"] == args.ticks
        and latency["p95"] < args.threshold_us
        and steps == args.ticks
    )
    return {
        "ok": bool(ok),
        "ticks": core["ticks"],
        "answered": core["answered"],
        "safe_default": core["safe_default"],
        "stale": core["stale"],
        "steps": steps,
        "dropped": dropped,
        "hz": args.hz,
        "threshold_us": args.threshold_us,
        "p50_us": latency["p50"],
        "p95_us": latency["p95"],
        "p99_us": latency["p99"],
        "max_us": latency["max"],
        "mean_us": latency["mean"],
        "elapsed_ms": core["elapsed_ms"],
        "ticks_per_s": core["ticks_per_s"],
        "actions_sha256": core["actions_sha256"],
    }


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        report = run_benchmark(args)
    except Exception as error:
        report = {"ok": False, "error": f"{type(error).__name__}: {error}"}
        print(json.dumps(report, sort_keys=True), flush=True)
        return 2
    print(json.dumps(report, sort_keys=True), flush=True)
    if args.json:
        path = pathlib.Path(args.json)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())

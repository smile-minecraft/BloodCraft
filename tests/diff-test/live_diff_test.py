#!/usr/bin/env python3
"""Live dual-server runner for `bloodcraft diff-test`.

Refuses to send anything to any server unless `--allow-world-changes` is passed,
matching the live probe safety contract.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
DEFAULT_BLOODCRAFT = os.path.abspath(
    os.environ.get("BLOODCRAFT", os.path.join(ROOT, "build", "bin", "bloodcraft"))
)
DEFAULT_SCENARIO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample.scenario")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="live_diff_test.py",
        description="Run `bloodcraft diff-test` against two live servers (or a single server self-check).",
    )
    parser.add_argument(
        "--allow-world-changes",
        action="store_true",
        help="Required opt-in before connecting bots to live Minecraft servers.",
    )
    parser.add_argument("--server-a", default="127.0.0.1:25565", help="First server HOST[:PORT].")
    parser.add_argument("--server-b", default="127.0.0.1:25565", help="Second server HOST[:PORT].")
    parser.add_argument("--scenario", default=DEFAULT_SCENARIO, help="Scenario file path.")
    parser.add_argument("--bloodcraft", default=DEFAULT_BLOODCRAFT, help="Path to the built bloodcraft binary.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output from bloodcraft diff-test.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.allow_world_changes:
        print(
            "live_diff_test: refusing to connect to live servers without --allow-world-changes",
            file=sys.stderr,
        )
        return 2
    if not os.path.isfile(args.bloodcraft):
        print(
            f"live_diff_test: bloodcraft binary not found at {args.bloodcraft}; run `make build` first",
            file=sys.stderr,
        )
        return 1
    if not os.path.isfile(args.scenario):
        print(f"live_diff_test: scenario file not found at {args.scenario}", file=sys.stderr)
        return 1
    cmd = [
        args.bloodcraft,
        "diff-test",
        "--server-a",
        args.server_a,
        "--server-b",
        args.server_b,
        "--scenario",
        args.scenario,
    ]
    if args.json:
        cmd.append("--json")
    completed = subprocess.run(cmd, check=False)
    return completed.returncode


if __name__ == "__main__":
    raise SystemExit(main())

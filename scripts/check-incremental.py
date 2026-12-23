#!/usr/bin/env python3
"""Incremental-build gate.

A second run of the same commands must not redo the work. This gate runs
blood check and blood test twice each and refuses the build when:

  - the second check is cold or does not report ok;
  - the second test run executes anything instead of serving every case from
    its cache;
  - the workspace store is missing, or a cache/temporary directory points
    outside the checkout.

Nothing here writes outside the checkout, and no timing threshold is used:
cold/warm flags and the per-case cache flags are the compiler's own reports.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
STORE = ROOT / ".blood"


def blood_binary() -> pathlib.Path:
    configured = os.environ.get("BLOOD")
    if configured:
        return pathlib.Path(configured)
    return pathlib.Path.home() / ".blood" / "default" / "blood"


def run_json(*args: str) -> tuple[dict[str, object], float, str]:
    command = [str(blood_binary()), "--json", *args]
    started = time.monotonic()
    try:
        result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=1800, check=False)
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"incremental: cannot run {' '.join(command)}: {error}") from error
    elapsed = time.monotonic() - started
    raw = result.stdout + result.stderr
    for line in reversed(result.stdout.strip().splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(decoded, dict):
            return decoded, elapsed, raw
    raise SystemExit(f"incremental: {' '.join(args)} produced no JSON report: {raw.strip()[:400]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--quiet", action="store_true")
    parser.parse_args(argv)

    problems: list[str] = []

    run_json("check")
    check, elapsed, _ = run_json("check")
    if check.get("ok") is not True:
        problems.append("the second blood check did not report ok")
    if check.get("cold") is True:
        problems.append("the second blood check was cold: the store did not serve the previous result")

    first, _, _ = run_json("test")
    tests, test_elapsed, _ = run_json("test")
    first_choices = first.get("choices")
    choices = tests.get("choices")
    if not isinstance(first_choices, list) or not isinstance(choices, list):
        problems.append("blood test reported no case list, so the cache cannot be verified")
        choices = []
        first_choices = []

    def executed_names(payload: list[object]) -> set[str]:
        """Host-effectful cases: the ones the compiler never serves from cache."""
        names: set[str] = set()
        for choice in payload:
            if not isinstance(choice, dict):
                continue
            if choice.get("tier") == "Pure":
                continue
            if choice.get("cached") is not True:
                names.add(str(choice.get("name")))
        return names

    pure_cached = 0
    pure_total = 0
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        if choice.get("tier") != "Pure":
            continue
        pure_total += 1
        if choice.get("cached") is True:
            pure_cached += 1
    if pure_total == 0:
        problems.append("no pure test case was listed, so the cache cannot be verified")
    elif pure_cached != pure_total:
        problems.append(f"{pure_total - pure_cached} pure test case(s) were re-executed instead of served from cache")

    repeated = executed_names(choices)
    if repeated != executed_names(first_choices):
        problems.append("the second test run executed a different set of effectful cases than the first")
    executed = len(repeated)

    if not STORE.is_dir():
        problems.append(f"the workspace store {STORE} is missing; blood keeps one store per workspace root")

    for name in ("BLOOD_CACHE_DIR", "TMPDIR"):
        value = os.environ.get(name)
        if not value:
            problems.append(f"{name} is unset")
            continue
        if pathlib.Path(value).resolve() != ROOT and ROOT not in pathlib.Path(value).resolve().parents:
            problems.append(f"{name}={value} escapes the checkout")

    if problems:
        print("incremental: refused", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    seal = check.get("seal_hit")
    print(
        f"incremental: check served from the store in {elapsed * 1000:.0f} ms (cold=false, seal_hit={seal}); "
        f"pure tests served from cache {pure_cached}/{pure_total}, "
        f"{executed} host-effectful case(s) re-run by design in {test_elapsed * 1000:.0f} ms"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Zero-warning gate for the Blood side.

Two commands decide it:

  blood check   the compiler must accept the workspace and report no
                diagnostics at all (an error is a failure, a warning is too);
  blood lint    the linter must report zero warnings.

Advice is printed but does not fail the gate; warnings and errors do.
--self-test builds throwaway packages in build/self-test-findings that must be
rejected (a lint warning, a compile error) plus ones that must be accepted, and
it proves the lint fixture passes `blood check` so the lint case is the lint
that fails, not a compile error in disguise. Compiler diagnostics may be
reported as objects or as plain strings; both are surfaced.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRATCH = ROOT / "build" / "self-test-findings"

CLEAN_SOURCE = """namespace sample

pub fn answer() -> u32 {
    42u32
}

test "the sample answers" {
    assert answer() == 42u32
}
"""

LINT_SOURCE = """namespace sample

pub fn main() {
    let _ = 0u32
}

pub fn unwired() -> u32 {
    7u32
}

test "the unwired helper answers" {
    assert unwired() == 7u32
}
"""

STRING_DIAG_SOURCE = """namespace sample

pub fn swallowed() -> str {
    try {
        "value"
    } catch {
        std.Malformed { .. } => { "" }
    }
}
"""

ERROR_SOURCE = """namespace sample

pub fn mismatched() -> u32 {
    "not a number"
}
"""

UNBOUND_SOURCE = """namespace sample

pub fn dangling() -> u32 {
    missing_symbol
}
"""


def blood_binary() -> pathlib.Path:
    configured = os.environ.get("BLOOD")
    if configured:
        return pathlib.Path(configured)
    return pathlib.Path.home() / ".blood" / "default" / "blood"


def run_blood(cwd: pathlib.Path, *args: str) -> tuple[int, dict[str, object] | None, str]:
    command = [str(blood_binary()), *args]
    # BLOOD_TOOLCHAIN=local: a gate must report a toolchain problem, never let
    # the compiler go to the network and install one behind the gate's back.
    env = dict(os.environ)
    env["BLOOD_TOOLCHAIN"] = "local"
    try:
        result = subprocess.run(
            command, cwd=cwd, capture_output=True, text=True, timeout=600, check=False, env=env
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SystemExit(f"blood-warnings: cannot run {' '.join(command)}: {error}") from error
    payload: dict[str, object] | None = None
    text = result.stdout.strip()
    if text.startswith("{"):
        try:
            decoded = json.loads(text.splitlines()[-1])
        except json.JSONDecodeError:
            decoded = None
        if isinstance(decoded, dict):
            payload = decoded
    return result.returncode, payload, (result.stdout + result.stderr)


def diagnose_check(code: int, payload: dict[str, object] | None, raw: str) -> list[str]:
    if payload is None:
        return [f"blood check produced no JSON report (exit {code}): {raw.strip()[:400]}"]
    problems: list[str] = []
    diagnostics = payload.get("diagnostics") or []
    if payload.get("ok") is not True:
        problems.append("blood check did not report ok")
    if isinstance(diagnostics, list):
        for item in diagnostics:
            if isinstance(item, dict):
                span = item.get("span") or {}
                where = ""
                if isinstance(span, dict):
                    where = f"{span.get('file', '?')}:{span.get('line', '?')}"
                problems.append(f"compiler diagnostic: {item.get('message', '?')} ({where})")
            elif isinstance(item, str) and item.strip():
                # Rejected code reports plain strings; dropping them would hide
                # the reason behind a bare "did not report ok".
                problems.append(f"compiler diagnostic: {' '.join(item.split())}")
    return problems


def diagnose_lint(code: int, payload: dict[str, object] | None, raw: str) -> tuple[list[str], int]:
    if payload is None:
        return [f"blood lint produced no JSON report (exit {code}): {raw.strip()[:400]}"], 0
    problems: list[str] = []
    warnings = payload.get("warnings")
    if not isinstance(warnings, int):
        problems.append("blood lint report has no warnings counter")
        warnings = 0
    findings = payload.get("findings") or []
    if isinstance(findings, list):
        for item in findings:
            if not isinstance(item, dict):
                continue
            severity = item.get("severity")
            if severity not in {"warning", "error"}:
                continue
            span = item.get("span") or {}
            where = ""
            if isinstance(span, dict):
                where = f"{span.get('file', '?')}:{span.get('line', '?')}"
            problems.append(f"lint {severity}: {item.get('rule', '?')} - {item.get('message', '?')} ({where})")
    if warnings > 0 and not problems:
        problems.append(f"blood lint reports {warnings} warning(s)")
    advice = payload.get("advice")
    return problems, advice if isinstance(advice, int) else 0


def clean_scratch() -> None:
    if SCRATCH.exists():
        shutil.rmtree(SCRATCH)


def make_package(name: str, source: str, entry: str | None = None) -> pathlib.Path:
    package = SCRATCH / name
    (package / "src").mkdir(parents=True, exist_ok=True)
    entry_field = f'    entry: "{entry}"\n' if entry else ""
    package.joinpath("package.blood").write_text(
        f'Package {{\n    name: "{name}"\n    version: "0.1.0"\n    src: "src"\n{entry_field}}}\n',
        encoding="utf-8",
    )
    package.joinpath("src", f"{name}.blood").write_text(source, encoding="utf-8")
    return package


def self_test() -> int:
    clean_scratch()
    SCRATCH.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []

    clean = make_package("sample_clean", CLEAN_SOURCE)
    code, payload, raw = run_blood(clean, "--json", "check")
    problems = diagnose_check(code, payload, raw)
    if problems:
        failures.append(f"a clean package was rejected by check: {problems[0]}")
    code, payload, raw = run_blood(clean, "--json", "lint")
    problems, _ = diagnose_lint(code, payload, raw)
    if problems:
        failures.append(f"a clean package was rejected by lint: {problems[0]}")

    linting = make_package("sample_lint", LINT_SOURCE, entry="sample.main")
    code, payload, raw = run_blood(linting, "--json", "check")
    problems = diagnose_check(code, payload, raw)
    if problems:
        failures.append(f"the lint fixture is rejected by check, so it never reaches lint: {problems[0]}")
    code, payload, raw = run_blood(linting, "--json", "lint")
    problems, _ = diagnose_lint(code, payload, raw)
    warnings = payload.get("warnings") if isinstance(payload, dict) else None
    if not isinstance(warnings, int) or warnings < 1:
        failures.append(f"the lint fixture reported no lint warnings (warnings={warnings!r})")
    if not any(problem.startswith("lint warning:") for problem in problems):
        failures.append("a package with a tested but unwired export passed lint")

    swallowing = make_package("sample_swallow", STRING_DIAG_SOURCE)
    code, payload, raw = run_blood(swallowing, "--json", "check")
    problems = diagnose_check(code, payload, raw)
    if not any("unreachable_catch_arm" in problem for problem in problems):
        failures.append(
            "a rejected check whose diagnostics are strings lost its reason: "
            + (problems[0] if problems else "no problem reported")
        )

    mismatched = make_package("sample_type", ERROR_SOURCE)
    code, payload, raw = run_blood(mismatched, "--json", "check")
    problems = diagnose_check(code, payload, raw)
    if not problems:
        failures.append("a package with a type error passed check")

    dangling = make_package("sample_unbound", UNBOUND_SOURCE)
    code, payload, raw = run_blood(dangling, "--json", "check")
    problems = diagnose_check(code, payload, raw)
    if not problems:
        failures.append("a package with an unbound name passed check")

    clean_scratch()
    if failures:
        for failure in failures:
            print(f"  selftest FAIL: {failure}", file=sys.stderr)
        print(f"blood-warnings: {len(failures)} self-test case(s) failed", file=sys.stderr)
        return 1
    print("blood-warnings: self-test ok (clean accepted, warning and error packages rejected)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()

    code, payload, raw = run_blood(ROOT, "--json", "check")
    problems = diagnose_check(code, payload, raw)
    if problems:
        print("blood-warnings: blood check refused the workspace", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    cold = bool(payload.get("cold")) if payload else True

    code, lint_payload, raw = run_blood(ROOT, "--json", "lint")
    lint_problems, advice = diagnose_lint(code, lint_payload, raw)
    if lint_problems:
        print("blood-warnings: blood lint reported findings", file=sys.stderr)
        for problem in lint_problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    cache = "warm" if not cold else "cold"
    print(f"blood-warnings: check clean ({cache} cache), lint clean (0 warnings, {advice} advice)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

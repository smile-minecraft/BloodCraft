"""CLI: python3 -m codegen --out PATH [--check]."""

from __future__ import annotations

import argparse
import pathlib
import sys

from . import SpecError, generate_from_path

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
DEFAULT_SPEC = REPO_ROOT / "tools" / "codegen" / "spec" / "frames.json"
DEFAULT_OUT = REPO_ROOT / "packages" / "mc_proto" / "src" / "generated.blood"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codegen", description=__doc__)
    parser.add_argument("--spec", type=pathlib.Path, default=DEFAULT_SPEC)
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail when the file on disk differs from the generated text",
    )
    args = parser.parse_args(argv)

    try:
        rendered = generate_from_path(args.spec)
    except (OSError, SpecError) as error:
        print(f"codegen: {error}", file=sys.stderr)
        return 2

    if args.check:
        try:
            current = args.out.read_text(encoding="utf-8")
        except OSError as error:
            print(f"codegen: cannot read {args.out}: {error}", file=sys.stderr)
            return 2
        if current != rendered:
            print(f"codegen: {args.out} is stale; run 'make codegen'", file=sys.stderr)
            return 1
        print(f"codegen: {args.out} matches the spec")
        return 0

    args.out.parent.mkdir(parents=True, exist_ok=True)
    previous = args.out.read_text(encoding="utf-8") if args.out.exists() else None
    if previous == rendered:
        print(f"codegen: {args.out} already up to date")
        return 0
    args.out.write_text(rendered, encoding="utf-8")
    print(f"codegen: wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

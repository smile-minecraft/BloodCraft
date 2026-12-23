"""CLI: python3 -m codegen [--out PATH] [--snapshot DIR --generated DIR] [--check]."""

from __future__ import annotations

import argparse
import pathlib
import sys

from . import SpecError, generate_from_path
from .snapshot import SnapshotError, generate_snapshot

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
DEFAULT_SPEC = REPO_ROOT / "tools" / "codegen" / "spec" / "frames.json"
DEFAULT_OUT = REPO_ROOT / "packages" / "mc_proto" / "src" / "generated.blood"
DEFAULT_SNAPSHOT = REPO_ROOT / "tools" / "codegen" / "spec" / "26.1"
DEFAULT_GENERATED = REPO_ROOT / "packages" / "mc_proto" / "src" / "generated"


def _snapshot_mode(snapshot: pathlib.Path, generated: pathlib.Path, check: bool) -> int:
    try:
        outputs = generate_snapshot(snapshot)
    except (OSError, SnapshotError) as error:
        print(f"codegen: {error}", file=sys.stderr)
        return 2

    if check:
        status = 0
        for name in sorted(outputs.files):
            path = generated / name
            try:
                current = path.read_text(encoding="utf-8")
            except OSError as error:
                print(f"codegen: cannot read {path}: {error}", file=sys.stderr)
                return 2
            if current != outputs.files[name]:
                print(f"codegen: {path} is stale; run 'make codegen'", file=sys.stderr)
                status = 1
        if generated.is_dir():
            extra = sorted(path.name for path in generated.glob("*.blood") if path.name not in outputs.files)
            if extra:
                print(f"codegen: stale generated files {extra} in {generated}", file=sys.stderr)
                status = 1
        if status == 0:
            print(f"codegen: {generated} matches snapshot {snapshot}")
        return status

    try:
        generated.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(f"codegen: cannot create {generated}: {error}", file=sys.stderr)
        return 2
    wrote = 0
    for name in sorted(outputs.files):
        path = generated / name
        rendered = outputs.files[name]
        previous = path.read_text(encoding="utf-8") if path.exists() else None
        if previous == rendered:
            continue
        try:
            path.write_text(rendered, encoding="utf-8")
        except OSError as error:
            print(f"codegen: cannot write {path}: {error}", file=sys.stderr)
            return 2
        wrote += 1
    print(f"codegen: snapshot {snapshot} {'wrote ' + str(wrote) + ' files' if wrote else 'already up to date'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="codegen", description=__doc__)
    parser.add_argument("--spec", type=pathlib.Path, default=DEFAULT_SPEC)
    parser.add_argument("--out", type=pathlib.Path, default=DEFAULT_OUT)
    parser.add_argument(
        "--snapshot",
        type=pathlib.Path,
        default=None,
        help="pinned minecraft-data snapshot directory to render",
    )
    parser.add_argument(
        "--generated",
        type=pathlib.Path,
        default=DEFAULT_GENERATED,
        help="directory that receives the snapshot generated files",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="fail when the file on disk differs from the generated text",
    )
    args = parser.parse_args(argv)

    if args.snapshot is not None:
        return _snapshot_mode(args.snapshot, args.generated, args.check)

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

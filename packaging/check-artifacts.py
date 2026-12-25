#!/usr/bin/env python3
"""Audit the release artifacts and the Docker contexts before anything ships.

Two release rules are enforced here:

1. **No Blood toolchain, no unpublished draft notes, no Mojang asset.**
   Nothing a user installs from may contain the compiler, private draft
   notes, a `client.jar`, a vanilla texture or the build host's own paths.
   The wheel gets its own, deeper audit in check-wheel.py; this gate covers
   the libraries, the headers, the CLI binary and everything a Dockerfile
   would copy into an image.
2. **An image installs artifacts, never a checkout.** A Dockerfile may copy
   from `dist/` and its own directory, and nothing else. A `COPY . .` would
   put the repository - including `ffi-thin/src` and the build store - into a
   layer.

The scan is binary-safe: artifacts are read as bytes, so a marker in a string
table or a symbol name is found whether or not it is printable ASCII.

`--self-test` proves both halves: it accepts a conforming tree and refuses each
kind of violation, in a scratch directory under build/.
"""

from __future__ import annotations

import argparse
import pathlib
import re
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRATCH = ROOT / "build" / "self-test-artifacts"

# Files that must be present in dist/ for a release.
REQUIRED_DIST = (
    "include/mcbot.h",
    "include/mcbot_shm.h",
    "include/mcbot_engine.h",
    "bloodcraft",
)

# Extensions an artifact may have. Anything else in dist/ is unexpected.
ALLOWED_DIST_SUFFIXES = {".h", ".dylib", ".so", ".whl", "", ".txt"}

# Marker groups: a hit names the rule that refused the artifact.
FORBIDDEN_MARKERS: dict[str, tuple[bytes, ...]] = {
    "blood toolchain": (
        b"anomalyco",
        b"blood-lang.org",
        b"/.blood/default",
        b"BLOOD_CACHE_DIR",
        b"BLOOD_TOOLCHAIN",
        b"blood toolchain",
    ),
    "mojang assets": (
        b"client.jar",
        b"assets/minecraft",
        b".minecraft/versions",
        b"textures/block/",
        b"textures/item/",
    ),
    "build host paths": (
        b"/Volumes/",
        b"/Users/",
        b"/home/runner/work",
        b"/root/",
        b"/private/",
    ),
}

# `/home/<name>/` needs a pattern rather than a literal: too generic a substring
# would match legitimate text, but a home directory in an artifact never is.
HOME_DIRECTORY = re.compile(rb"/home/[A-Za-z0-9._-]+/")

# Directories a Docker build context must never contain.
FORBIDDEN_CONTEXT_PARTS = {
    ".blood",
    ".tmp",
    ".git",
    "__pycache__",
    "native",
    "node_modules",
}
FORBIDDEN_CONTEXT_FILES = {".env", ".DS_Store"}
FORBIDDEN_CONTEXT_SUFFIXES = {".blood", ".jar", ".png", ".log", ".pyc", ".o", ".a"}

# COPY/ADD sources a Dockerfile may use: the artifacts directory and the
# Dockerfile's own directory. `COPY . .` or `COPY ../.. x` is refused.
ALLOWED_COPY_PREFIXES = ("dist/", "docker/", "./dist/", "./docker/")
COPY_LINE = re.compile(r"^\s*(?:COPY|ADD)\s+(?!--from)(.+)$", re.IGNORECASE | re.MULTILINE)
COPY_FLAGS = re.compile(r"^--\S+\s+")

# Base images a shipped image may build on. The slim image is distroless-ish
# debian-slim; the render image adds Mesa's software Vulkan driver.
# A base image is named, versioned and digest-pinned: a floating tag makes two
# builds of one commit install different interpreters. The digest is what makes
# the pin real, so it is required rather than optional.
ALLOWED_BASE_IMAGE = re.compile(
    r"^FROM\s+(?:--platform=\S+\s+)?"
    r"(?:debian:bookworm-slim|python:3\.\d+-slim-bookworm"
    r"|gcr\.io/distroless/cc-debian12(?::\S+)?)"
    r"@sha256:[0-9a-f]{64}"
    r"(?:\s+AS\s+\S+)?\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def read_marker_hits(path: pathlib.Path) -> list[str]:
    """Every forbidden marker found in one file's bytes."""
    if not path.is_file():
        return [f"{path}: missing"]
    payload = path.read_bytes()
    findings: list[str] = []
    for rule, markers in FORBIDDEN_MARKERS.items():
        for marker in markers:
            if marker in payload:
                findings.append(f"{path.name}: mentions {marker.decode('latin-1')!r} ({rule})")
    for match in sorted(set(HOME_DIRECTORY.findall(payload))):
        findings.append(f"{path.name}: mentions {match.decode('latin-1')!r} (build host paths)")
    return findings


def audit_dist(dist: pathlib.Path) -> list[str]:
    """The findings for one dist/ tree."""
    findings: list[str] = []
    if not dist.is_dir():
        return [f"{dist} is not a directory"]
    present = {path.relative_to(dist).as_posix() for path in dist.rglob("*") if path.is_file()}
    for required in REQUIRED_DIST:
        if required not in present:
            findings.append(f"{dist.name}: {required} is missing")
    wheels = sorted(name for name in present if name.endswith(".whl"))
    if len(wheels) != 1:
        findings.append(f"{dist.name}: expected exactly one wheel, found {wheels}")
    elif not wheels[0].startswith("bloodcraft_sdk-"):
        findings.append(f"{dist.name}: expected bloodcraft_sdk-*.whl, found {wheels[0]}")
    for name in sorted(present):
        if name.startswith("plugins/") and not re.match(r"^plugins/libbloodcraft_render\.(dylib|so)$", name):
            findings.append(f"{dist.name}: unexpected plugin artifact {name}")
    for name in sorted(present):
        if name.endswith(".whl"):
            continue
        suffix = pathlib.PurePosixPath(name).suffix
        if suffix not in ALLOWED_DIST_SUFFIXES:
            findings.append(f"{dist.name}: {name} is not a release artifact type ({suffix!r})")
        findings.extend(read_marker_hits(dist / name))
    return findings


def dockerfile_copy_sources(text: str) -> list[str]:
    """The source arguments of every COPY/ADD in a Dockerfile."""
    sources: list[str] = []
    for line in COPY_LINE.findall(text):
        if line.strip().startswith("--from"):
            continue
        tokens = COPY_FLAGS.sub("", line).split()
        if not tokens:
            continue
        # The last token is the destination; the rest are sources (or one
        # source, or a JSON array that this simple split still rejects
        # clearly because it will not start with an allowed prefix).
        sources.extend(tokens[:-1] or tokens)
    return sources


def audit_dockerfile(path: pathlib.Path) -> list[str]:
    """Every finding for one Dockerfile."""
    if not path.is_file():
        return [f"{path} is missing"]
    text = path.read_text(encoding="utf-8")
    findings: list[str] = []
    for source in dockerfile_copy_sources(text):
        cleaned = source.strip("\"'")
        if cleaned.startswith(ALLOWED_COPY_PREFIXES) or cleaned in {"dist", "docker"}:
            continue
        findings.append(f"{path.name}: copies {cleaned!r} into the image; only dist/ and docker/ may be copied")
    for base in re.findall(r"^\s*FROM\s+(\S+)", text, re.MULTILINE | re.IGNORECASE):
        if not ALLOWED_BASE_IMAGE.search(f"FROM {base}"):
            findings.append(f"{path.name}: base image {base!r} is not one of the audited bases")
    if "USER " not in text:
        findings.append(f"{path.name}: runs as root (no USER line)")
    if re.search(r"(?<![A-Za-z0-9_])BLOOD(?:_[A-Z0-9_]+)?(?![A-Za-z0-9_])", text):
        findings.append(f"{path.name}: mentions Blood; an image must not carry the toolchain")
    findings.extend(audit_apt_pins(path.name, text))
    return findings


# `apt-get install pkg` resolves to whatever the index holds that day, so an
# image that installs a package without a version is not reproducible even when
# its base is digest-pinned.
APT_INSTALL = re.compile(r"^\s*(?:RUN\s+)?(?:.*&&\s*)?apt-get\s+install\b([^&|;]*)", re.MULTILINE)


def audit_apt_pins(name: str, text: str) -> list[str]:
    """Every package an apt-get install names must carry an =version."""
    findings: list[str] = []
    for block in APT_INSTALL.findall(text):
        for token in block.split():
            if token.startswith("-") or token.startswith("\\"):
                continue
            if "=" in token:
                continue
            findings.append(
                f"{name}: apt-get install {token!r} is unpinned; write {token}=<version> so the layer is reproducible"
            )
    return findings


def audit_dockerignore(path: pathlib.Path) -> list[str]:
    """A per-Dockerfile ignore file must exclude everything but dist/ and docker/.

    BuildKit only reads `<Dockerfile>.dockerignore` when the Dockerfile is the
    one being built, so the ignore rule and the COPY rule have to agree: an
    allow list that re-included the checkout would put the compiler and the
    build store back into the context.
    """
    text = path.read_text(encoding="utf-8")
    rules = [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    findings: list[str] = []
    if not rules or rules[0] != "*":
        findings.append(f"{path.name}: must exclude everything first (a leading '*' line), found {rules[:1]}")
    for rule in rules:
        if not rule.startswith("!"):
            continue
        target = rule[1:].strip().strip("/")
        root = target.split("/")[0]
        if root not in {"dist", "docker"}:
            findings.append(f"{path.name}: re-includes {target!r}; only dist/ and docker/ may be included")
    return findings


def audit_docker_dir(docker: pathlib.Path) -> list[str]:
    """The findings for docker/ as a build context."""
    findings: list[str] = []
    if not docker.is_dir():
        return [f"docker: {docker} is not a directory"]
    for path in sorted(docker.rglob("*")):
        relative = path.relative_to(docker)
        if any(part in FORBIDDEN_CONTEXT_PARTS for part in relative.parts):
            findings.append(f"docker: {relative} holds a forbidden directory")
        if path.is_file():
            if path.name in FORBIDDEN_CONTEXT_FILES:
                findings.append(f"docker: {relative} is a forbidden file")
            elif path.suffix in FORBIDDEN_CONTEXT_SUFFIXES:
                findings.append(f"docker: {relative} carries a {path.suffix!r} file")
            elif path.name.startswith("Dockerfile"):
                # BuildKit reads `<Dockerfile>.dockerignore` next to the
                # Dockerfile; it is data, not instructions, so it gets its own
                # check instead of the Dockerfile rules.
                if path.name.endswith(".dockerignore"):
                    findings.extend(audit_dockerignore(path))
                else:
                    findings.extend(audit_dockerfile(path))
    return findings


def audit(dist: pathlib.Path, docker: pathlib.Path) -> list[str]:
    """Both audits, in a stable order."""
    return sorted(audit_dist(dist) + audit_docker_dir(docker))


# ---- self-test --------------------------------------------------------------

GOOD_DOCKERFILE = """FROM debian:bookworm-slim@sha256:1111111111111111111111111111111111111111111111111111111111111111

COPY docker/entrypoint.sh /usr/local/bin/bloodcraft-entry
COPY dist/bloodcraft /usr/local/bin/bloodcraft
RUN BLOODCRAFT_REQUIRE_VULKAN=1 /usr/local/bin/bloodcraft --version
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/bloodcraft-entry"]
"""

BAD_COPY_DOCKERFILE = """FROM debian:bookworm-slim

COPY . .
USER 65532:65532
"""

BAD_BASE_DOCKERFILE = """FROM ubuntu:latest

COPY dist/bloodcraft /usr/local/bin/bloodcraft
USER 65532:65532
"""

ROOT_USER_DOCKERFILE = """FROM debian:bookworm-slim

COPY dist/bloodcraft /usr/local/bin/bloodcraft
"""

BLOOD_MENTION_DOCKERFILE = """FROM debian:bookworm-slim

COPY docker/entrypoint.sh /entry
RUN echo BLOOD=1
USER 65532:65532
"""

# A conforming per-Dockerfile ignore file: exclude everything, re-include the
# two directories an image may read, then drop reproducibility noise.
GOOD_DOCKERIGNORE = """*
!dist/
!docker/
dist/**/.DS_Store
"""

# The violation the rule exists for: an allow list that lets the checkout back
# into the build context.
BAD_DOCKERIGNORE = """*
!dist/
!docker/
!packages/
"""

# A file that only excludes the obvious directories leaves everything else in.
WEAK_DOCKERIGNORE = """.git
build
"""

# The other half of reproducibility: an apt package without a version resolves
# to whatever the index holds that day.
UNPINNED_APT_DOCKERFILE = """FROM debian:bookworm-slim@sha256:1111111111111111111111111111111111111111111111111111111111111111

COPY dist/bloodcraft /usr/local/bin/bloodcraft
RUN apt-get update && apt-get install --yes --no-install-recommends libvulkan1
USER 65532:65532
"""

# A floating tag is not a pin, even when the image name is on the allow list.
FLOATING_TAG_DOCKERFILE = """FROM debian:bookworm-slim

COPY dist/bloodcraft /usr/local/bin/bloodcraft
USER 65532:65532
"""


def write(path: pathlib.Path, payload: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(payload, str):
        path.write_text(payload, encoding="utf-8")
    else:
        path.write_bytes(payload)


def self_test() -> int:
    shutil.rmtree(SCRATCH, ignore_errors=True)
    good = SCRATCH / "good"
    write(good / "dist" / "include" / "mcbot.h", "#define MCBOT_ABI_VERSION 1\n")
    write(good / "dist" / "include" / "mcbot_shm.h", "#define MCBOT_SHM_ABI_VERSION 1\n")
    write(good / "dist" / "include" / "mcbot_engine.h", "extern uint32_t mcbot_engine_abi_version(void);\n")
    write(good / "dist" / "bloodcraft", b"\x7fELF clean binary\n")
    write(good / "dist" / "lib" / "libmcbot.so", b"\x7fELF clean library\n")
    write(good / "dist" / "plugins" / "libbloodcraft_render.so", b"\x7fELF clean plugin\n")
    write(good / "dist" / "bloodcraft_sdk-0.2.0-py3-none-linux_x86_64.whl", b"PK\x03\x04 wheel\n")
    write(good / "docker" / "Dockerfile", GOOD_DOCKERFILE)
    write(good / "docker" / "entrypoint.sh", "#!/bin/sh\nexec bloodcraft \"$@\"\n")
    write(good / "docker" / "Dockerfile.dockerignore", GOOD_DOCKERIGNORE)

    cases: list[tuple[str, pathlib.Path, pathlib.Path, bool]] = [
        ("a conforming dist/ and docker/ pass", good / "dist", good / "docker", True),
    ]

    def variant(label: str, mutate, accept: bool = False) -> None:
        target = SCRATCH / f"case{len(cases)}"
        shutil.copytree(good, target)
        mutate(target)
        cases.append((label, target / "dist", target / "docker", accept))

    variant("a toolchain mention in the binary is refused",
            lambda t: write(t / "dist" / "bloodcraft", b"\x7fELF /home/u/.blood/default/blood\n"))
    variant("an unexpected markdown file in dist/ is refused",
            lambda t: write(t / "dist" / "notes.md", "# draft\n"))
    variant("a mojang asset is refused",
            lambda t: write(t / "dist" / "assets" / "minecraft" / "stone.png", b"PNG"))
    variant("a host path is refused",
            lambda t: write(t / "dist" / "bloodcraft", b"\x7fELF /Users/builder/workspace/build\n"))
    variant("a missing wheel is refused",
            lambda t: (t / "dist" / "bloodcraft_sdk-0.2.0-py3-none-linux_x86_64.whl").unlink())
    variant("a missing engine header is refused",
            lambda t: (t / "dist" / "include" / "mcbot_engine.h").unlink())
    variant("a COPY . . context is refused",
            lambda t: write(t / "docker" / "Dockerfile", BAD_COPY_DOCKERFILE))
    variant("an unaudited base image is refused",
            lambda t: write(t / "docker" / "Dockerfile", BAD_BASE_DOCKERFILE))
    variant("a root image is refused",
            lambda t: write(t / "docker" / "Dockerfile", ROOT_USER_DOCKERFILE))
    variant("a Blood mention in a Dockerfile is refused",
            lambda t: write(t / "docker" / "Dockerfile", BLOOD_MENTION_DOCKERFILE))
    variant("a build store in the context is refused",
            lambda t: write(t / "docker" / ".blood" / "store" / "x", b"data"))
    variant("a jar in the context is refused",
            lambda t: write(t / "docker" / "client.jar", b"PK"))
    variant("an unpinned apt package is refused",
            lambda t: write(t / "docker" / "Dockerfile", UNPINNED_APT_DOCKERFILE))
    variant("a floating base tag is refused",
            lambda t: write(t / "docker" / "Dockerfile", FLOATING_TAG_DOCKERFILE))
    variant("a dockerignore that re-includes the checkout is refused",
            lambda t: write(t / "docker" / "Dockerfile.dockerignore", BAD_DOCKERIGNORE))
    variant("a dockerignore without a leading exclusion is refused",
            lambda t: write(t / "docker" / "Dockerfile.dockerignore", WEAK_DOCKERIGNORE))

    failures: list[str] = []
    for label, dist, docker, expected_clean in cases:
        findings = audit(dist, docker)
        if expected_clean and findings:
            failures.append(f"selftest FAIL: {label} -> {findings}")
        elif not expected_clean and not findings:
            failures.append(f"selftest FAIL: {label} was accepted")
    shutil.rmtree(SCRATCH, ignore_errors=True)
    if failures:
        for failure in failures:
            print(failure, file=sys.stderr)
        print(f"artifacts: {len(failures)} self-test case(s) failed", file=sys.stderr)
        return 1
    print(f"artifacts: self-test ok ({len(cases)} cases)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dist", type=pathlib.Path, default=None, help="the artifacts directory")
    parser.add_argument("--docker", type=pathlib.Path, default=None, help="the docker/ directory")
    parser.add_argument("--self-test", action="store_true", help="prove the gate accepts and rejects")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if args.dist is None or args.docker is None:
        print("artifacts: --dist and --docker are both required", file=sys.stderr)
        return 1

    findings = audit(args.dist, args.docker)
    if findings:
        print("artifacts: refused", file=sys.stderr)
        for finding in findings:
            print(f"  - {finding}", file=sys.stderr)
        return 1
    print("artifacts: dist/ and docker/ carry no toolchain, internal documents, assets or host paths")
    return 0


if __name__ == "__main__":
    sys.exit(main())

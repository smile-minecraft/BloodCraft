#!/usr/bin/env python3
"""Refuse a wheel that carries anything a release must not ship.

The rule the specification states is absolute: a wheel, an image or a release
never contains the Blood toolchain, the repository's internal development
documents, Mojang's assets or the build host's paths. This gate reads the real
archive and checks three things.

1. **The member list is exactly the contract.** The payload is the SDK's own
   modules, `mcbot_sdk/lib/libmcbot.<ext>`, the two public headers and the
   `dist-info` files. A stray file - a `.blood` source, a C implementation, a
   `native/` archive, a `.project-doc` page, a `client.jar` - is a failure, not
   a warning.
2. **No member content mentions what must not ship.** Every member's bytes are
   scanned for toolchain, internal-document, asset and host-path markers.
3. **The tag and the library agree.** a `py3-none-<platform>` tag whose
   library suffix belongs to a different OS is refused, and so is a wheel that
   claims to be pure.

`--self-test` builds throwaway archives in build/self-test-wheel and proves the
gate both accepts a contract-conforming wheel and rejects every violation. The
self-test never touches the real artifacts.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import pathlib
import re
import shutil
import sys
import zipfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
SCRATCH = ROOT / "build" / "self-test-wheel"

# Files a wheel may hold, beyond the package's own modules and dist-info.
ALLOWED_LIBRARY = re.compile(r"^mcbot_sdk/lib/libmcbot\.(dylib|so|dll)$")
ALLOWED_HEADERS = re.compile(r"^mcbot_sdk/include/(mcbot\.h|mcbot_shm\.h)$")
ALLOWED_PACKAGE = re.compile(r"^mcbot_sdk/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+\.py$")
ALLOWED_DIST_INFO = re.compile(r"^mcbot_sdk-[^/]+\.dist-info/(METADATA|WHEEL|RECORD)$")
WHEEL_TAG = re.compile(r"^Tag: (py3-none-(\S+))$", re.MULTILINE)

# Markers proving something shipped that must not. Grouped so a report names
# the rule that refused the archive.
FORBIDDEN_MARKERS: dict[str, tuple[str, ...]] = {
    "blood toolchain": (
        b"blood_lang",
        b"anomalyco",
        b"blood-lang.org",
        b".blood/",
        b"/.blood",
        b"blood toolchain",
    ),
    "internal documents": (
        b".project-doc",
        b"mcbot-development-spec",
        b"DEVELOPMENT_SPEC",
    ),
    "mojang assets": (
        b"client.jar",
        b".minecraft/",
        b"assets/minecraft",
        b"textures/block/",
        b"mojang",
    ),
    "build host paths": (
        b"/Volumes/",
        b"/Users/",
        b"/home/runner/work",
    ),
}

# A build directory or a checkout path inside a member is equally fatal.
FORBIDDEN_MEMBER_PARTS = {
    "__pycache__",
    "native",
    ".blood",
    "build",
    "ffi-thin",
    "src",
    "tests",
    "docs",
    "scripts",
    "packages",
    "tools",
}
FORBIDDEN_MEMBER_SUFFIXES = {
    ".blood",
    ".c",
    ".h",
    ".a",
    ".lib",
    ".jar",
    ".md",
    ".toml",
    ".cfg",
    ".lock",
    ".pyc",
}

LIBRARY_SUFFIX_PLATFORM = {
    ".dylib": "macosx",
    ".so": "linux",
    ".dll": "win",
}


def record_hash(payload: bytes) -> str:
    """The RECORD digest form: urlsafe base64 of sha256 with padding removed."""
    return base64.urlsafe_b64encode(hashlib.sha256(payload).digest()).decode("ascii").rstrip("=")


def allowed_member(name: str) -> bool:
    """True when a member belongs to the packaging contract."""
    return bool(
        ALLOWED_PACKAGE.match(name)
        or ALLOWED_LIBRARY.match(name)
        or ALLOWED_HEADERS.match(name)
        or ALLOWED_DIST_INFO.match(name)
    )


def audit_members(names: list[str]) -> list[str]:
    """The member-list findings of one wheel."""
    findings: list[str] = []
    if not names:
        return ["the archive is empty"]
    libraries = [name for name in names if ALLOWED_LIBRARY.match(name)]
    if len(libraries) != 1:
        findings.append(f"expected exactly one mcbot_sdk/lib/libmcbot.<ext>, found {len(libraries)}")
    headers = sorted(name for name in names if ALLOWED_HEADERS.match(name))
    if len(headers) != 2:
        findings.append(f"expected mcbot.h and mcbot_shm.h, found {headers}")
    if not any(name.endswith(".dist-info/RECORD") for name in names):
        findings.append("the archive has no dist-info/RECORD")
    for name in sorted(names):
        if allowed_member(name):
            continue
        findings.append(f"{name}: not part of the wheel contract")
        parts = set(pathlib.PurePosixPath(name).parts[:-1])
        for part in sorted(parts & FORBIDDEN_MEMBER_PARTS):
            findings.append(f"{name}: holds a {part!r} directory")
        suffix = pathlib.PurePosixPath(name).suffix
        if suffix in FORBIDDEN_MEMBER_SUFFIXES and not ALLOWED_HEADERS.match(name):
            findings.append(f"{name}: carries a {suffix!r} file")
    return findings


def audit_markers(name: str, payload: bytes) -> list[str]:
    """The content findings for one member."""
    findings: list[str] = []
    lowered = payload.lower()
    for rule, markers in FORBIDDEN_MARKERS.items():
        for marker in markers:
            if marker.lower() in lowered:
                findings.append(f"{name}: mentions {marker.decode('latin-1')!r} ({rule})")
    return findings


def audit_wheel_text(name: str, payload: bytes, library_suffix: str | None) -> list[str]:
    """The dist-info findings: tag, purity and the RECORD hashes."""
    findings: list[str] = []
    text = payload.decode("utf-8", errors="replace")
    if name.endswith(".dist-info/WHEEL"):
        match = WHEEL_TAG.search(text)
        if match is None:
            findings.append(f"{name}: no 'Tag: py3-none-<platform>' line")
            return findings
        tag, platform_value = match.group(1), match.group(2)
        if not tag.startswith("py3-none-"):
            findings.append(f"{name}: tag {tag} is not py3-none-<platform>")
        if "Root-Is-Purelib: false" not in text:
            findings.append(f"{name}: a wheel carrying a shared library must say Root-Is-Purelib: false")
        expected = LIBRARY_SUFFIX_PLATFORM.get(library_suffix or "")
        if expected and not platform_value.startswith(expected):
            findings.append(
                f"{name}: platform tag {platform_value!r} disagrees with the {library_suffix} library"
            )
    elif name.endswith(".dist-info/METADATA"):
        for required in ("Metadata-Version:", "Name:", "Version:", "Requires-Python:"):
            if required not in text:
                findings.append(f"{name}: no {required.rstrip(':')} field")
    return findings


def audit_record(name: str, payload: bytes, members: dict[str, bytes]) -> list[str]:
    """Every RECORD line must name a member whose hash and size agree."""
    findings: list[str] = []
    text = payload.decode("utf-8", errors="replace")
    listed: set[str] = set()
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.rsplit(",", 2)
        if len(parts) != 3:
            findings.append(f"{name}: malformed line {line!r}")
            continue
        member, digest, size = parts
        listed.add(member)
        if member == name:
            if digest or size:
                findings.append(f"{name}: its own line must have an empty hash and size")
            continue
        if member not in members:
            findings.append(f"{name}: lists {member}, which is not in the archive")
            continue
        body = members[member]
        if digest != f"sha256={record_hash(body)}":
            findings.append(f"{name}: hash mismatch for {member}")
        if size != str(len(body)):
            findings.append(f"{name}: size mismatch for {member}")
    missing = sorted(set(members) - listed - {name})
    if missing:
        findings.append(f"{name}: does not list {missing}")
    return findings


def audit_wheel(path: pathlib.Path) -> list[str]:
    """Every finding for one wheel, in a stable order."""
    if not path.is_file():
        return [f"{path} is missing"]
    try:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            members = {name: archive.read(name) for name in names}
            corrupt = archive.testzip()
    except zipfile.BadZipFile as error:
        return [f"{path} is not a zip archive: {error}"]
    findings = audit_members(names)
    if corrupt is not None:
        findings.append(f"{corrupt}: CRC mismatch")
    library_suffix = next(
        (pathlib.PurePosixPath(name).suffix for name in names if ALLOWED_LIBRARY.match(name)), None
    )
    for name in names:
        payload = members[name]
        findings.extend(audit_markers(name, payload))
        findings.extend(audit_wheel_text(name, payload, library_suffix))
        if name.endswith(".dist-info/RECORD"):
            findings.extend(audit_record(name, payload, members))
    return findings


# ---- self-test --------------------------------------------------------------


def write_wheel(path: pathlib.Path, members: list[tuple[str, bytes]], record: bool = True) -> None:
    """Write a throwaway wheel, with a correct RECORD unless told otherwise."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        if record:
            record_name = f"{DIST_NAME}/RECORD"
            lines = [f"{name},sha256={record_hash(body)},{len(body)}\n" for name, body in members]
            lines.append(f"{record_name},,\n")
            members = [*members, (record_name, "".join(lines).encode("utf-8"))]
        for name, body in members:
            archive.writestr(name, body)


DIST_NAME = "mcbot_sdk-0.2.0.dist-info"

GOOD_MEMBERS: list[tuple[str, bytes]] = [
    ("mcbot_sdk/__init__.py", b'"""SDK."""\n'),
    ("mcbot_sdk/library.py", b"import ctypes\n"),
    ("mcbot_sdk/lib/libmcbot.so", b"\x7fELF not really a library\n"),
    ("mcbot_sdk/include/mcbot.h", b"#define MCBOT_ABI_VERSION 1\n"),
    ("mcbot_sdk/include/mcbot_shm.h", b"#define MCBOT_SHM_ABI_VERSION 1\n"),
    (f"{DIST_NAME}/METADATA", b"Metadata-Version: 2.1\nName: mcbot-sdk\nVersion: 0.2.0\nRequires-Python: >=3.11\n"),
    (f"{DIST_NAME}/WHEEL", b"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: py3-none-linux_x86_64\n"),
]


def self_test() -> int:
    shutil.rmtree(SCRATCH, ignore_errors=True)
    SCRATCH.mkdir(parents=True, exist_ok=True)

    cases: list[tuple[str, pathlib.Path, bool]] = []

    clean = SCRATCH / "clean.whl"
    write_wheel(clean, GOOD_MEMBERS)
    cases.append(("a contract-conforming wheel passes", clean, True))

    def case(label: str, extra: list[tuple[str, bytes]], accept: bool = False) -> None:
        path = SCRATCH / f"{len(cases)}-{abs(hash(label)) % 10000}.whl"
        write_wheel(path, [*GOOD_MEMBERS, *extra])
        cases.append((label, path, accept))

    case("a .blood source is refused", [("mcbot_sdk/mc_core.blood", b"namespace mc_core\n")])
    case("a C implementation is refused", [("mcbot_sdk/extras/mcbot_shm.c", b"int x;\n")])
    case("a native archive is refused", [("mcbot_sdk/native/libmcbot.a", b"!<arch>\n")])
    case("an internal document is refused", [("mcbot_sdk/notes.md", b"# mcbot development spec\n")])
    case("a project-doc page is refused", [("mcbot_sdk/.project-doc/spec.md", b"internal\n")])
    case("a pycache file is refused", [("mcbot_sdk/__pycache__/abi.cpython-313.pyc", b"\x00")])
    case("a mojang asset is refused", [("mcbot_sdk/assets/minecraft/stone.png", b"\x89PNG\r\n\x1a\n")])
    case("a client jar mention is refused", [("mcbot_sdk/README.py", b"# client.jar\n")])
    case("a toolchain mention is refused", [("mcbot_sdk/env.py", b"BLOOD = '/home/u/.blood/default/blood'\n")])
    case("a spec mention is refused", [("mcbot_sdk/spec.py", b"# see .project-doc/x\n")])
    case("a host path is refused", [("mcbot_sdk/paths.py", b"ROOT = '/Volumes/Smile-Data'\n")])
    case("a second library is refused", [("mcbot_sdk/lib/libmcbot2.so", b"\x7fELF\n")])

    # Structural cases need their own member lists rather than an extra file.
    no_library = SCRATCH / "no-library.whl"
    write_wheel(no_library, [m for m in GOOD_MEMBERS if not ALLOWED_LIBRARY.match(m[0])])
    cases.append(("a wheel without the C ABI library is refused", no_library, False))

    pure = SCRATCH / "pure.whl"
    write_wheel(
        pure,
        [
            *[m for m in GOOD_MEMBERS if not m[0].endswith("/WHEEL")],
            (f"{DIST_NAME}/WHEEL", b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-linux_x86_64\n"),
        ],
    )
    cases.append(("a wheel claiming to be pure is refused", pure, False))

    wrong_tag = SCRATCH / "wrong-tag.whl"
    write_wheel(
        wrong_tag,
        [
            *[m for m in GOOD_MEMBERS if not m[0].endswith("/WHEEL")],
            (f"{DIST_NAME}/WHEEL", b"Wheel-Version: 1.0\nRoot-Is-Purelib: false\nTag: py3-none-macosx_15_0_arm64\n"),
        ],
    )
    cases.append(("a tag that disagrees with the library is refused", wrong_tag, False))

    mangled = SCRATCH / "bad-record.whl"
    write_wheel(
        mangled,
        [*[m for m in GOOD_MEMBERS if not m[0].endswith("/WHEEL")], (f"{DIST_NAME}/WHEEL", GOOD_MEMBERS[-1][1])],
        record=False,
    )
    cases.append(("a wheel without a RECORD is refused", mangled, False))

    failures: list[str] = []
    for label, path, expected_clean in cases:
        findings = audit_wheel(path)
        if expected_clean and findings:
            failures.append(f"selftest FAIL: {label} -> {findings}")
        elif not expected_clean and not findings:
            failures.append(f"selftest FAIL: {label} was accepted")
    shutil.rmtree(SCRATCH, ignore_errors=True)
    if failures:
        for failure in failures:
            print(failure, file=sys.stderr)
        print(f"wheel-content: {len(failures)} self-test case(s) failed", file=sys.stderr)
        return 1
    print(f"wheel-content: self-test ok ({len(cases)} cases)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("wheels", nargs="*", type=pathlib.Path, help="the wheels to audit")
    parser.add_argument("--self-test", action="store_true", help="prove the gate accepts and rejects")
    args = parser.parse_args(argv)

    if args.self_test:
        return self_test()
    if not args.wheels:
        print("wheel-content: no wheel given", file=sys.stderr)
        return 1

    total = 0
    for wheel in args.wheels:
        findings = audit_wheel(wheel)
        if findings:
            print(f"wheel-content: refused {wheel}", file=sys.stderr)
            for finding in findings:
                print(f"  - {finding}", file=sys.stderr)
            total += len(findings)
        else:
            with zipfile.ZipFile(wheel) as archive:
                members = len(archive.namelist())
            print(f"wheel-content: {wheel.name} ok ({members} members, no toolchain, internal docs, assets or host paths)")
    return 1 if total else 0


if __name__ == "__main__":
    sys.exit(main())

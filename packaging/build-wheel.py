#!/usr/bin/env python3
"""Build the `bloodcraft_sdk` wheel that carries the C ABI shared library.

The wheel is `py3-none-<platform>`: one artifact per platform that every
Python 3.11+ interpreter can install, because the SDK talks to the native
library through ctypes and never to the CPython ABI. That tag is the reason
this builder exists instead of `bdist_wheel`: a wheel that ships a shared
object is not pure, so it needs a platform tag, and its payload is a fixed,
auditable set of files rather than a Python package tree.

Payload (nothing else is accepted, see packaging/check-wheel.py):

    bloodcraft_sdk/**.py                     the SDK modules
    bloodcraft_sdk/lib/libmcbot.<ext>        ffi-thin's C ABI library
    bloodcraft_sdk/include/mcbot.h           the two public headers the SDK mirrors
    bloodcraft_sdk/include/mcbot_shm.h
    bloodcraft_sdk-<version>.dist-info/      METADATA, WHEEL, RECORD

Nothing is read from `~/.blood`, the repo's C sources or any
Mojang asset: the only inputs are the package directory, the shared library
and the headers handed to this script.

Output is deterministic: entries are sorted, timestamps are fixed and
permissions are normalised, so two runs over the same inputs produce the same
bytes and the same RECORD hashes.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import os
import pathlib
import platform
import shutil
import sys
import tomllib
import zipfile

# Names the wheel uses. They are part of the contract check-wheel.py enforces.
DIST_NAME = "bloodcraft-sdk"
LIBRARY_DIR = "lib"
INCLUDE_DIR = "include"
LIBRARY_BASENAME = "libmcbot"
FIXED_TIMESTAMP = (1980, 1, 1, 0, 0, 0)
FILE_MODE = 0o644
SKIP_DIRS = {"__pycache__"}
SKIP_SUFFIXES = {".pyc", ".pyo"}

LIBRARY_SUFFIXES = {"darwin": ".dylib", "linux": ".so", "win32": ".dll"}


def library_suffix(platform_name: str | None = None) -> str:
    """The shared-library suffix this platform's builds produce."""
    name = platform_name or sys.platform
    if name.startswith("linux"):
        return ".so"
    if name == "win32" or name.startswith("cygwin"):
        return ".dll"
    return LIBRARY_SUFFIXES.get(name, ".so")


def platform_tag(env: dict[str, str] | None = None) -> str:
    """The wheel platform tag for this build host.

    `BLOODCRAFT_WHEEL_PLATFORM` overrides it: the release job builds inside a
    manylinux container, where `manylinux_2_28_x86_64` is true by
    construction. Everywhere else the honest tag is `linux_<arch>`, because a
    glibc floor cannot be claimed without that container.
    """
    values = env if env is not None else os.environ
    override = values.get("BLOODCRAFT_WHEEL_PLATFORM")
    if override:
        return override
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "arm64": "aarch64"}.get(machine, machine)
    if sys.platform == "darwin":
        # bloodcraft is compiled with -mmacosx-version-min, so the wheel's floor is
        # that same deployment target rather than the build host's version.
        target = values.get("MACOSX_DEPLOYMENT_TARGET", "15.0")
        pieces = target.split(".")
        major = pieces[0] or "15"
        minor = pieces[1] if len(pieces) > 1 else "0"
        return f"macosx_{major}_{minor}_{machine}"
    if sys.platform == "win32":
        return f"win_{machine if machine != 'aarch64' else 'arm64'}"
    return f"linux_{arch}"


def record_hash(payload: bytes) -> str:
    """The RECORD digest format: urlsafe base64 of sha256, padding stripped."""
    digest = hashlib.sha256(payload).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def read_metadata(pyproject: pathlib.Path) -> dict[str, object]:
    """The distribution facts, read from the SDK's pyproject.toml."""
    with pyproject.open("rb") as handle:
        document = tomllib.load(handle)
    project = document.get("project")
    if not isinstance(project, dict):
        raise SystemExit(f"build-wheel: {pyproject} has no [project] table")
    for key in ("name", "version", "description", "requires-python", "dependencies"):
        if key not in project:
            raise SystemExit(f"build-wheel: {pyproject} [project] has no {key!r}")
    return project


def metadata_text(project: dict[str, object], readme: pathlib.Path | None) -> str:
    """A Metadata-Version 2.1 METADATA file built from the project table."""
    lines = [
        "Metadata-Version: 2.1",
        f"Name: {project['name']}",
        f"Version: {project['version']}",
        f"Summary: {project['description']}",
    ]
    if project.get("license"):
        license_value = project["license"]
        if isinstance(license_value, dict):
            license_value = license_value.get("text") or license_value.get("file")
        if license_value:
            lines.append(f"License: {license_value}")
    lines.append(f"Requires-Python: {project['requires-python']}")
    for dependency in project["dependencies"]:
        lines.append(f"Requires-Dist: {dependency}")
    optional = project.get("optional-dependencies") or {}
    if isinstance(optional, dict):
        for extra, requirements in sorted(optional.items()):
            lines.append(f"Provides-Extra: {extra}")
            for requirement in requirements:
                lines.append(f'Requires-Dist: {requirement}; extra == "{extra}"')
    if project.get("urls") and isinstance(project["urls"], dict):
        for label, url in sorted(project["urls"].items()):
            lines.append(f"Project-URL: {label}, {url}")
    body = ""
    if readme is not None and readme.is_file():
        lines.append("Description-Content-Type: text/markdown")
        body = readme.read_text(encoding="utf-8")
    header = "\n".join(lines) + "\n"
    return header + "\n" + body if body else header


def wheel_text(tag: str) -> str:
    return (
        "Wheel-Version: 1.0\n"
        "Generator: BloodCraft packaging (packaging/build-wheel.py)\n"
        "Root-Is-Purelib: false\n"
        f"Tag: {tag}\n"
    )


def collect_package(package_dir: pathlib.Path) -> list[tuple[str, pathlib.Path]]:
    """Every importable module of the SDK, as (archive name, source path)."""
    found: list[tuple[str, pathlib.Path]] = []
    if not package_dir.is_dir():
        raise SystemExit(f"build-wheel: {package_dir} is not a directory")
    for path in sorted(package_dir.rglob("*")):
        if not path.is_file() or path.suffix in SKIP_SUFFIXES:
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(package_dir).parts):
            continue
        if path.suffix not in {".py", ".typed"}:
            continue
        relative = path.relative_to(package_dir.parent).as_posix()
        found.append((relative, path))
    if not found:
        raise SystemExit(f"build-wheel: {package_dir} holds no Python modules")
    return found


def write_entry(archive: zipfile.ZipFile, name: str, payload: bytes) -> str:
    """Write one member and answer its RECORD line (path, hash, size)."""
    info = zipfile.ZipInfo(name, date_time=FIXED_TIMESTAMP)
    info.compress_type = zipfile.ZIP_DEFLATED
    info.external_attr = (0o100000 | FILE_MODE) << 16
    archive.writestr(info, payload)
    return f"{name},sha256={record_hash(payload)},{len(payload)}\n"


def build(
    package_dir: pathlib.Path,
    library: pathlib.Path,
    headers: list[pathlib.Path],
    pyproject: pathlib.Path,
    output_dir: pathlib.Path,
    tag: str | None = None,
    readme: pathlib.Path | None = None,
) -> pathlib.Path:
    """Assemble the wheel and answer the path it was written to."""
    project = read_metadata(pyproject)
    module_root = package_dir.name
    suffix = library.suffix or library_suffix()
    platform_value = tag or platform_tag()

    if not library.is_file():
        raise SystemExit(f"build-wheel: {library} is missing")
    for header in headers:
        if not header.is_file():
            raise SystemExit(f"build-wheel: {header} is missing")

    archive_name = f"{str(project['name']).replace('-', '_')}-{project['version']}-py3-none-{platform_value}.whl"
    dist_info = f"{str(project['name']).replace('-', '_')}-{project['version']}.dist-info"

    members: list[tuple[str, bytes]] = []
    for name, path in collect_package(package_dir):
        members.append((name, path.read_bytes()))
    members.append((f"{module_root}/{LIBRARY_DIR}/{LIBRARY_BASENAME}{suffix}", library.read_bytes()))
    for header in headers:
        members.append((f"{module_root}/{INCLUDE_DIR}/{header.name}", header.read_bytes()))
    members.append((f"{dist_info}/METADATA", metadata_text(project, readme).encode("utf-8")))
    members.append((f"{dist_info}/WHEEL", wheel_text(f"py3-none-{platform_value}").encode("utf-8")))
    members.sort(key=lambda member: member[0])

    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / archive_name
    scratch = output_dir / (archive_name + ".partial")
    record_lines: list[str] = []
    with zipfile.ZipFile(scratch, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in members:
            record_lines.append(write_entry(archive, name, payload))
        # RECORD lists itself last with an empty hash and size, as the spec
        # says, so its own line is appended to the body rather than hashed.
        # Writing it through write_entry keeps every member at the same
        # normalised mode: a bare ZipInfo would leave RECORD at 0o600.
        record_name = f"{dist_info}/RECORD"
        record_body = ("".join(record_lines) + f"{record_name},,\n").encode("utf-8")
        write_entry(archive, record_name, record_body)
    shutil.move(str(scratch), str(target))
    return target


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--package", required=True, type=pathlib.Path, help="the bloodcraft_sdk directory to ship")
    parser.add_argument("--library", required=True, type=pathlib.Path, help="the libmcbot shared library")
    parser.add_argument(
        "--header",
        required=True,
        dest="headers",
        action="append",
        type=pathlib.Path,
        help="a public header to ship (repeatable)",
    )
    parser.add_argument("--pyproject", required=True, type=pathlib.Path, help="the SDK's pyproject.toml")
    parser.add_argument("--readme", type=pathlib.Path, default=None, help="long description (optional)")
    parser.add_argument("--out", required=True, type=pathlib.Path, help="the directory the wheel is written to")
    parser.add_argument("--platform-tag", default=None, help="override the computed platform tag")
    args = parser.parse_args(argv)

    built = build(
        package_dir=args.package,
        library=args.library,
        headers=args.headers,
        pyproject=args.pyproject,
        output_dir=args.out,
        tag=args.platform_tag,
        readme=args.readme,
    )
    print(built)
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Download the official vanilla server jar from Mojang's public manifest.

Only the 26.1 series (protocol 775, the revision this repository mirrors in
tools/codegen/spec/26.1) is accepted. Every artifact is verified:

* the version metadata JSON against the manifest entry's sha1,
* the server jar against the sha1 advertised in the version metadata,
* the jar's own version.json protocol_version, when the jar ships one.

The expected sha1 is cached in a .sha1 sidecar next to the jar so a repeat
fetch of an intact jar needs no network at all.
"""

from __future__ import annotations

import functools
import hashlib
import io
import json
import os
import pathlib
import re
import urllib.request
import zipfile
from dataclasses import dataclass
from typing import Callable, Mapping

from .config import Config

EXPECTED_SERIES = "26.1"
EXPECTED_PROTOCOL = 775
USER_AGENT = "bloodcraft-mc-testserver/1.0 (python-urllib)"
CHUNK_BYTES = 1 << 20
DEFAULT_TIMEOUT = 60.0
MAX_NESTED_JAR_BYTES = 256 * 1024 * 1024
SIDE_CAR_PATTERN = re.compile(r"^[0-9a-f]{40}$")


class FetchError(RuntimeError):
    """Base class for download and verification failures."""


class VersionUnavailable(FetchError):
    """The requested version is missing from the manifest."""


class ProtocolMismatch(FetchError):
    """The requested artifact is not a protocol-775 26.1-series server."""


class ChecksumMismatch(FetchError):
    """Downloaded bytes disagree with the advertised size or sha1."""


@dataclass(frozen=True)
class JarVersion:
    version_id: str | None
    name: str | None
    protocol_version: int | None


@dataclass(frozen=True)
class ServerDownload:
    version: str
    url: str
    sha1: str
    size: int | None
    protocol_version: int | None
    metadata_sha1: str | None


@dataclass(frozen=True)
class FetchOutcome:
    jar_path: pathlib.Path
    version: str
    sha1: str
    size: int
    downloaded: bool
    jar_version: JarVersion | None
    protocol_note: str


@functools.lru_cache(maxsize=8)
def _series_pattern(series: str) -> re.Pattern[str]:
    return re.compile(r"^" + re.escape(series) + r"(?:\.\d+)?" + r"$")


def version_in_series(version: str, series: str = EXPECTED_SERIES) -> bool:
    """True when version is the series release itself or a point release of it."""
    return bool(_series_pattern(series).match(version))


def _http_bytes(url: str, timeout: float) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _http_open(url: str, timeout: float):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return urllib.request.urlopen(request, timeout=timeout)


def _file_sha1(path: pathlib.Path) -> str:
    digest = hashlib.sha1()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _read_sidecar(path: pathlib.Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8").strip().split()
    except OSError:
        return None
    if not text:
        return None
    candidate = text[0].lower()
    return candidate if SIDE_CAR_PATTERN.match(candidate) else None


def _write_sidecar(path: pathlib.Path, sha1: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(sha1 + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _check_protocol(value: object, where: str) -> int | None:
    if value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ProtocolMismatch(f"{where} carries a non-numeric protocol value {value!r}") from exc
    if number != EXPECTED_PROTOCOL:
        raise ProtocolMismatch(
            f"{where} reports protocol {number}; this harness pins the {EXPECTED_SERIES} "
            f"series at protocol {EXPECTED_PROTOCOL}"
        )
    return number


def resolve_download(
    manifest: Mapping[str, object],
    version: str,
    get_bytes: Callable[[str], bytes],
) -> ServerDownload:
    """Pick the server download for version out of a parsed version manifest."""
    if not isinstance(manifest, Mapping):
        raise FetchError("version manifest is not a JSON object")
    entries = manifest.get("versions")
    if not isinstance(entries, list) or not entries:
        raise FetchError("version manifest has no versions list")
    by_id: dict[str, Mapping[str, object]] = {}
    for entry in entries:
        if isinstance(entry, Mapping):
            identifier = entry.get("id")
            if isinstance(identifier, str) and identifier:
                by_id[identifier] = entry
    entry = by_id.get(version)
    if entry is None:
        series = sorted(identifier for identifier in by_id if version_in_series(identifier))
        listed = ", ".join(series) if series else "none"
        raise VersionUnavailable(
            f"version {version!r} is not listed in the manifest; "
            f"{EXPECTED_SERIES}-series versions present: {listed}"
        )
    if not version_in_series(version):
        raise ProtocolMismatch(
            f"version {version!r} is not part of the {EXPECTED_SERIES} series "
            f"(protocol {EXPECTED_PROTOCOL}); this harness only runs {EXPECTED_SERIES}-series servers"
        )
    _check_protocol(entry.get("protocolVersion"), f"manifest entry for {version}")
    metadata_url = entry.get("url")
    if not isinstance(metadata_url, str) or not metadata_url:
        raise FetchError(f"manifest entry for {version} has no metadata url")
    raw = get_bytes(metadata_url)
    manifest_sha1 = entry.get("sha1")
    if isinstance(manifest_sha1, str) and manifest_sha1:
        actual_metadata_sha1 = hashlib.sha1(raw).hexdigest()
        if actual_metadata_sha1 != manifest_sha1.lower():
            raise ChecksumMismatch(
                f"version metadata sha1 mismatch for {version}: "
                f"expected {manifest_sha1}, got {actual_metadata_sha1}"
            )
    try:
        metadata = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError(f"version metadata for {version} is not valid JSON: {exc}") from exc
    if not isinstance(metadata, Mapping):
        raise FetchError(f"version metadata for {version} is not a JSON object")
    metadata_id = metadata.get("id")
    if isinstance(metadata_id, str) and metadata_id and metadata_id != version:
        raise FetchError(
            f"version metadata for {version} identifies itself as {metadata_id!r}"
        )
    protocol = _check_protocol(metadata.get("protocolVersion"), f"version metadata for {version}")
    downloads = metadata.get("downloads")
    server = downloads.get("server") if isinstance(downloads, Mapping) else None
    if not isinstance(server, Mapping):
        raise FetchError(f"version {version} has no server download in its metadata")
    url = server.get("url")
    sha1 = server.get("sha1")
    if not isinstance(url, str) or not url:
        raise FetchError(f"server download for {version} has no url")
    if not isinstance(sha1, str) or not SIDE_CAR_PATTERN.match(sha1.lower()):
        raise FetchError(f"server download for {version} has no valid sha1: {sha1!r}")
    raw_size = server.get("size")
    size = raw_size if isinstance(raw_size, int) and raw_size >= 0 else None
    return ServerDownload(
        version=version,
        url=url,
        sha1=sha1.lower(),
        size=size,
        protocol_version=protocol,
        metadata_sha1=manifest_sha1.lower() if isinstance(manifest_sha1, str) and manifest_sha1 else None,
    )


def _read_version_json(archive: zipfile.ZipFile) -> bytes | None:
    names = archive.namelist()
    if "version.json" in names:
        return archive.read("version.json")
    for name in names:
        if name.startswith("META-INF/versions/") and name.endswith(".jar"):
            info = archive.getinfo(name)
            if info.file_size > MAX_NESTED_JAR_BYTES:
                continue
            try:
                with zipfile.ZipFile(io.BytesIO(archive.read(name))) as nested:
                    if "version.json" in nested.namelist():
                        return nested.read("version.json")
            except zipfile.BadZipFile:
                continue
    return None


def read_jar_version(path: pathlib.Path) -> JarVersion | None:
    """Read version.json out of a server jar, or return None when absent."""
    if not zipfile.is_zipfile(path):
        return None
    try:
        with zipfile.ZipFile(path) as archive:
            raw = _read_version_json(archive)
    except zipfile.BadZipFile:
        return None
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, Mapping):
        return None
    protocol = data.get("protocol_version")
    version_id = data.get("id")
    name = data.get("name")
    return JarVersion(
        version_id=version_id if isinstance(version_id, str) else None,
        name=name if isinstance(name, str) else None,
        protocol_version=protocol if isinstance(protocol, int) and not isinstance(protocol, bool) else None,
    )


def verify_jar_protocol(path: pathlib.Path) -> JarVersion | None:
    """Return the jar's version.json when it agrees with the protocol pin."""
    info = read_jar_version(path)
    if info is not None and info.protocol_version is not None:
        if info.protocol_version != EXPECTED_PROTOCOL:
            raise ProtocolMismatch(
                f"{path} declares protocol_version {info.protocol_version} in its version.json; "
                f"expected {EXPECTED_PROTOCOL} ({EXPECTED_SERIES} series)"
            )
    return info


def _protocol_note(jar_version: JarVersion | None, metadata_protocol: int | None) -> str:
    if jar_version is not None and jar_version.protocol_version == EXPECTED_PROTOCOL:
        return f"protocol {EXPECTED_PROTOCOL} confirmed from the jar's version.json"
    if metadata_protocol == EXPECTED_PROTOCOL:
        return f"protocol {EXPECTED_PROTOCOL} confirmed from the version metadata"
    return (
        f"protocol {EXPECTED_PROTOCOL} not confirmed from the jar or metadata "
        f"(no version.json / protocolVersion field); the {EXPECTED_SERIES} series pin applies"
    )


def fetch_jar(
    config: Config,
    *,
    get_bytes: Callable[[str], bytes] | None = None,
    open_stream: Callable[[str], object] | None = None,
    progress: Callable[[str], None] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> FetchOutcome:
    """Download and verify the server jar described by config."""
    reader = get_bytes or (lambda url: _http_bytes(url, timeout))
    opener = open_stream or (lambda url: _http_open(url, timeout))
    note = progress or (lambda message: None)

    jar_path = config.jar_path
    sidecar = config.sha1_sidecar_path
    jar_path.parent.mkdir(parents=True, exist_ok=True)
    config.data_dir.mkdir(parents=True, exist_ok=True)

    if jar_path.is_file() and sidecar.is_file():
        recorded = _read_sidecar(sidecar)
        if recorded is not None and _file_sha1(jar_path) == recorded:
            jar_version = verify_jar_protocol(jar_path)
            note(f"reusing {jar_path}: sha1 {recorded} matches its sidecar, manifest not consulted")
            return FetchOutcome(
                jar_path=jar_path,
                version=config.version,
                sha1=recorded,
                size=jar_path.stat().st_size,
                downloaded=False,
                jar_version=jar_version,
                protocol_note=_protocol_note(jar_version, None),
            )

    manifest_raw = reader(config.manifest_url)
    try:
        manifest = json.loads(manifest_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError(f"version manifest is not valid JSON: {exc}") from exc
    download = resolve_download(manifest, config.version, reader)

    if jar_path.is_file():
        actual = _file_sha1(jar_path)
        if actual == download.sha1:
            jar_version = verify_jar_protocol(jar_path)
            _write_sidecar(sidecar, download.sha1)
            note(f"existing {jar_path} matches manifest sha1 {download.sha1}; not downloading again")
            return FetchOutcome(
                jar_path=jar_path,
                version=config.version,
                sha1=download.sha1,
                size=jar_path.stat().st_size,
                downloaded=False,
                jar_version=jar_version,
                protocol_note=_protocol_note(jar_version, download.protocol_version),
            )
        note(f"existing {jar_path} has sha1 {actual}, expected {download.sha1}; downloading again")

    part_path = jar_path.with_name(jar_path.name + ".part")
    digest = hashlib.sha1()
    total = 0
    try:
        with opener(download.url) as response, open(part_path, "wb") as handle:
            while True:
                chunk = response.read(CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
                handle.write(chunk)
                total += len(chunk)
        if download.size is not None and total != download.size:
            raise ChecksumMismatch(
                f"server jar size mismatch for {config.version}: "
                f"expected {download.size} bytes, got {total}"
            )
        actual_sha1 = digest.hexdigest()
        if actual_sha1 != download.sha1:
            raise ChecksumMismatch(
                f"server jar sha1 mismatch for {config.version}: "
                f"expected {download.sha1}, got {actual_sha1}"
            )
        jar_version = verify_jar_protocol(part_path)
        os.replace(part_path, jar_path)
    finally:
        if part_path.exists():
            part_path.unlink()
    _write_sidecar(sidecar, actual_sha1)
    note(f"downloaded {download.url} -> {jar_path} ({total} bytes, sha1 {actual_sha1})")
    protocol_note = _protocol_note(jar_version, download.protocol_version)
    note(protocol_note)
    return FetchOutcome(
        jar_path=jar_path,
        version=config.version,
        sha1=actual_sha1,
        size=total,
        downloaded=True,
        jar_version=jar_version,
        protocol_note=protocol_note,
    )

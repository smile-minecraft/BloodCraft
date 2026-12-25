"""Unit tests for manifest lookup, sha1 verification and jar inspection.

Nothing here touches the network, Java or the default external data directory:
every HTTP endpoint is an in-memory dict served through test openers.
"""

from __future__ import annotations

import hashlib
import io
import json
import unittest
import zipfile

try:
    from . import _support
except ImportError:
    import _support

from testserver.fetch import (
    ChecksumMismatch,
    FetchError,
    ProtocolMismatch,
    VersionUnavailable,
    fetch_jar,
    resolve_download,
    version_in_series,
)

MANIFEST_URL = "https://launchermeta.invalid/version_manifest_v2.json"
METADATA_URL = "https://launchermeta.invalid/v/26.1.2.json"
JAR_URL = "https://launchermeta.invalid/objects/server-26.1.2.jar"


def make_jar(protocol: int = 775, version: str = "26.1.2", with_version_json: bool = True) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        if with_version_json:
            archive.writestr(
                "version.json",
                json.dumps({"id": version, "name": version, "protocol_version": protocol}),
            )
    return buffer.getvalue()


def make_bundled_jar(protocol: int = 775, version: str = "26.1.2") -> bytes:
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as nested:
        nested.writestr(
            "version.json",
            json.dumps({"id": version, "name": version, "protocol_version": protocol}),
        )
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w") as archive:
        archive.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        archive.writestr(f"META-INF/versions/{version}/server-{version}.jar", inner.getvalue())
    return outer.getvalue()


class FakeRemote:
    """In-memory Mojang endpoints plus call logs for both openers."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        self.json_calls: list[str] = []
        self.stream_calls: list[str] = []

    def get_bytes(self, url: str) -> bytes:
        self.json_calls.append(url)
        if url not in self.files:
            raise AssertionError(f"unexpected manifest/metadata url {url}")
        return self.files[url]

    def open_stream(self, url: str):
        self.stream_calls.append(url)
        if url not in self.files:
            raise AssertionError(f"unexpected download url {url}")
        return io.BytesIO(self.files[url])


def build_remote(
    jar_bytes: bytes,
    *,
    version: str = "26.1.2",
    metadata_protocol: int | None = 775,
    manifest_protocol: int | None = None,
    metadata_id: str | None = None,
    server_sha1: str | None = None,
    size: int | None = None,
    omit_server_download: bool = False,
    extra_versions: tuple[dict, ...] = (),
) -> FakeRemote:
    metadata: dict = {
        "id": version if metadata_id is None else metadata_id,
        "downloads": {
            "server": {
                "url": JAR_URL,
                "sha1": server_sha1 or hashlib.sha1(jar_bytes).hexdigest(),
                "size": len(jar_bytes) if size is None else size,
            }
        },
    }
    if metadata_protocol is not None:
        metadata["protocolVersion"] = metadata_protocol
    if omit_server_download:
        metadata["downloads"] = {}
    metadata_bytes = json.dumps(metadata).encode("utf-8")
    entry: dict = {
        "id": version,
        "type": "release",
        "url": METADATA_URL,
        "sha1": hashlib.sha1(metadata_bytes).hexdigest(),
    }
    if manifest_protocol is not None:
        entry["protocolVersion"] = manifest_protocol
    manifest = {
        "latest": {"release": version, "snapshot": version},
        "versions": [entry, *extra_versions],
    }
    return FakeRemote(
        {
            MANIFEST_URL: json.dumps(manifest).encode("utf-8"),
            METADATA_URL: metadata_bytes,
            JAR_URL: jar_bytes,
        }
    )


class FetchTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("fetch-")
        self.addCleanup(_support.cleanup, self.scratch)
        self.config = _support.make_config(self.scratch, BLOODCRAFT_MANIFEST_URL=MANIFEST_URL)

    def fetch(self, remote: FakeRemote, **kwargs):
        messages: list[str] = []
        outcome = fetch_jar(
            self.config,
            get_bytes=remote.get_bytes,
            open_stream=remote.open_stream,
            progress=messages.append,
            **kwargs,
        )
        return outcome, messages

    def assert_no_partial_files(self) -> None:
        leftovers = [p for p in self.scratch.rglob("*") if p.name.endswith((".part", ".tmp"))]
        self.assertEqual(leftovers, [])


class FetchDownloadTest(FetchTestCase):
    def test_downloads_verifies_sha1_and_writes_sidecar(self) -> None:
        jar = make_jar()
        remote = build_remote(jar)
        outcome, messages = self.fetch(remote)
        self.assertTrue(outcome.downloaded)
        self.assertEqual(outcome.version, "26.1.2")
        self.assertEqual(outcome.sha1, hashlib.sha1(jar).hexdigest())
        self.assertEqual(outcome.size, len(jar))
        self.assertEqual(self.config.jar_path.read_bytes(), jar)
        self.assertEqual(self.config.sha1_sidecar_path.read_text(encoding="utf-8").strip(), outcome.sha1)
        self.assertEqual(remote.json_calls, [MANIFEST_URL, METADATA_URL])
        self.assertEqual(remote.stream_calls, [JAR_URL])
        self.assertIn("confirmed from the jar", outcome.protocol_note)
        self.assertIn("775", outcome.protocol_note)
        self.assertTrue(any("sha1" in message for message in messages))
        self.assert_no_partial_files()

    def test_repeat_fetch_reuses_verified_jar_without_network(self) -> None:
        jar = make_jar()
        first, _ = self.fetch(build_remote(jar))
        self.assertTrue(first.downloaded)

        def forbidden(url: str):
            raise AssertionError(f"repeat fetch must not hit the network: {url}")

        second = fetch_jar(
            self.config,
            get_bytes=forbidden,
            open_stream=forbidden,
            progress=lambda message: None,
        )
        self.assertFalse(second.downloaded)
        self.assertEqual(second.sha1, first.sha1)
        self.assertEqual(self.config.jar_path.read_bytes(), jar)

    def test_metadata_protocol_is_confirmed_from_version_metadata(self) -> None:
        jar = make_jar(with_version_json=False)
        outcome, _ = self.fetch(build_remote(jar))
        self.assertTrue(outcome.downloaded)
        self.assertIsNone(outcome.jar_version)
        self.assertIn("metadata", outcome.protocol_note)
        self.assertIn("775", outcome.protocol_note)

    def test_bundled_jar_version_json_confirms_protocol(self) -> None:
        jar = make_bundled_jar(protocol=775)
        remote = build_remote(jar, metadata_protocol=None)
        outcome, _ = self.fetch(remote)
        self.assertIsNotNone(outcome.jar_version)
        self.assertEqual(outcome.jar_version.protocol_version, 775)
        self.assertEqual(outcome.jar_version.version_id, "26.1.2")
        self.assertIn("jar", outcome.protocol_note)

    def test_non_zip_jar_is_accepted_but_protocol_stays_unconfirmed(self) -> None:
        jar = b"not a real jar"
        outcome, _ = self.fetch(build_remote(jar, metadata_protocol=None))
        self.assertTrue(outcome.downloaded)
        self.assertIsNone(outcome.jar_version)
        self.assertIn("not confirmed", outcome.protocol_note)

    def test_sha1_mismatch_leaves_no_jar_behind(self) -> None:
        jar = make_jar()
        remote = build_remote(jar, server_sha1="0" * 40)
        with self.assertRaises(ChecksumMismatch) as caught:
            self.fetch(remote)
        self.assertIn("sha1", str(caught.exception))
        self.assertFalse(self.config.jar_path.exists())
        self.assertFalse(self.config.sha1_sidecar_path.exists())
        self.assert_no_partial_files()

    def test_size_mismatch_leaves_no_jar_behind(self) -> None:
        jar = make_jar()
        remote = build_remote(jar, size=len(jar) + 1)
        with self.assertRaises(ChecksumMismatch) as caught:
            self.fetch(remote)
        self.assertIn("size", str(caught.exception))
        self.assertFalse(self.config.jar_path.exists())
        self.assert_no_partial_files()

    def test_jar_protocol_mismatch_is_rejected_before_publishing(self) -> None:
        jar = make_jar(protocol=776)
        remote = build_remote(jar)
        with self.assertRaises(ProtocolMismatch) as caught:
            self.fetch(remote)
        self.assertIn("776", str(caught.exception))
        self.assertFalse(self.config.jar_path.exists())
        self.assertFalse(self.config.sha1_sidecar_path.exists())
        self.assert_no_partial_files()

    def test_tampered_existing_jar_is_downloaded_again(self) -> None:
        jar = make_jar()
        remote = build_remote(jar)
        self.fetch(remote)
        self.config.jar_path.write_bytes(b"tampered")

        outcome, messages = self.fetch(build_remote(jar))
        self.assertTrue(outcome.downloaded)
        self.assertEqual(self.config.jar_path.read_bytes(), jar)
        self.assertTrue(any("downloading again" in message for message in messages))

    def test_existing_jar_matching_manifest_is_adopted_without_download(self) -> None:
        jar = make_jar()
        self.config.jar_path.parent.mkdir(parents=True, exist_ok=True)
        self.config.jar_path.write_bytes(jar)
        remote = build_remote(jar)
        outcome, _ = self.fetch(remote)
        self.assertFalse(outcome.downloaded)
        self.assertEqual(remote.stream_calls, [])
        self.assertEqual(self.config.sha1_sidecar_path.read_text(encoding="utf-8").strip(), outcome.sha1)
        self.assertEqual(self.config.jar_path.read_bytes(), jar)


class FetchRejectionTest(FetchTestCase):
    def test_metadata_protocol_mismatch_is_rejected_without_downloading(self) -> None:
        jar = make_jar()
        remote = build_remote(jar, metadata_protocol=776)
        with self.assertRaises(ProtocolMismatch) as caught:
            self.fetch(remote)
        self.assertIn("776", str(caught.exception))
        self.assertEqual(remote.stream_calls, [])
        self.assertFalse(self.config.jar_path.exists())

    def test_manifest_entry_protocol_mismatch_is_rejected(self) -> None:
        remote = build_remote(make_jar(), manifest_protocol=776)
        with self.assertRaises(ProtocolMismatch) as caught:
            self.fetch(remote)
        self.assertIn("776", str(caught.exception))
        self.assertFalse(self.config.jar_path.exists())

    def test_version_outside_the_26_1_series_is_rejected(self) -> None:
        remote = build_remote(make_jar(version="1.21.4"), version="1.21.4", metadata_protocol=769)
        config = _support.make_config(
            self.scratch, BLOODCRAFT_MANIFEST_URL=MANIFEST_URL, BLOODCRAFT_MC_VERSION="1.21.4"
        )
        with self.assertRaises(ProtocolMismatch) as caught:
            fetch_jar(config, get_bytes=remote.get_bytes, open_stream=remote.open_stream)
        self.assertIn("26.1", str(caught.exception))
        self.assertFalse(config.jar_path.exists())

    def test_unknown_version_lists_26_1_candidates(self) -> None:
        jar = make_jar()
        remote = build_remote(
            jar, version="26.1", extra_versions=({"id": "26.1.1", "url": METADATA_URL},)
        )
        with self.assertRaises(VersionUnavailable) as caught:
            self.fetch(remote)
        message = str(caught.exception)
        self.assertIn("26.1.2", message)
        self.assertIn("26.1", message)
        self.assertIn("26.1.1", message)
        self.assertFalse(self.config.jar_path.exists())

    def test_version_metadata_sha1_mismatch_is_rejected(self) -> None:
        remote = build_remote(make_jar())
        remote.files[METADATA_URL] = json.dumps({"id": "26.1.2"}).encode("utf-8")
        with self.assertRaises(ChecksumMismatch) as caught:
            self.fetch(remote)
        self.assertIn("metadata", str(caught.exception))
        self.assertEqual(remote.stream_calls, [])

    def test_metadata_identifying_another_version_is_rejected(self) -> None:
        remote = build_remote(make_jar(), metadata_id="26.1.1")
        with self.assertRaises(FetchError) as caught:
            self.fetch(remote)
        self.assertIn("26.1.1", str(caught.exception))

    def test_version_without_server_download_is_rejected(self) -> None:
        remote = build_remote(make_jar(), omit_server_download=True)
        with self.assertRaises(FetchError) as caught:
            self.fetch(remote)
        self.assertIn("server download", str(caught.exception))
        self.assertFalse(self.config.jar_path.exists())

    def test_invalid_manifest_sha1_is_rejected(self) -> None:
        remote = build_remote(make_jar(), server_sha1="not-a-sha1")
        with self.assertRaises(FetchError) as caught:
            self.fetch(remote)
        self.assertIn("sha1", str(caught.exception))

    def test_invalid_manifest_json_is_rejected(self) -> None:
        remote = build_remote(make_jar())
        remote.files[MANIFEST_URL] = b"{not json"
        with self.assertRaises(FetchError) as caught:
            self.fetch(remote)
        self.assertIn("manifest", str(caught.exception))

    def test_manifest_without_versions_is_rejected(self) -> None:
        remote = build_remote(make_jar())
        remote.files[MANIFEST_URL] = json.dumps({"latest": {}}).encode("utf-8")
        with self.assertRaises(FetchError):
            self.fetch(remote)


class ResolveDownloadTest(unittest.TestCase):
    def test_series_helper(self) -> None:
        for version in ("26.1", "26.1.2", "26.1.12"):
            self.assertTrue(version_in_series(version), version)
        for version in ("26", "260.1", "26.10", "26.1.2.3", "1.21.4", "26.1-snapshot"):
            self.assertFalse(version_in_series(version), version)

    def test_resolve_accepts_metadata_without_protocol_field(self) -> None:
        jar = make_jar()
        remote = build_remote(jar, metadata_protocol=None)
        manifest = json.loads(remote.files[MANIFEST_URL].decode("utf-8"))
        download = resolve_download(manifest, "26.1.2", remote.get_bytes)
        self.assertEqual(download.url, JAR_URL)
        self.assertEqual(download.sha1, hashlib.sha1(jar).hexdigest())
        self.assertEqual(download.size, len(jar))
        self.assertIsNone(download.protocol_version)
        self.assertIsNotNone(download.metadata_sha1)


if __name__ == "__main__":
    unittest.main()

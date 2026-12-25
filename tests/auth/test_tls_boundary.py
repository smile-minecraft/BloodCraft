"""The TLS boundary of ffi-thin against real TLS servers on this machine.

Every question is asked through tls_contract.c, built with AddressSanitizer. The
refusals are checked from both ends: the client reports the exact reason, and the
server confirms that no application byte ever reached it.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import unittest

from loopback_tls import (
    BUILD,
    ENDPOINT_HOSTS,
    PROCESS_LIMIT_S,
    Conversation,
    LegacyServer,
    LoopbackServer,
    Pki,
    SilentServer,
    TlsServer,
    isolated_environment,
    require_isolation,
)

DRIVER = BUILD / "tls-contract"
REQUEST_MARK = b"canary-in-the-request"
RESPONSE_MARK = b"canary-in-the-response"

BAD_HANDLE = -2
UNAVAILABLE = -1
NO_TRUST_ROOTS = -5
UNRESOLVED = -6
UNREACHABLE = -7
TIMEOUT = -8
CERT_DATES = -9
CERT_NAME = -10
CERT_UNTRUSTED = -11
HANDSHAKE = -12
CLOSED = -13

READY = 0
NO_LIBCRYPTO = 1
NO_LIBSSL = 3
FOREIGN_LIBSSL = 4
INCOMPLETE_LIBSSL = 5


def answer(conversation: Conversation) -> None:
    conversation.receive()
    conversation.send(RESPONSE_MARK * 100)
    conversation.finish()


class TlsBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="tls-boundary-")
        cls.addClassCleanup(scratch.cleanup)
        cls.scratch = pathlib.Path(scratch.name)
        require_isolation([str(DRIVER), "arguments"], cls.scratch)
        cls.pki = Pki(cls.scratch)

    def ask(self, *question: object, port: int = 1, **overrides: str) -> dict[str, int]:
        environment = isolated_environment(port, self.scratch / "isolation.log") | overrides
        done = subprocess.run(
            [str(DRIVER), *map(str, question)],
            env=environment, capture_output=True, text=True, timeout=PROCESS_LIMIT_S, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        pairs = (line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)
        return {name: int(value) for name, value in pairs}

    def exchange(
        self, server: LoopbackServer, host: str = "localhost", roots: object = None, setup: int = 3000,
        total: int = 5000, library: pathlib.Path | None = None,
    ) -> dict[str, int]:  # fmt: skip
        trust = self.pki.roots if roots is None else roots
        pinned = {} if library is None else {"MCBOT_CRYPTO_LIB": str(library)}
        return self.ask("exchange", host, server.port, trust, setup, total, port=server.port, **pinned)

    def assert_nothing_sent(self, server: LoopbackServer, said: dict[str, int]) -> None:
        self.assertEqual(said["write"], BAD_HANDLE)
        self.assertEqual(server.application_bytes, b"")

    def test_every_bad_argument_is_refused(self) -> None:
        self.ask("arguments")

    def test_both_supported_versions_carry_data_and_send_the_name(self) -> None:
        for version, name in ((ssl.TLSVersion.TLSv1_2, "TLSv1.2"), (ssl.TLSVersion.TLSv1_3, "TLSv1.3")):
            for host in ("localhost", ENDPOINT_HOSTS[0]):
                with self.subTest(version=name, host=host), TlsServer(self.pki, answer, version=version) as server:
                    said = self.exchange(server, host=host)
                    self.assertEqual(
                        said,
                        {"open": 0, "write": 0, "read": len(RESPONSE_MARK) * 100, "end": 0, "close": 0,
                         "closed": BAD_HANDLE},
                    )  # fmt: skip
                    self.assertEqual(server.visits[0].server_name, host)
                    self.assertEqual(server.visits[0].version, name)
                    self.assertEqual(server.application_bytes, REQUEST_MARK)

    def test_an_unacceptable_certificate_is_named_and_gets_no_data(self) -> None:
        expected = {
            "expired": CERT_DATES,
            "not_yet_valid": CERT_DATES,
            "wrong_name": CERT_NAME,
            "parent_name": CERT_NAME,
            "common_name_only": CERT_NAME,
            "untrusted": CERT_UNTRUSTED,
            "self_signed": CERT_UNTRUSTED,
        }
        for library in self.libcryptos():
            for leaf, code in expected.items():
                # TLS 1.2, where the server learns whether the client went through
                # with the handshake before either side may send data.
                with self.subTest(library=library, leaf=leaf), TlsServer(
                    self.pki, answer, leaf=leaf, version=ssl.TLSVersion.TLSv1_2
                ) as server:
                    said = self.exchange(server, library=library)
                    self.assertEqual(said["open"], code)
                    self.assert_nothing_sent(server, said)
                    self.assertEqual([visit.handshake for visit in server.visits], [False])
        for leaf, code in expected.items():
            with self.subTest(leaf=leaf), TlsServer(self.pki, answer, leaf=leaf) as server:
                said = self.exchange(server)
                self.assertEqual(said["open"], code)
                self.assert_nothing_sent(server, said)

    def test_a_chosen_root_file_replaces_the_platform_roots(self) -> None:
        # The same server, trusted only through the file that vouches for it.
        with TlsServer(self.pki, answer, leaf="untrusted") as server:
            self.assertEqual(self.exchange(server, roots=self.pki.foreign_roots)["open"], 0)
        with TlsServer(self.pki, answer) as server:
            said = self.exchange(server, roots="")
            self.assertEqual(said["open"], CERT_UNTRUSTED)
            self.assert_nothing_sent(server, said)

    def test_environment_variables_do_not_add_trust(self) -> None:
        settings = self.scratch / "openssl.cnf"
        settings.write_text(
            "openssl_conf = all\n[all]\nssl_conf = tls\n[tls]\nsystem_default = defaults\n"
            f"[defaults]\nVerifyCAFile = {self.pki.roots}\nVerifyMode = Once\nMinProtocol = None\n",
            encoding="utf-8",
        )
        for name, value in (
            ("SSL_CERT_FILE", self.pki.roots),
            ("SSL_CERT_DIR", self.scratch),
            ("OPENSSL_CONF", settings),
        ):
            with self.subTest(name=name), TlsServer(self.pki, answer) as server:
                said = self.ask(
                    "exchange", "localhost", server.port, "", 3000, 5000, port=server.port, **{name: str(value)}
                )
                self.assertEqual(said["open"], CERT_UNTRUSTED)
                self.assert_nothing_sent(server, said)

    def test_without_trust_roots_nothing_is_even_looked_up(self) -> None:
        garbage = self.scratch / "garbage.pem"
        garbage.write_text("not a certificate\n", encoding="utf-8")
        empty = self.scratch / "empty.pem"
        empty.write_text("", encoding="utf-8")
        for roots in (self.scratch / "missing.pem", garbage, empty, self.scratch):
            log = self.scratch / f"lookups-{roots.name}.log"
            with self.subTest(roots=roots.name), TlsServer(self.pki, answer) as server:
                said = self.ask(
                    "exchange", "localhost", server.port, roots, 3000, 5000, port=server.port, LOOPBACK_LOG=str(log)
                )
                self.assertEqual(said["open"], NO_TRUST_ROOTS)
                self.assertEqual(server.visits, [])
                self.assertEqual(log.read_text(encoding="utf-8"), "loaded -\n")

    def test_a_peer_that_only_speaks_tls_1_1_is_refused(self) -> None:
        with LegacyServer() as server:
            said = self.exchange(server)
        self.assertEqual(said["open"], HANDSHAKE)
        self.assertEqual(said["write"], BAD_HANDLE)
        self.assertTrue(server.offered_versions)
        self.assertLessEqual(set(server.offered_versions), {0x0303, 0x0304})
        # The refusal is an alert, and there is nothing after it.
        self.assertEqual(server.answers, [LegacyServer.ALERT])

    def test_a_peer_that_does_not_speak_tls_is_refused(self) -> None:
        class Plain(LoopbackServer):
            def serve(self, raw: object, visit: object) -> None:
                raw.recv(4096)
                raw.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

        with Plain() as server:
            self.assertEqual(self.exchange(server)["open"], HANDSHAKE)

    def test_every_phase_of_a_connection_has_a_deadline(self) -> None:
        def mute(conversation: Conversation) -> None:
            conversation.receive()
            conversation.pause(PROCESS_LIMIT_S)

        def drip(conversation: Conversation) -> None:
            conversation.receive()
            for _ in range(200):
                conversation.send(b".")
                conversation.pause(0.05)

        cases = {
            "lookup": (SilentServer(), "slow.test", 400, 5000, "open"),
            "handshake": (SilentServer(), "localhost", 400, 5000, "open"),
            "read": (TlsServer(self.pki, mute), "localhost", 400, 5000, "end"),
            # Each read succeeds in time, so only the total can end this one.
            "total": (TlsServer(self.pki, drip), "localhost", 400, 900, "end"),
        }
        for name, (server, host, setup, total, where) in cases.items():
            with self.subTest(phase=name), server:
                started = time.monotonic()
                said = self.exchange(server, host=host, setup=setup, total=total)
                elapsed = time.monotonic() - started
                self.assertEqual(said[where], TIMEOUT)
                self.assertLess(elapsed, 3)
                if where == "end":
                    # Once a deadline has passed the connection stays dead.
                    self.assertEqual(said["again"], CLOSED)

    def test_a_cut_connection_is_not_an_end_of_stream(self) -> None:
        def cut(conversation: Conversation) -> None:
            conversation.receive()
            conversation.send(b"half")

        with TlsServer(self.pki, cut) as server:
            said = self.exchange(server)
        self.assertEqual((said["read"], said["end"]), (4, CLOSED))

    def test_writing_to_a_peer_that_left_is_an_error_and_not_a_signal(self) -> None:
        def leave(conversation: Conversation) -> None:
            conversation.receive()

        for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
            with self.subTest(version=version), TlsServer(self.pki, leave, version=version) as server:
                said = self.ask("persist", "localhost", server.port, self.pki.roots, port=server.port)
                self.assertEqual(said, {"write": CLOSED, "close": 0})

    def test_a_name_or_port_that_is_not_there_is_told_apart(self) -> None:
        with SilentServer() as server:
            self.assertEqual(self.exchange(server, host="nowhere.test")["open"], UNRESOLVED)
            closed_port = server.port
        said = self.ask("exchange", "localhost", closed_port, self.pki.roots, 1000, 1000, port=closed_port)
        self.assertEqual(said["open"], UNREACHABLE)

    def test_libssl_gives_back_no_memory_that_still_holds_plaintext(self) -> None:
        # Both record layers, because TLS 1.2 and 1.3 are separate code in OpenSSL.
        for library in self.libcryptos():
            for version in (ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3):
                with self.subTest(library=library, version=version), TlsServer(
                    self.pki, answer, version=version
                ) as server:
                    said = self.ask(
                        "residue", "localhost", server.port, self.pki.roots, port=server.port,
                        MCBOT_CRYPTO_LIB=str(library),
                    )  # fmt: skip
                    self.assertEqual(server.application_bytes, REQUEST_MARK)
                    self.assertEqual(said, {"write": 0, "read": 8, "freed": 1, "request": 0, "response": 0})

    # --- which libssl --------------------------------------------------------

    def image(self) -> pathlib.Path:
        environment = isolated_environment(1, self.scratch / "isolation.log")
        done = subprocess.run([str(DRIVER), "image"], env=environment, capture_output=True, text=True, check=True)
        return pathlib.Path(done.stdout.strip())

    def libcryptos(self) -> list[pathlib.Path]:
        """The bound libcrypto, and the other major version when it is here too."""
        bound = self.image()
        others = [
            pathlib.Path(f"/opt/homebrew/opt/openssl@{major}/lib/libcrypto.{major}.dylib").resolve()
            for major in (3, 4)
        ]
        return [bound, *(path for path in others if path.is_file() and path != bound.resolve())]

    def installation(self, name: str) -> tuple[pathlib.Path, pathlib.Path]:
        """A directory with a copy of the bound libcrypto; the libssl path is free."""
        source = self.image()
        directory = self.scratch / name
        directory.mkdir()
        libcrypto = directory / source.name
        shutil.copy(source, libcrypto)
        return libcrypto, directory / source.name.replace("libcrypto", "libssl")

    def refusal(self, libcrypto: pathlib.Path) -> dict[str, int]:
        return self.ask("refusal", MCBOT_CRYPTO_LIB=str(libcrypto))

    def test_the_library_pair_on_this_machine_is_usable(self) -> None:
        for library in self.libcryptos():
            with self.subTest(library=library):
                self.assertEqual(self.refusal(library)["refusal"], READY)

    def test_no_libcrypto_means_no_tls(self) -> None:
        self.assertEqual(self.refusal(self.scratch / "nowhere"), {"refusal": NO_LIBCRYPTO, "open": UNAVAILABLE})

    def test_a_libcrypto_without_its_libssl_is_refused(self) -> None:
        libcrypto, _ = self.installation("alone")
        self.assertEqual(self.refusal(libcrypto), {"refusal": NO_LIBSSL, "open": UNAVAILABLE})

    def compile_stub(self, name: str, source: str, output: pathlib.Path, *linked: str) -> None:
        path = self.scratch / f"{name}.c"
        path.write_text(source, encoding="utf-8")
        # The run path finds the copied libcrypto rather than the system's.
        shared = (
            ["-dynamiclib"]
            if sys.platform == "darwin"
            else ["-shared", "-fPIC", "-Wl,--no-as-needed", f"-Wl,-rpath,{output.parent}"]
        )
        command = [os.environ.get("CC", "clang"), *shared, str(path), *linked, "-o", str(output)]
        subprocess.run(command, capture_output=True, check=True)

    def test_a_libssl_with_a_libcrypto_of_its_own_is_refused(self) -> None:
        libcrypto, libssl = self.installation("foreign")
        self.compile_stub("foreign", "unsigned long OpenSSL_version_num(void) { return 0x40000000UL; }\n", libssl)
        self.assertEqual(self.refusal(libcrypto), {"refusal": FOREIGN_LIBSSL, "open": UNAVAILABLE})

    @unittest.skipUnless(sys.platform == "darwin", "an ELF loader would let the genuine libssl share the copy")
    def test_the_genuine_libssl_next_to_a_copied_libcrypto_is_refused(self) -> None:
        # It brings the libcrypto it was built against instead of the bound copy.
        libcrypto, libssl = self.installation("copied")
        shutil.copy(self.image().with_name(libssl.name), libssl)
        self.assertEqual(self.refusal(libcrypto), {"refusal": FOREIGN_LIBSSL, "open": UNAVAILABLE})

    def test_a_libssl_without_every_symbol_is_refused(self) -> None:
        libcrypto, libssl = self.installation("incomplete")
        if sys.platform == "darwin":
            # The copy still carries the original's install name, and the stub
            # has to refer to the copy. Changing it invalidates the signature.
            for command in (["install_name_tool", "-id", str(libcrypto)], ["codesign", "--force", "--sign", "-"]):
                subprocess.run([*command, str(libcrypto)], capture_output=True, check=True)
        source = "const void *TLS_client_method(void) { return 0; }\n"
        self.compile_stub("incomplete", source, libssl, str(libcrypto))
        self.assertEqual(self.refusal(libcrypto), {"refusal": INCOMPLETE_LIBSSL, "open": UNAVAILABLE})


if __name__ == "__main__":
    unittest.main()

"""A certificate authority and a scriptable HTTPS server, made at run time.

Shared by the TLS boundary tests and the login tests. Everything here lives in a
temporary directory and on 127.0.0.1: no key or certificate is committed, and no
test talks to another machine. `isolated_environment` is what guarantees the
second half for a process under test; see loopback_only.c.
"""

from __future__ import annotations

import dataclasses
import os
import pathlib
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
from collections.abc import Callable

ROOT = pathlib.Path(__file__).resolve().parents[2]
BUILD = ROOT / "build" / "tests" / "auth"
DYLIB = ".dylib" if sys.platform == "darwin" else ".so"
ISOLATION = BUILD / f"loopback_only{DYLIB}"

# The hosts the login really uses. Only the preloaded library makes these names
# mean this machine.
ENDPOINT_HOSTS = (
    "login.microsoftonline.com",
    "user.auth.xboxlive.com",
    "xsts.auth.xboxlive.com",
    "api.minecraftservices.com",
    "sessionserver.mojang.com",
)
TEST_HOSTS = (*ENDPOINT_HOSTS, "localhost")

# A generous limit for one subprocess: hitting it means a bound did not hold.
PROCESS_LIMIT_S = 20

PAST = ("20200101000000Z", "20200201000000Z")
PRESENT = ("20200101000000Z", "20491231000000Z")
FUTURE = ("20480101000000Z", "20491231000000Z")


class Pki:
    """Two unrelated CAs and one certificate for every way to be wrong."""

    def __init__(self, directory: pathlib.Path) -> None:
        self.directory = directory
        self.openssl = os.environ.get("OPENSSL") or shutil.which("openssl")
        if not self.openssl:
            raise RuntimeError("the openssl command is needed to make test certificates")
        self.key = directory / "leaf.key"
        self._run("ecparam", "-genkey", "-name", "prime256v1", "-noout", "-out", str(self.key))
        self.roots = self._authority("trusted")
        self.foreign_roots = self._authority("foreign")
        names = ",".join(f"DNS:{host}" for host in TEST_HOSTS)
        self.leaves = {
            "good": self._leaf("good", "trusted", PRESENT, names),
            "expired": self._leaf("expired", "trusted", PAST, names),
            "not_yet_valid": self._leaf("not_yet_valid", "trusted", FUTURE, names),
            "wrong_name": self._leaf("wrong_name", "trusted", PRESENT, "DNS:elsewhere.example"),
            "parent_name": self._leaf("parent_name", "trusted", PRESENT, "DNS:microsoftonline.com,DNS:*.com"),
            "common_name_only": self._leaf("common_name_only", "trusted", PRESENT, None),
            "untrusted": self._leaf("untrusted", "foreign", PRESENT, names),
        }
        # The foreign root itself: self-signed, and right in every other respect.
        self.leaves["self_signed"] = self._self_signed(names)

    def _run(self, *arguments: str) -> None:
        done = subprocess.run(
            [self.openssl, *arguments], cwd=self.directory, capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            raise RuntimeError(f"openssl {arguments[0]} failed: {done.stderr}")

    def _config(self, name: str, extensions: str) -> pathlib.Path:
        path = self.directory / f"{name}.cnf"
        path.write_text(
            "[req]\ndistinguished_name = dn\nprompt = no\n[dn]\nCN = localhost\n"
            f"[ca]\ndefault_ca = here\n[here]\ndir = {self.directory}\nnew_certs_dir = {self.directory}\n"
            f"database = {self.directory}/{name}.index\nrand_serial = yes\ndefault_md = sha256\n"
            "policy = any\nunique_subject = no\n[any]\ncommonName = supplied\n"
            f"[extensions]\n{extensions}\n",
            encoding="utf-8",
        )
        (self.directory / f"{name}.index").write_text("", encoding="utf-8")
        return path

    def _authority(self, name: str) -> pathlib.Path:
        config = self._config(name, "basicConstraints = critical,CA:TRUE\nkeyUsage = critical,keyCertSign")
        key = self.directory / f"{name}.key"
        certificate = self.directory / f"{name}.pem"
        self._run("ecparam", "-genkey", "-name", "prime256v1", "-noout", "-out", str(key))
        self._run(
            "req", "-x509", "-new", "-key", str(key), "-sha256", "-days", "2", "-subj", f"/CN=bloodcraft test {name}",
            "-config", str(config), "-extensions", "extensions", "-out", str(certificate),
        )  # fmt: skip
        return certificate

    def _leaf(self, name: str, issuer: str, dates: tuple[str, str], names: str | None) -> pathlib.Path:
        extensions = "basicConstraints = critical,CA:FALSE\nextendedKeyUsage = serverAuth"
        if names is not None:
            extensions += f"\nsubjectAltName = {names}"
        config = self._config(name, extensions)
        request = self.directory / f"{name}.csr"
        certificate = self.directory / f"{name}.pem"
        self._run("req", "-new", "-key", str(self.key), "-config", str(config), "-out", str(request))
        self._run(
            "ca", "-batch", "-notext", "-config", str(config), "-extensions", "extensions",
            "-cert", str(self.directory / f"{issuer}.pem"), "-keyfile", str(self.directory / f"{issuer}.key"),
            "-startdate", dates[0], "-enddate", dates[1], "-in", str(request), "-out", str(certificate),
        )  # fmt: skip
        return certificate

    def _self_signed(self, names: str) -> pathlib.Path:
        config = self._config("self_signed", f"subjectAltName = {names}")
        certificate = self.directory / "self_signed.pem"
        self._run(
            "req", "-x509", "-new", "-key", str(self.key), "-sha256", "-days", "2",
            "-config", str(config), "-extensions", "extensions", "-out", str(certificate),
        )  # fmt: skip
        return certificate


@dataclasses.dataclass
class Visit:
    """What one connection looked like from the server's side."""

    server_name: str | None = None
    handshake: bool = False
    version: str | None = None
    # Decrypted application data, whatever the handler did with it.
    received: bytes = b""


class Conversation:
    """One accepted connection, as a handler sees it."""

    def __init__(self, stream: ssl.SSLSocket, visit: Visit, stopping: threading.Event) -> None:
        self.stream = stream
        self.visit = visit
        self.stopping = stopping

    def receive(self) -> bytes:
        data = self.stream.recv(65536)
        self.visit.received += data
        return data

    def request(self) -> bytes:
        """Reads one whole HTTP request, or whatever arrives before the end."""
        while b"\r\n\r\n" not in self.visit.received:
            if not self.receive():
                return self.visit.received
        head, _, body = self.visit.received.partition(b"\r\n\r\n")
        length = 0
        for line in head.split(b"\r\n")[1:]:
            name, _, value = line.partition(b":")
            if name.lower() == b"content-length":
                length = int(value)
        while len(body) < length:
            data = self.receive()
            if not data:
                break
            body += data
        return self.visit.received

    def send(self, data: bytes) -> None:
        self.stream.sendall(data)

    def finish(self) -> None:
        """Ends the stream properly, with close_notify."""
        self.stream.unwrap()

    def pause(self, seconds: float) -> None:
        """Waits, but never longer than the server lives."""
        self.stopping.wait(seconds)


Handler = Callable[[Conversation], None]


class LoopbackServer:
    """Accepts on a random port of 127.0.0.1 until the `with` block ends."""

    def __init__(self) -> None:
        self.visits: list[Visit] = []
        self._stopping = threading.Event()
        self._threads: list[threading.Thread] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self._listener.settimeout(0.05)
        self.port = self._listener.getsockname()[1]
        self._acceptor = threading.Thread(target=self._accept, daemon=True)

    def __enter__(self) -> LoopbackServer:
        self._acceptor.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stopping.set()
        self._acceptor.join()
        for thread in self._threads:
            thread.join()
        self._listener.close()

    def _accept(self) -> None:
        while not self._stopping.is_set():
            try:
                raw, _ = self._listener.accept()
            except TimeoutError:
                continue
            raw.settimeout(PROCESS_LIMIT_S)
            visit = Visit()
            self.visits.append(visit)
            thread = threading.Thread(target=self._visit, args=(raw, visit), daemon=True)
            self._threads.append(thread)
            thread.start()

    def _visit(self, raw: socket.socket, visit: Visit) -> None:
        try:
            self.serve(raw, visit)
        except (OSError, ValueError):
            # The client is entitled to hang up at any point; what it did is in
            # `visit`, and that is what the tests look at.
            pass
        finally:
            raw.close()

    def serve(self, raw: socket.socket, visit: Visit) -> None:
        raise NotImplementedError

    @property
    def application_bytes(self) -> bytes:
        return b"".join(visit.received for visit in self.visits)


class TlsServer(LoopbackServer):
    """An HTTPS server with one certificate and one handler."""

    def __init__(
        self, pki: Pki, handler: Handler, leaf: str = "good", version: ssl.TLSVersion | None = None
    ) -> None:
        super().__init__()
        self.handler = handler
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(pki.leaves[leaf], pki.key)
        if version is not None:
            self.context.minimum_version = version
            self.context.maximum_version = version

    def serve(self, raw: socket.socket, visit: Visit) -> None:
        # The callback belongs to the context, so each connection gets its name
        # through its own wrapper object.
        stream = self.context.wrap_socket(raw, server_side=True, do_handshake_on_connect=False)

        def remember(sock: ssl.SSLSocket, name: str | None, _: ssl.SSLContext) -> None:
            if sock is stream:
                visit.server_name = name

        self.context.sni_callback = remember
        with stream:
            stream.do_handshake()
            visit.handshake = True
            visit.version = stream.version()
            self.handler(Conversation(stream, visit, self._stopping))


class SilentServer(LoopbackServer):
    """Accepts the connection and never says a word."""

    def serve(self, raw: socket.socket, visit: Visit) -> None:
        self._stopping.wait(PROCESS_LIMIT_S)


class LegacyServer(LoopbackServer):
    """A peer that only speaks TLS 1.1, down to the bytes.

    Current OpenSSL builds often leave TLS 1.1 out altogether, so the one message
    that matters is written by hand: a ServerHello that selects version 3.2 with
    a cipher suite of that era. A client that accepted it would carry on with the
    handshake; one that refuses may answer with nothing but an alert.
    """

    ALERT = 21
    HANDSHAKE = 22

    def __init__(self) -> None:
        super().__init__()
        self.offered_versions: list[int] = []
        self.answers: list[int] = []

    def serve(self, raw: socket.socket, visit: Visit) -> None:
        _, hello = self._record(raw)
        self.offered_versions = self._supported_versions(hello)
        body = struct.pack("!H", 0x0302) + bytes(32) + b"\x00" + struct.pack("!H", 0xC013) + b"\x00"
        message = b"\x02" + len(body).to_bytes(3, "big") + body
        raw.sendall(struct.pack("!BHH", self.HANDSHAKE, 0x0302, len(message)) + message)
        while True:
            kind, _ = self._record(raw)
            self.answers.append(kind)

    @staticmethod
    def _record(raw: socket.socket) -> tuple[int, bytes]:
        def exactly(count: int) -> bytes:
            data = b""
            while len(data) < count:
                more = raw.recv(count - len(data))
                if not more:
                    raise OSError("the client hung up")
                data += more
            return data

        kind, _, length = struct.unpack("!BHH", exactly(5))
        return kind, exactly(length)

    @staticmethod
    def _supported_versions(hello: bytes) -> list[int]:
        at = 4 + 2 + 32
        at += 1 + hello[at]
        at += 2 + struct.unpack_from("!H", hello, at)[0]
        at += 1 + hello[at]
        end = at + 2 + struct.unpack_from("!H", hello, at)[0]
        at += 2
        while at < end:
            kind, length = struct.unpack_from("!HH", hello, at)
            at += 4
            if kind == 43:
                return [value for (value,) in struct.iter_unpack("!H", hello[at + 1 : at + length])]
            at += length
        return []


def isolated_environment(port: int, log: pathlib.Path, hosts: tuple[str, ...] = TEST_HOSTS) -> dict[str, str]:
    """The environment that pins a child process to one port of this machine."""
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MCBOT_", "BLOODCRAFT_", "SSL_", "OPENSSL_", "LOOPBACK_"))
    }
    environment["DYLD_INSERT_LIBRARIES" if sys.platform == "darwin" else "LD_PRELOAD"] = str(ISOLATION)
    environment["LOOPBACK_PORT"] = str(port)
    environment["LOOPBACK_HOSTS"] = ",".join(hosts)
    environment["LOOPBACK_LOG"] = str(log)
    return environment


def require_isolation(command: list[str], directory: pathlib.Path) -> None:
    """Refuses to go on unless `command` really runs with the library loaded.

    `command` must be one that opens no connection. Without this check a binary
    that ignores the preload would take the login to the real endpoints.
    """
    log = directory / "isolation.log"
    subprocess.run(
        command, env=isolated_environment(1, log), capture_output=True, timeout=PROCESS_LIMIT_S, check=False
    )
    if not log.is_file() or not log.read_text(encoding="utf-8").startswith("loaded"):
        raise RuntimeError(f"{command[0]} does not load {ISOLATION}; refusing to run it against a server")

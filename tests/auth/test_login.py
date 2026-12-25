"""`bloodcraft login` from the outside: the built binary, real TLS, and no internet.

The binary runs with its real endpoint URLs. loopback_only.c makes those names
mean this machine and refuses every other connection, so nothing here depends on
an option that a user could also reach. The endpoints themselves are played by
one local server with a certificate for all of their names.
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import time
import unittest

from loopback_tls import (
    BUILD,
    PROCESS_LIMIT_S,
    ROOT,
    Conversation,
    LegacyServer,
    LoopbackServer,
    Pki,
    TlsServer,
    isolated_environment,
    require_isolation,
)

BLOODCRAFT = pathlib.Path(os.environ.get("BLOODCRAFT", ROOT / "build" / "bin" / "bloodcraft"))

# Every credential the played endpoints hand out. None may ever be printed.
SECRETS = {
    "device_code": "device-credential",
    "microsoft": "microsoft-credential",
    "refresh": "refresh-credential",
    "xbox": "xbox-credential",
    "xsts": "xsts-credential",
    "minecraft": "minecraft-credential",
}
PLAYER = {"id": "986dec87b7ec47ff89ff033fdb95c4b5", "name": "HowDoesAuthWork"}
UUID = "986dec87-b7ec-47ff-89ff-033fdb95c4b5"


def http(status: int, body: bytes = b"", *fields: str, chunked: bool = False) -> bytes:
    head = [f"HTTP/1.1 {status} Whatever", *fields]
    if chunked:
        head.append("Transfer-Encoding: chunked")
        pieces = [body[at : at + 7] for at in range(0, len(body), 7)]
        body = b"".join(b"%x\r\n%s\r\n" % (len(piece), piece) for piece in pieces) + b"0\r\n\r\n"
    else:
        head.append(f"Content-Length: {len(body)}")
    return "\r\n".join([*head, "", ""]).encode() + body


class Endpoints:
    """The six endpoints of a login, answering in the documented shapes."""

    def __init__(self, interval: int = 1, expires_in: int = 60, user_code: str = "ABCD1234") -> None:
        self.approved = threading.Event()
        self.polls: list[float] = []
        self.requests: list[tuple[str, bytes]] = []
        self.device = {
            "user_code": user_code, "device_code": SECRETS["device_code"], "interval": interval,
            "verification_uri": "https://microsoft.com/link", "expires_in": expires_in, "message": "do not print",
        }  # fmt: skip

    def __call__(self, conversation: Conversation) -> None:
        request = conversation.request()
        line = request.split(b"\r\n", 1)[0].decode()
        self.requests.append((f"{conversation.visit.server_name} {line}", request))
        status, answer = self.answer(line.split(" ")[1])
        # Both framings are used within one login.
        body = json.dumps(answer).encode()
        conversation.send(http(status, body, "Content-Type: application/json", chunked=len(self.requests) % 2 == 0))
        conversation.finish()

    def answer(self, path: str) -> tuple[int, object]:
        claims = {"xui": [{"uhs": "user-hash"}]}
        if path.endswith("/devicecode"):
            return 200, self.device
        if path.endswith("/token"):
            self.polls.append(time.monotonic())
            if not self.approved.is_set():
                # A refusal that repeats what it was sent must not leak it either.
                return 400, {"error": "authorization_pending", "echo": SECRETS["device_code"]}
            return 200, {"access_token": SECRETS["microsoft"], "refresh_token": SECRETS["refresh"], "expires_in": 3600}
        if path == "/user/authenticate":
            return 200, {"Token": SECRETS["xbox"], "DisplayClaims": claims}
        if path == "/xsts/authorize":
            return 200, {"Token": SECRETS["xsts"], "DisplayClaims": claims}
        if path == "/authentication/login_with_xbox":
            return 200, {"access_token": SECRETS["minecraft"]}
        if path == "/minecraft/profile":
            return 200, PLAYER
        return 404, {}


class Login(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        scratch = tempfile.TemporaryDirectory(prefix="login-")
        cls.addClassCleanup(scratch.cleanup)
        cls.scratch = pathlib.Path(scratch.name)
        require_isolation([str(BLOODCRAFT), "--version"], cls.scratch)
        cls.pki = Pki(cls.scratch)

    def setUp(self) -> None:
        # An empty home and working directory, so that a written file shows up.
        self.home = pathlib.Path(tempfile.mkdtemp(dir=self.scratch))
        self.log = self.scratch / f"{self.home.name}.log"

    def start(self, port: int, *flags: str, **overrides: str) -> subprocess.Popen[str]:
        environment = isolated_environment(port, self.log) | {"HOME": str(self.home)} | overrides
        return subprocess.Popen(
            [str(BLOODCRAFT), *flags], env=environment, cwd=self.home, text=True, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )  # fmt: skip

    def run_login(
        self, server: LoopbackServer, *flags: str, **overrides: str
    ) -> tuple[int, list[dict[str, object]]]:
        trust = () if "--ca-file" in flags else ("--ca-file", str(self.pki.roots))
        with self.start(server.port, "login", "--json", *trust, *flags, **overrides) as process:
            out, err = process.communicate(timeout=PROCESS_LIMIT_S)
        self.assert_clean(out + err)
        self.assertEqual(err, "")
        return process.returncode, [json.loads(line) for line in out.splitlines()]

    def assert_clean(self, printed: str) -> None:
        for name, value in SECRETS.items():
            self.assertNotIn(value, printed, name)
        self.assertEqual(list(self.home.iterdir()), [], "the login wrote a file")
        self.assertNotIn("blocked", self.log.read_text(encoding="utf-8"))

    def assert_failed(self, said: tuple[int, list[dict[str, object]]], message: str) -> None:
        code, lines = said
        self.assertEqual(code, 1, lines)
        self.assertEqual(lines[-1]["message"], message)
        self.assertEqual(
            {key: lines[-1][key] for key in ("event", "ok", "status", "exit_code", "name", "uuid")},
            {"event": "result", "ok": False, "status": "failed", "exit_code": 1, "name": "", "uuid": ""},
        )

    # --- the whole login -----------------------------------------------------

    def complete(self, *flags: str) -> tuple[str, str]:
        """Logs in, approving the code only after it has been read. Returns the
        line that showed the code and the one that ended the login."""
        endpoints = Endpoints()
        with TlsServer(self.pki, endpoints) as server:
            with self.start(server.port, "login", "--ca-file", str(self.pki.roots), *flags) as process:
                # This line can only arrive if it is printed before the approval.
                prompt = process.stdout.readline()
                self.assertIn("ABCD1234", prompt)
                while not endpoints.polls and process.poll() is None:
                    time.sleep(0.01)
                endpoints.approved.set()
                rest, err = process.communicate(timeout=PROCESS_LIMIT_S)
        self.assertEqual(process.returncode, 0, rest)
        self.assertEqual(err, "")
        self.assert_clean(prompt + rest)
        self.assertGreaterEqual(endpoints.polls[1] - endpoints.polls[0], 1)
        self.assertEqual(
            [line for line, _ in endpoints.requests],
            [
                "login.microsoftonline.com POST /consumers/oauth2/v2.0/devicecode HTTP/1.1",
                "login.microsoftonline.com POST /consumers/oauth2/v2.0/token HTTP/1.1",
                "login.microsoftonline.com POST /consumers/oauth2/v2.0/token HTTP/1.1",
                "user.auth.xboxlive.com POST /user/authenticate HTTP/1.1",
                "xsts.auth.xboxlive.com POST /xsts/authorize HTTP/1.1",
                "api.minecraftservices.com POST /authentication/login_with_xbox HTTP/1.1",
                "api.minecraftservices.com GET /minecraft/profile HTTP/1.1",
            ],
        )
        # Each credential went to the endpoint that needs it, and to no other.
        carried = [{name for name, value in SECRETS.items() if value.encode() in raw} for _, raw in endpoints.requests]
        self.assertEqual(
            carried, [set(), {"device_code"}, {"device_code"}, {"microsoft"}, {"xbox"}, {"xsts"}, {"minecraft"}]
        )
        return prompt, rest

    def test_a_complete_login_reports_the_player(self) -> None:
        prompt, rest = self.complete()
        self.assertEqual(
            prompt, "login: open https://microsoft.com/link and enter the code ABCD1234 (valid for 60 seconds)\n"
        )
        self.assertEqual(rest, f"login: ok name={PLAYER['name']} uuid={UUID} (the login is not saved)\n")

    def test_a_complete_login_reports_the_player_as_json(self) -> None:
        prompt, rest = self.complete("--json")
        self.assertEqual(
            json.loads(prompt),
            {
                "event": "device_code", "command": "login", "verification_uri": "https://microsoft.com/link",
                "user_code": "ABCD1234", "expires_in_s": 60, "interval_s": 1,
            },
        )  # fmt: skip
        self.assertEqual(
            json.loads(rest),
            {
                "event": "result", "ok": True, "command": "login", "status": "ok", "exit_code": 0, "message": "",
                "name": PLAYER["name"], "uuid": UUID, "token_saved": False,
            },
        )  # fmt: skip

    # --- servers that must not be talked to ----------------------------------

    def test_no_request_reaches_a_server_that_fails_verification(self) -> None:
        dates = "the endpoint's certificate is expired or not valid yet"
        name = "the endpoint's certificate is for another host"
        untrusted = "the endpoint's certificate is not trusted"
        for leaf, message in {
            "expired": dates, "not_yet_valid": dates, "wrong_name": name, "parent_name": name,
            "common_name_only": name, "untrusted": untrusted, "self_signed": untrusted,
        }.items():  # fmt: skip
            with self.subTest(leaf=leaf), TlsServer(self.pki, Endpoints(expires_in=1), leaf=leaf) as server:
                self.assert_failed(self.run_login(server), message)
                self.assertEqual(server.application_bytes, b"")
                self.assertEqual(len(server.visits), 1)

    def test_a_server_that_only_speaks_old_tls_gets_nothing(self) -> None:
        with LegacyServer() as server:
            self.assert_failed(self.run_login(server), "the endpoint offers no acceptable TLS session")
        self.assertEqual(server.answers, [LegacyServer.ALERT])

    def test_without_a_chosen_root_file_only_the_platform_is_trusted(self) -> None:
        with TlsServer(self.pki, Endpoints(expires_in=1)) as server:
            with self.start(server.port, "login", "--json") as process:
                out, _ = process.communicate(timeout=PROCESS_LIMIT_S)
            # Which of the two depends on whether this machine has a root file.
            self.assertIn(
                json.loads(out)["message"],
                ("the endpoint's certificate is not trusted",
                 "no usable trust roots were found to verify the endpoint with"),
            )  # fmt: skip
            self.assertEqual(server.application_bytes, b"")

    def test_an_unusable_root_file_ends_the_login_before_any_connection(self) -> None:
        with TlsServer(self.pki, Endpoints(expires_in=1)) as server:
            said = self.run_login(server, "--ca-file", str(self.scratch / "missing.pem"))
            self.assert_failed(said, "no usable trust roots were found to verify the endpoint with")
            self.assertEqual(server.visits, [])

    # --- servers that misbehave after the handshake --------------------------

    def test_a_misbehaving_answer_ends_the_login_in_time(self) -> None:
        device = json.dumps(Endpoints().device).encode()

        def say(*pieces: bytes, end: bool = False, hold: bool = False):
            def handler(conversation: Conversation) -> None:
                conversation.request()
                for piece in pieces:
                    conversation.send(piece)
                if hold:
                    conversation.pause(PROCESS_LIMIT_S)
                if end:
                    conversation.finish()

            return handler

        def drip(conversation: Conversation) -> None:
            conversation.request()
            for at in range(len(device)):
                conversation.send(http(200, device)[at : at + 1])
                conversation.pause(0.05)

        malformed = "the response was not the documented shape"
        too_large = "the response was longer than this client accepts"
        closed = "the peer closed before the response was complete"
        late = "no response arrived before the deadline"
        cases = {
            "cut in the header": (say(b"HTTP/1.1 200 OK\r\nContent-"), closed),
            "cut in the body": (say(http(200, device)[:-9]), closed),
            "ended in the body": (say(http(200, device)[:-9], end=True), closed),
            "cut in a chunk": (say(http(200, device, chunked=True)[:-9]), closed),
            "nothing at all": (say(), closed),
            "endless header": (say(b"HTTP/1.1 200 OK\r\n", b"X: " + b"a" * 40000), too_large),
            "oversized body": (say(http(200, b"a" * 70000)), too_large),
            "oversized chunks": (say(http(200, b"a" * 70000, chunked=True)), too_large),
            "two lengths": (say(http(200, device, f"Content-Length: {len(device)}")), malformed),
            "length and chunks": (say(http(200, device, "Content-Length: 5", chunked=True)), malformed),
            "no length": (say(b"HTTP/1.1 200 OK\r\n\r\n" + device, end=True), malformed),
            "not json": (say(http(200, b"<html>")), malformed),
            "silence": (say(hold=True), late),
            "a slow drip": (drip, late),
        }
        for label, (handler, message) in cases.items():
            with self.subTest(label), TlsServer(self.pki, handler) as server:
                started = time.monotonic()
                self.assert_failed(self.run_login(server, "--timeout-s", "1"), message)
                self.assertLess(time.monotonic() - started, 3)
                self.assertEqual(len(server.visits), 1)

    def test_a_redirect_is_not_followed(self) -> None:
        def redirect(conversation: Conversation) -> None:
            conversation.request()
            conversation.send(http(307, b"", "Location: https://api.minecraftservices.com/elsewhere"))
            conversation.finish()

        with TlsServer(self.pki, redirect) as server:
            self.assert_failed(self.run_login(server), "the endpoint answered 307")
            self.assertEqual(len(server.visits), 1)

    def test_a_connection_lost_after_the_approval_leaks_nothing(self) -> None:
        endpoints = Endpoints()
        endpoints.approved.set()

        def handler(conversation: Conversation) -> None:
            if conversation.visit.server_name != "xsts.auth.xboxlive.com":
                endpoints(conversation)
                return
            conversation.request()
            conversation.send(http(200, json.dumps({"Token": SECRETS["xsts"]}).encode())[:-5])

        with TlsServer(self.pki, handler) as server:
            self.assert_failed(self.run_login(server), "the peer closed before the response was complete")

    # --- the wait ------------------------------------------------------------

    def test_a_code_that_expires_first_ends_the_login(self) -> None:
        endpoints = Endpoints(interval=1, expires_in=2)
        with TlsServer(self.pki, endpoints) as server:
            code, lines = self.run_login(server)
        self.assert_failed((code, lines), "the device code expired before it was approved")
        self.assertEqual(lines[0]["event"], "device_code")
        self.assertEqual(len(endpoints.polls), 1)

    def test_a_code_that_could_rewrite_the_terminal_is_not_shown(self) -> None:
        endpoints = Endpoints(user_code="A\u001b[2JB")
        with TlsServer(self.pki, endpoints) as server:
            self.assert_failed(self.run_login(server), "the code could not be shown")
        self.assertEqual(endpoints.polls, [])

    def test_a_reader_that_went_away_stops_the_login(self) -> None:
        endpoints = Endpoints(expires_in=4)
        with TlsServer(self.pki, endpoints) as server:
            with self.start(server.port, "login", "--ca-file", str(self.pki.roots)) as process:
                process.stdout.close()
                self.assertNotEqual(process.wait(timeout=PROCESS_LIMIT_S), 0)
        self.assertEqual(endpoints.polls, [])

    # --- machines without the libraries --------------------------------------

    def test_without_a_usable_library_only_the_login_is_refused(self) -> None:
        environment = isolated_environment(1, self.log)
        found = subprocess.run(
            [str(BUILD / "tls-contract"), "image"], env=environment, capture_output=True, text=True, check=True
        )
        alone = self.scratch / "alone"
        alone.mkdir()
        libcrypto = pathlib.Path(shutil.copy(found.stdout.strip(), alone))
        cases = {
            str(libcrypto): "no usable libssl matches this machine's libcrypto: "
            "no libssl lies next to the libcrypto in use",
            str(self.scratch / "nowhere"): "no audited crypto library is available",
        }
        for library, message in cases.items():
            with self.subTest(library=library), TlsServer(self.pki, Endpoints(expires_in=1)) as server:
                code, lines = self.run_login(server, MCBOT_CRYPTO_LIB=library)
                self.assertEqual((code, len(lines)), (3, 1))
                self.assertEqual((lines[0]["status"], lines[0]["message"]), ("unavailable", message))
                self.assertEqual(server.visits, [])
                for command in (["--version"], ["--self-check"], ["render-selftest", "--out", str(self.scratch / "frame.png")]):
                    with self.start(server.port, *command, MCBOT_CRYPTO_LIB=library) as process:
                        process.communicate(timeout=PROCESS_LIMIT_S)
                    self.assertEqual(process.returncode, 0, command)

    def test_there_is_no_flag_that_turns_verification_off(self) -> None:
        for flag in ("--insecure", "--no-verify", "--allow-unaudited-crypto"):
            with self.subTest(flag=flag), TlsServer(self.pki, Endpoints(expires_in=1), leaf="untrusted") as server:
                code, _ = self.run_login(server, flag)
                self.assertEqual(code, 2)
                self.assertEqual(server.visits, [])


if __name__ == "__main__":
    unittest.main()

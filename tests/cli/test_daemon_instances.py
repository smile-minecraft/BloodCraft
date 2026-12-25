#!/usr/bin/env python3
"""End-to-end tests for `bloodcraft daemon`.

Every test starts the real binary, talks to its control socket and points its
bots at servers this file opens on 127.0.0.1, on ports the kernel picks. The
servers speak just enough of the protocol to let a bot into play and to ask it
for keep-alives, so "still running" means a bot that still answers.

BLOODCRAFT names the binary; `make daemon-e2e` sets it.
"""

import json
import os
import select
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
BLOODCRAFT = os.path.abspath(os.environ.get("BLOODCRAFT", os.path.join(ROOT, "build", "bin", "bloodcraft")))

# What the daemon promises; see mc_cli_daemon_client.blood and _serve.blood.
MAX_LINE = 2048
MAX_CLIENTS = 32
IDLE_S = 3.0
FINISHED_KEPT = 32

# How long anything may take before it counts as hung.
PATIENCE_S = 15.0
# A client nobody is holding up is answered far below this.
PROMPT_S = 1.0


def eventually(predicate, what, timeout=PATIENCE_S):
    """Waits for a condition instead of for a time."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("never happened: %s" % what)
        time.sleep(0.01)


# ── a server for the bots ───────────────────────────────────────────────────


def varint(value):
    out = bytearray()
    while True:
        value, low = value >> 7, value & 0x7F
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def read_varint(data, at):
    value = shift = 0
    while True:
        if at >= len(data):
            return None, at
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, at
        shift += 7


def frame(packet_id, body=b""):
    payload = varint(packet_id) + body
    return varint(len(payload)) + payload


def text(value):
    raw = value.encode()
    return varint(len(raw)) + raw


# Packet ids from packages/mc_proto/src/generated/protocol.blood.
LOGIN_SUCCESS = 0x02
CONFIGURATION_FINISH = 0x03
PLAY_LOGIN = 0x31
PLAY_KEEP_ALIVE = 0x2C
PLAY_KEEP_ALIVE_ANSWER = 0x1C

INTO_PLAY = (
    frame(LOGIN_SUCCESS, bytes(16) + text("bot") + varint(0))
    + frame(CONFIGURATION_FINISH)
    + frame(
        PLAY_LOGIN,
        struct.pack(">i?", 1, False)
        + varint(1) + text("minecraft:overworld")
        + varint(20) + varint(10) + varint(10)
        + struct.pack(">???", False, True, False)
        + varint(0) + text("minecraft:overworld")
        + struct.pack(">qBB???", 0, 0, 255, False, False, False)
        + varint(0) + varint(63)
        + struct.pack(">?", False),
    )
)


class Session:
    """One bot's connection, seen from the server."""

    def __init__(self, conn):
        self.conn = conn
        self.user = None
        self.answers = 0
        self.closed = threading.Event()

    def run(self, stopped):
        try:
            self._serve(stopped)
        except OSError:
            pass
        self.conn.close()
        self.closed.set()

    def _serve(self, stopped):
        data = b""
        frames = 0
        while not stopped.is_set():
            readable, _, _ = select.select([self.conn], [], [], 0.05)
            if readable:
                chunk = self.conn.recv(4096)
                if not chunk:
                    return
                data += chunk
            while True:
                size, start = read_varint(data, 0)
                if size is None or len(data) < start + size:
                    break
                body, data = data[start:start + size], data[start + size:]
                frames += 1
                packet_id, at = read_varint(body, 0)
                if frames == 2:  # login start, after the handshake
                    length, at = read_varint(body, at)
                    self.user = body[at:at + length].decode()
                    self.conn.sendall(INTO_PLAY)
                elif packet_id == PLAY_KEEP_ALIVE_ANSWER and len(body) == 9:
                    self.answers += 1
            if self.user is not None:
                self.conn.sendall(frame(PLAY_KEEP_ALIVE, struct.pack(">q", 7)))


class Server:
    """A loopback Minecraft server that lets every bot in and keeps it there."""

    def __init__(self):
        self.stopped = threading.Event()
        self.sessions = []
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=64)
        self.port = self.listener.getsockname()[1]
        self.threads = [threading.Thread(target=self._accept)]
        self.threads[0].start()

    def _accept(self):
        self.listener.settimeout(0.05)
        while not self.stopped.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            session = Session(conn)
            self.sessions.append(session)
            thread = threading.Thread(target=session.run, args=(self.stopped,))
            self.threads.append(thread)
            thread.start()

    def session_of(self, user):
        """The session `user` has reached play in."""
        def found():
            return next((s for s in self.sessions if s.user == user and s.answers > 0), None)
        return eventually(found, "%s in play" % user)

    def close(self):
        self.stopped.set()
        for thread in self.threads:
            thread.join()
        self.listener.close()


# ── the daemon and its clients ──────────────────────────────────────────────


class Client:
    """One control connection that can send whatever it likes."""

    def __init__(self, path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(PATIENCE_S)
        self.sock.connect(path)
        self.data = b""

    def send(self, raw):
        try:
            self.sock.sendall(raw)
        except BrokenPipeError:
            pass  # The daemon hung up first; what it said can still be read.

    def reply(self):
        """The next reply, or None once the daemon closed the connection."""
        while b"\n" not in self.data:
            try:
                chunk = self.sock.recv(65536)
            except ConnectionResetError:
                chunk = b""
            if not chunk:
                return None
            self.data += chunk
        line, self.data = self.data.split(b"\n", 1)
        return json.loads(line)

    def ask(self, raw):
        self.send(raw)
        return self.reply()

    def close(self):
        self.sock.close()


class Daemon:
    def __init__(self, *args, umask=0o022, env=None):
        self.proc = subprocess.Popen(
            [BLOODCRAFT, "daemon", "--json", *args],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, umask=umask, env=env,
        )
        self.ready = json.loads(self.proc.stdout.readline() or "null")
        self.path = (self.ready or {}).get("socket")

    def request(self, command, **members):
        client = Client(self.path)
        try:
            return client.ask(json.dumps(dict(members, command=command)).encode() + b"\n")
        finally:
            client.close()

    def spawn(self, server, user):
        return self.request("spawn", host="127.0.0.1", port=server.port, user=user)

    def bot(self, bot_id):
        return next((b for b in self.request("list")["bots"] if b["id"] == bot_id), None)

    def wait(self):
        """Waits for the exit. Answers the code and the last line printed."""
        out, err = self.proc.communicate(timeout=PATIENCE_S)
        lines = out.splitlines()
        return self.proc.returncode, json.loads(lines[-1]) if lines else None, err

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.communicate()


def run(*args, umask=0o022, env=None):
    """A command line that is expected to end by itself."""
    return subprocess.run(
        [BLOODCRAFT, "daemon", *args], capture_output=True, text=True, timeout=PATIENCE_S, umask=umask, env=env,
    )


class DaemonTest(unittest.TestCase):
    def setUp(self):
        # A socket address holds about a hundred bytes, which the checkout's own
        # scratch directory can use up on its own. mkdtemp makes it 0700.
        self.dir = tempfile.mkdtemp(prefix="mcb-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "d.sock")

    def start(self, *args, **kwargs):
        daemon = Daemon(*args, **kwargs)
        self.addCleanup(daemon.kill)
        self.assertIsNotNone(daemon.ready, "the daemon printed nothing")
        return daemon

    def serve(self, max_bots=2):
        daemon = self.start("--socket", self.path, "--max-bots", str(max_bots))
        self.assertEqual(daemon.ready["status"], "ready", daemon.ready)
        return daemon

    def server(self):
        server = Server()
        self.addCleanup(server.close)
        return server

    def client(self, daemon):
        client = Client(daemon.path)
        self.addCleanup(client.close)
        return client

    def assert_clean_exit(self, daemon, stopped):
        code, last, err = daemon.wait()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual((last["ok"], last["status"], last["exit_code"]), (True, "stopped", 0))
        self.assertEqual(last["stopped"], stopped)
        self.assertFalse(os.path.lexists(daemon.path), "the socket is still there")

    def assert_failed(self, result, error):
        """Exit code 1 and one JSON line that names the error."""
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        event = json.loads(result.stdout)
        self.assertEqual((event["ok"], event["command"], event["status"]), (False, "daemon", "failed"))
        self.assertEqual((event["exit_code"], event["error"]), (1, error))
        self.assertTrue(event["message"])


class CommandLine(DaemonTest):
    def test_refused_arguments_exit_2(self):
        for args in (["--max-bots", "0"], ["--max-bots", "61"], ["--max-bots", "x"], ["--socket", ""], ["--nope"]):
            with self.subTest(args=args):
                result = run("--json", *args)
                self.assertEqual(result.returncode, 2)
                refusal = json.loads(result.stdout)
                self.assertEqual((refusal["ok"], refusal["status"], refusal["exit_code"]), (False, "usage", 2))
                text_result = run(*args)
                self.assertEqual(text_result.returncode, 2)
                self.assertTrue(text_result.stdout.strip())

    def test_without_a_home_a_socket_must_be_named(self):
        env = {k: v for k, v in os.environ.items() if k != "HOME"}
        result = run("--json", env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("HOME", json.loads(result.stdout)["message"])

    def test_render_plugin_that_is_no_file_fails_and_starts_nothing(self):
        # Tier 2: a path that loads no plugin is an honest refusal, the same
        # word render-selftest uses, and the daemon starts nothing.
        result = run("--json", "--socket", self.path, "--render-plugin", "fancy")
        self.assertEqual(result.returncode, 1)
        event = json.loads(result.stdout)
        self.assertEqual((event["ok"], event["status"], event["exit_code"]), (False, "failed", 1))
        self.assertEqual(event["error"], "render_plugin")
        self.assertIn("fancy", event["message"])
        self.assertFalse(os.path.lexists(self.path))
        self.assertEqual(run("--render-plugin", "fancy").returncode, 1)

    def test_text_mode_prints_one_line_per_state(self):
        with open(self.path, "w") as handle:
            handle.write("notes")
        failed = run("--socket", self.path)
        self.assertEqual(failed.returncode, 1)
        self.assertTrue(failed.stdout.startswith("daemon: failed"), failed.stdout)
        self.assertIn("path_exists", failed.stdout)
        os.remove(self.path)
        proc = subprocess.Popen([BLOODCRAFT, "daemon", "--socket", self.path], stdout=subprocess.PIPE, text=True)
        self.addCleanup(proc.stdout.close)
        self.addCleanup(proc.kill)
        self.assertTrue(proc.stdout.readline().startswith("daemon: ready"))
        proc.terminate()
        self.assertTrue(proc.stdout.readline().startswith("daemon: stopped"))
        self.assertEqual(proc.wait(PATIENCE_S), 0)


class Connect(unittest.TestCase):
    def test_a_session_that_ran_its_time_exits_0(self):
        server = Server()
        self.addCleanup(server.close)
        base = [BLOODCRAFT, "connect", "--host", "127.0.0.1", "--port", str(server.port), "--user", "ann", "--duration-s", "1"]
        done = subprocess.run(base + ["--json"], capture_output=True, text=True, timeout=PATIENCE_S)
        self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout)
        event = json.loads(done.stdout)
        self.assertEqual((event["ok"], event["command"], event["status"], event["exit_code"]), (True, "connect", "ok", 0))
        self.assertEqual((event["user"], event["dimension"]), ("ann", "minecraft:overworld"))
        self.assertGreater(event["keep_alives_answered"], 0)

    def _run_backlog(self, target_bytes):
        ka = frame(PLAY_KEEP_ALIVE, struct.pack(">q", 12345))
        count = target_bytes // len(ka)
        payload = INTO_PLAY + ka * count
        srv = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(srv.close)
        port = srv.getsockname()[1]

        def serve():
            conn, _ = srv.accept()
            with conn:
                buf = b""
                frames = 0
                while True:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                    while True:
                        sz, st = read_varint(buf, 0)
                        if sz is None or len(buf) < st + sz:
                            break
                        buf = buf[st + sz:]
                        frames += 1
                        if frames == 2:
                            # Send backlog concurrently while draining answers so
                            # large bursts cannot deadlock the loopback buffers.
                            writer = threading.Thread(target=conn.sendall, args=(payload,), daemon=True)
                            writer.start()
                            ans_buf = b""
                            answers = 0
                            while answers < count:
                                c2 = conn.recv(65536)
                                if not c2:
                                    break
                                ans_buf += c2
                                while True:
                                    s2, st2 = read_varint(ans_buf, 0)
                                    if s2 is None or len(ans_buf) < st2 + s2:
                                        break
                                    body2 = ans_buf[st2:st2 + s2]
                                    ans_buf = ans_buf[st2 + s2:]
                                    pid, _ = read_varint(body2, 0)
                                    if pid == PLAY_KEEP_ALIVE_ANSWER:
                                        answers += 1
                            writer.join(timeout=5.0)
                            return

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        started = time.monotonic()
        done = subprocess.run(
            [BLOODCRAFT, "connect", "--host", "127.0.0.1", "--port", str(port), "--user", "bench", "--json"],
            capture_output=True, text=True, timeout=PATIENCE_S,
        )
        elapsed = time.monotonic() - started
        thread.join(timeout=5.0)
        # Peer closes cleanly once all keep-alives are answered, so connect ends
        # with connection_closed after draining every queued frame.
        report = json.loads(done.stdout)
        self.assertEqual(report["message"], "connection_closed", done.stdout)
        return elapsed

    def test_keep_alive_backlog_drains_linearly_over_tcp(self):
        t_small = self._run_backlog(200 * 1024)
        t_large = self._run_backlog(800 * 1024)
        # 0.8 MB backlog must finish well under 1 s and scale linearly vs 0.2 MB.
        self.assertLess(t_large, 1.0)
        self.assertLess(t_large, t_small * 6.0 + 0.15)


class SocketFile(DaemonTest):
    def test_the_default_socket_works_out_of_the_box(self):
        home = os.path.join(self.dir, "home")
        os.mkdir(home, 0o755)
        env = dict(os.environ, HOME=home)
        for _ in range(2):  # the directory is made once and reused
            daemon = self.start(env=env)
            self.assertEqual(daemon.ready["status"], "ready", daemon.ready)
            self.assertEqual(daemon.path, os.path.join(home, ".bloodcraft", "daemon.sock"))
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(daemon.path)).st_mode), 0o700)
            self.assertTrue(daemon.request("list")["ok"])
            daemon.request("shutdown")
            self.assert_clean_exit(daemon, stopped=0)

    def test_a_socket_others_could_reach_is_refused(self):
        os.chmod(self.dir, 0o755)
        self.assert_failed(run("--json", "--socket", self.path), "socket_not_private")
        self.assertFalse(os.path.lexists(self.path), "the refused socket was left behind")
        # The same directory is fine when the socket itself shuts others out.
        daemon = self.start("--socket", self.path, umask=0o077)
        self.assertEqual(daemon.ready["status"], "ready", daemon.ready)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode) & 0o077, 0)

    def test_a_default_directory_that_was_opened_up_is_refused(self):
        os.mkdir(os.path.join(self.dir, ".bloodcraft"), 0o755)
        self.assert_failed(run("--json", env=dict(os.environ, HOME=self.dir)), "socket_not_private")

    def test_a_file_on_the_path_is_left_alone(self):
        with open(self.path, "w") as handle:
            handle.write("notes")
        self.assert_failed(run("--json", "--socket", self.path), "path_exists")
        with open(self.path) as handle:
            self.assertEqual(handle.read(), "notes")

    def test_a_path_no_socket_can_have_is_refused(self):
        self.assert_failed(run("--json", "--socket", os.path.join(self.dir, "x" * 120)), "path_too_long")
        self.assert_failed(run("--json", "--socket", os.path.join(self.dir, "no", "d.sock")), "bind_failed")

    def test_a_running_daemon_is_not_replaced_but_a_killed_one_is(self):
        first = self.serve()
        self.assert_failed(run("--json", "--socket", self.path), "daemon_running")
        self.assertTrue(first.request("list")["ok"])
        first.kill()
        self.assertTrue(os.path.lexists(self.path), "a killed daemon cannot clean up")
        second = self.serve()
        self.assertTrue(second.request("list")["ok"])

    def test_one_of_many_takes_over_a_dead_socket(self):
        # Each round leaves a dead socket behind and starts several daemons on
        # it at once. Exactly one may say it is ready, and it has to be the one
        # that answers.
        for _ in range(5):
            self.serve().kill()
            racers = [
                subprocess.Popen(
                    [BLOODCRAFT, "daemon", "--json", "--socket", self.path],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                for _ in range(6)
            ]
            for racer in racers:
                self.addCleanup(lambda racer=racer: (racer.kill(), racer.communicate()))
            said = [json.loads(racer.stdout.readline()) for racer in racers]
            self.assertEqual(sorted(event["status"] for event in said), ["failed"] * 5 + ["ready"], said)
            self.assertEqual({event["error"] for event in said if not event["ok"]}, {"daemon_running"})
            client = Client(self.path)
            self.assertTrue(client.ask(b'{"command":"shutdown"}\n')["ok"])
            client.close()
            winner = next(racer for racer, event in zip(racers, said) if event["ok"])
            self.assertEqual(winner.wait(PATIENCE_S), 0)

    def test_only_its_own_socket_file_is_removed(self):
        daemon = self.serve()
        client = self.client(daemon)
        os.remove(self.path)
        with open(self.path, "w") as handle:
            handle.write("someone else's")
        self.assertTrue(client.ask(b'{"command":"shutdown"}\n')["ok"])
        self.assertEqual(daemon.wait()[0], 0)
        self.assertTrue(os.path.isfile(self.path))


class Bots(DaemonTest):
    def test_bots_run_side_by_side_and_stop_one_by_one(self):
        server = self.server()
        daemon = self.serve(max_bots=3)
        self.assertEqual([daemon.spawn(server, user)["id"] for user in ("ann", "bob", "cat")], [1, 2, 3])
        sessions = {user: server.session_of(user) for user in ("ann", "bob", "cat")}
        listed = daemon.request("list")
        self.assertEqual((listed["ok"], listed["count"], listed["capacity"]), (True, 3, 3))
        self.assertEqual([(b["user"], b["port"], b["status"], b["active"]) for b in listed["bots"]],
                         [(user, server.port, "running", True) for user in ("ann", "bob", "cat")])

        refused = daemon.spawn(server, "dan")
        self.assertEqual((refused["ok"], refused["error"], refused["count"]), (False, "capacity", 3))
        self.assertIn("3", refused["message"])

        stopped = daemon.request("stop", id=2)
        self.assertEqual((stopped["ok"], stopped["id"], stopped["stopped"], stopped["count"]), (True, 2, 1, 2))
        self.assertTrue(sessions["bob"].closed.wait(PATIENCE_S))
        self.assertEqual((daemon.bot(2)["status"], daemon.bot(2)["reason"]), ("stopped", "stop_requested"))
        # The others are not just listed as running: they still answer.
        for user in ("ann", "cat"):
            seen = sessions[user].answers
            eventually(lambda: sessions[user].answers > seen + 2, "%s answers on" % user)
            self.assertFalse(sessions[user].closed.is_set())
        self.assertEqual([daemon.bot(i)["status"] for i in (1, 3)], ["running", "running"])

        again = daemon.request("stop", id=2)
        self.assertEqual((again["ok"], again["error"]), (False, "not_found"))
        # The slot is free and the id is not used again.
        self.assertEqual(daemon.spawn(server, "dan")["id"], 4)
        server.session_of("dan")

        bye = daemon.request("shutdown")
        self.assertEqual((bye["ok"], bye["stopped"]), (True, 3))
        self.assert_clean_exit(daemon, stopped=3)
        for session in server.sessions:
            self.assertTrue(session.closed.wait(PATIENCE_S))

    def test_a_bot_that_cannot_connect_only_ends_itself(self):
        server = self.server()
        daemon = self.serve()
        daemon.spawn(server, "ann")
        ann = server.session_of("ann")
        with socket.create_server(("127.0.0.1", 0)) as closed:
            port = closed.getsockname()[1]
        bad = daemon.request("spawn", host="127.0.0.1", port=port, user="bob")
        self.assertTrue(bad["ok"])
        eventually(lambda: not daemon.bot(bad["id"])["active"], "bob ends")
        ended = daemon.bot(bad["id"])
        self.assertEqual((ended["status"], ended["reason"]), ("ended", "connect_failed"))
        self.assertEqual(daemon.request("list")["count"], 1)
        seen = ann.answers
        eventually(lambda: ann.answers > seen, "ann answers on")
        self.assertTrue(daemon.spawn(server, "cat")["ok"])

    def test_a_server_that_hangs_up_ends_its_bots(self):
        server, doomed = self.server(), self.server()
        daemon = self.serve()
        daemon.spawn(server, "ann")
        gone = daemon.spawn(doomed, "bob")["id"]
        doomed.session_of("bob")
        doomed.close()
        eventually(lambda: not daemon.bot(gone)["active"], "bob ends")
        self.assertEqual(daemon.bot(gone)["reason"], "connection_closed")
        self.assertEqual(daemon.bot(1)["status"], "running")

    def test_a_silent_server_does_not_delay_a_stop(self):
        daemon = self.serve()
        with socket.create_server(("127.0.0.1", 0)) as silent:
            daemon.request("spawn", host="127.0.0.1", port=silent.getsockname()[1], user="ann")
            silent.settimeout(PATIENCE_S)
            conn, _ = silent.accept()
            with conn:
                started = time.monotonic()
                self.assertEqual(daemon.request("stop", id=1)["stopped"], 1)
                self.assertLess(time.monotonic() - started, PROMPT_S)

    def test_a_connect_that_hangs_does_not_delay_a_stop(self):
        daemon = self.serve()
        # A port that is taken but does not listen: macOS goes on trying it for
        # seconds. Linux refuses at once, which leaves nothing to delay.
        with socket.socket() as mute:
            mute.bind(("127.0.0.1", 0))
            port = mute.getsockname()[1]
            daemon.request("spawn", host="127.0.0.1", port=port, user="ann")
            if sys.platform == "darwin":
                started = time.monotonic()
                self.assertEqual(daemon.request("stop", id=1)["stopped"], 1)
                self.assertLess(time.monotonic() - started, PROMPT_S)
            daemon.request("spawn", host="127.0.0.1", port=port, user="bob")
            started = time.monotonic()
            self.assertTrue(daemon.request("shutdown")["ok"])
            self.assertEqual(daemon.wait()[0], 0)
            self.assertLess(time.monotonic() - started, PROMPT_S)

    def test_finished_bots_are_forgotten_in_the_end(self):
        server = self.server()
        daemon = self.serve(max_bots=1)
        rounds = FINISHED_KEPT + 8
        for expected in range(1, rounds + 1):
            self.assertEqual(daemon.spawn(server, "bot%d" % expected)["id"], expected)
            self.assertEqual(daemon.request("stop", id=expected)["stopped"], 1)
        listed = daemon.request("list")
        self.assertEqual(listed["count"], 0)
        self.assertEqual([b["id"] for b in listed["bots"]], list(range(rounds - FINISHED_KEPT + 1, rounds + 1)))

    def test_signals_end_the_daemon_cleanly(self):
        for number in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=number):
                server = self.server()
                daemon = self.serve()
                for user in ("ann", "bob"):
                    daemon.spawn(server, user)
                    server.session_of(user)
                daemon.proc.send_signal(number)
                self.assert_clean_exit(daemon, stopped=2)
                for session in server.sessions:
                    self.assertTrue(session.closed.wait(PATIENCE_S))


class Clients(DaemonTest):
    def assert_prompt(self, daemon):
        """Somebody else is still answered, and at once."""
        started = time.monotonic()
        self.assertTrue(daemon.request("list")["ok"])
        self.assertLess(time.monotonic() - started, PROMPT_S)

    def test_bad_requests_are_answered_on_a_connection_that_lives_on(self):
        daemon = self.serve()
        client = self.client(daemon)
        for raw, error in (
            (b"hello", "bad_json"),
            (b'{"command":"list"', "bad_json"),
            (b'{"command":"li\xffst"}', "bad_json"),
            (b"", "bad_json"),
            (b"[]", "bad_request"),
            (b'{"command":7}', "bad_request"),
            (b'{"command":"frobnicate"}', "unknown_command"),
            (b'{"command":"stop"}', "bad_request"),
            (b'{"command":"stop","id":"1"}', "bad_request"),
            (b'{"command":"stop","id":99}', "not_found"),
            (b'{"command":"spawn","host":"127.0.0.1","port":70000,"user":"a"}', "bad_request"),
            (b'{"command":"spawn","host":"example.com","port":4000,"user":"a"}', "bad_request"),
            (b'{"command":"spawn","host":"127.0.0.1","port":4000}', "bad_request"),
        ):
            with self.subTest(raw=raw):
                reply = client.ask(raw + b"\n")
                self.assertEqual((reply["ok"], reply["error"]), (False, error))
                self.assertTrue(reply["message"])
        self.assertTrue(client.ask(b'{"comm\\u0061nd":"list"}\r\n')["ok"])
        self.assertEqual(daemon.request("list")["bots"], [])

    def test_a_line_that_is_too_long_ends_only_its_client(self):
        daemon = self.serve()
        padding = b" " * (MAX_LINE - len(b'{"command":"list"}'))
        self.assertTrue(self.client(daemon).ask(b'{"command":"list"}' + padding + b"\n")["ok"])
        for ending in (b"\n", b""):  # ended, and still going
            client = self.client(daemon)
            self.assertEqual(client.ask(b"a" * (MAX_LINE + 1) + ending)["error"], "line_too_long")
            self.assertIsNone(client.reply())
        self.assert_prompt(daemon)

    def test_clients_that_go_quiet_hold_nobody_up(self):
        daemon = self.serve()
        started = time.monotonic()
        half = self.client(daemon)
        half.send(b'{"command":')
        silent = self.client(daemon)
        abandoned = self.client(daemon)
        abandoned.send(b'{"command":"li')
        abandoned.close()
        self.assert_prompt(daemon)
        # A line that arrives in pieces is still one line.
        pieces = self.client(daemon)
        pieces.send(b'{"command":')
        self.assert_prompt(daemon)
        self.assertTrue(pieces.ask(b'"list"}\n')["ok"])
        for client in (half, silent):
            self.assertEqual(client.reply()["error"], "timeout")
            self.assertIsNone(client.reply())
        waited = time.monotonic() - started
        self.assertGreater(waited, IDLE_S - 0.5)
        self.assertLess(waited, IDLE_S + 2.0)

    def test_a_full_house_is_told_so_and_recovers(self):
        daemon = self.serve()
        crowd = [self.client(daemon) for _ in range(MAX_CLIENTS)]
        for client in crowd:
            self.assertTrue(client.ask(b'{"command":"list"}\n')["ok"])
        # A burst past the limit is told so, every one of them.
        for extra in [self.client(daemon) for _ in range(MAX_CLIENTS)]:
            self.assertEqual(extra.reply()["error"], "busy")
            self.assertIsNone(extra.reply())
        for client in crowd:
            client.close()
        eventually(lambda: daemon.request("list")["ok"], "room again")

    def test_a_client_that_does_not_read_gets_everything_once_it_does(self):
        daemon = self.serve()
        client = self.client(daemon)
        requests = 40000
        sender = threading.Thread(target=client.send, args=(b'{"command":"list"}\n' * requests,))
        sender.start()
        self.assert_prompt(daemon)
        # Megabytes of replies wait for this client. The daemon does not hold
        # them: it stops taking requests, so the rest of them cannot be sent.
        sender.join(0.3)
        self.assertTrue(sender.is_alive())
        for _ in range(requests):
            self.assertTrue(client.reply()["ok"])
        sender.join()

    def test_a_client_that_finished_sending_still_gets_its_reply(self):
        daemon = self.serve()
        client = self.client(daemon)
        client.send(b'{"command":"list"}\n')
        client.sock.shutdown(socket.SHUT_WR)
        self.assertTrue(client.reply()["ok"])
        self.assertIsNone(client.reply())


if __name__ == "__main__":
    unittest.main()

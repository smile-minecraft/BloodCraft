#!/usr/bin/env python3
"""Offline end-to-end tests for `bloodcraft diff-test`.

Starts real loopback TCP fake Minecraft servers on 127.0.0.1 and drives the
compiled `bloodcraft` binary against them to verify:
  1. Two servers with identical relative behavior (even at different spawn
     coordinates) report zero differences and exit 0.
  2. Intentional block, particle, and inventory differences fail with exit 1 and
     name the differing fields in `--json` output.
  3. Pointing `--server-a` and `--server-b` at the same host:port disambiguates
     the two offline usernames so a single server does not kick duplicate logins.
  4. Single-sided disconnect fails with exit 1 and names the failing server.
  5. `live_diff_test.py` refuses to run without `--allow-world-changes`.

BLOODCRAFT names the binary; `make diff-test-e2e` sets it.
"""

from __future__ import annotations

import json
import os
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
BLOODCRAFT = os.path.abspath(os.environ.get("BLOODCRAFT", os.path.join(ROOT, "build", "bin", "bloodcraft")))
SAMPLE_SCENARIO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample.scenario")
LIVE_RUNNER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "live_diff_test.py")

# Packet ids from packages/mc_proto/src/generated/protocol.blood.
LOGIN_SUCCESS = 0x02
CONFIGURATION_FINISH = 0x03
PLAY_LOGIN = 0x31
PLAY_KEEP_ALIVE = 0x2C
PLAY_KEEP_ALIVE_ANSWER = 0x1C
BLOCK_CHANGE = 0x08
WINDOW_ITEMS = 0x12
MAP_CHUNK = 0x2D
PARTICLES = 0x2F
POSITION = 0x48
S_LOOK = 0x20

PARTICLE_FLAME = 32
PARTICLE_SMOKE = 62


def varint(value: int) -> bytes:
    if value < 0:
        value += 1 << 32
    out = bytearray()
    while True:
        value, low = value >> 7, value & 0x7F
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def read_varint(data: bytes, at: int) -> tuple[int | None, int]:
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


def frame(packet_id: int, body: bytes = b"") -> bytes:
    payload = varint(packet_id) + body
    return varint(len(payload)) + payload


def text(value: str) -> bytes:
    raw = value.encode()
    return varint(len(raw)) + raw


def packed_pos(x: int, y: int, z: int) -> bytes:
    word = ((x & 0x3FFFFFF) << 38) | ((z & 0x3FFFFFF) << 12) | (y & 0xFFF)
    return struct.pack(">Q", word & 0xFFFFFFFFFFFFFFFF)


def into_play() -> bytes:
    return (
        frame(LOGIN_SUCCESS, bytes(16) + text("bot") + varint(0))
        + frame(CONFIGURATION_FINISH)
        + frame(
            PLAY_LOGIN,
            struct.pack(">i?", 1, False)
            + varint(1)
            + text("minecraft:overworld")
            + varint(20)
            + varint(10)
            + varint(10)
            + struct.pack(">???", False, True, False)
            + varint(0)
            + text("minecraft:overworld")
            + struct.pack(">qBB???", 0, 0, 255, False, False, False)
            + varint(0)
            + varint(63)
            + struct.pack(">?", False),
        )
    )


def map_chunk_stone_floor(cx: int, cz: int) -> bytes:
    sections = b"".join(
        struct.pack(">hhBBBB", 0, 0, 0, 1 if sec <= 7 else 0, 0, 0) for sec in range(24)
    )
    return frame(
        MAP_CHUNK,
        struct.pack(">ii", cx, cz) + varint(0) + varint(len(sections)) + sections + varint(0) * 7,
    )


def position_frame(x: float, y: float, z: float) -> bytes:
    return frame(
        POSITION,
        varint(7) + struct.pack(">dddddd", x, y, z, 0.0, 0.0, 0.0) + struct.pack(">ffI", 0.0, 0.0, 0),
    )


def window_items_frame(stacks: dict[int, tuple[int, int]] | None = None) -> bytes:
    stacks = stacks or {}
    parts = [varint(0), varint(1), varint(46)]
    for slot in range(46):
        if slot in stacks:
            item_id, count = stacks[slot]
            parts.append(varint(count) + varint(item_id) + varint(0) + varint(0))
        else:
            parts.append(varint(0))
    parts.append(varint(0))  # empty carried item
    return frame(WINDOW_ITEMS, b"".join(parts))


def block_change_frame(x: int, y: int, z: int, state: int) -> bytes:
    return frame(BLOCK_CHANGE, packed_pos(x, y, z) + varint(state))


def particles_frame(x: float, y: float, z: float, kind_id: int, amount: int) -> bytes:
    body = (
        struct.pack(">??dddffffi", False, False, x, y, z, 0.0, 0.0, 0.0, 0.0, amount)
        + varint(kind_id)
    )
    return frame(PARTICLES, body)


class FakeDiffServer:
    """Loopback Minecraft server speaking scripted welcome and on_look frames."""

    def __init__(
        self,
        *,
        spawn: tuple[float, float, float] = (0.5, 65.0, 0.5),
        welcome_extra: bytes = b"",
        stacks: dict[int, tuple[int, int]] | None = None,
        on_look: bytes = b"",
        hang_up_on_look: bool = False,
        reject_duplicate_users: bool = False,
    ) -> None:
        self.spawn = spawn
        self.welcome_extra = welcome_extra
        self.stacks = stacks or {}
        self.on_look = on_look
        self.hang_up_on_look = hang_up_on_look
        self.reject_duplicate_users = reject_duplicate_users
        self.stopped = threading.Event()
        self.active_users: set[str] = set()
        self.seen_users: list[str] = []
        self.lock = threading.Lock()
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=16)
        self.port = self.listener.getsockname()[1]
        self.threads: list[threading.Thread] = []
        accept_thread = threading.Thread(target=self._accept, daemon=True)
        self.threads.append(accept_thread)
        accept_thread.start()

    def address(self) -> str:
        return f"127.0.0.1:{self.port}"

    def _accept(self) -> None:
        self.listener.settimeout(0.05)
        while not self.stopped.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            t = threading.Thread(target=self._serve, args=(conn,), daemon=True)
            self.threads.append(t)
            t.start()

    def _serve(self, conn: socket.socket) -> None:
        user: str | None = None
        data = b""
        frames = 0
        look_armed = True
        last_beat = 0.0
        try:
            while not self.stopped.is_set():
                readable, _, _ = select.select([conn], [], [], 0.05)
                if readable:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                while True:
                    size, start = read_varint(data, 0)
                    if size is None or len(data) < start + size:
                        break
                    body, data = data[start : start + size], data[start + size :]
                    frames += 1
                    packet_id, at = read_varint(body, 0)
                    if frames == 2:
                        length, at = read_varint(body, at)
                        assert length is not None
                        user = body[at : at + length].decode()
                        with self.lock:
                            self.seen_users.append(user)
                            if self.reject_duplicate_users and user in self.active_users:
                                return
                            self.active_users.add(user)
                        cx = int(self.spawn[0]) // 16
                        cz = int(self.spawn[2]) // 16
                        conn.sendall(
                            into_play()
                            + map_chunk_stone_floor(cx, cz)
                            + position_frame(*self.spawn)
                            + window_items_frame(self.stacks)
                            + self.welcome_extra
                        )
                    elif frames > 2 and packet_id == S_LOOK and look_armed:
                        look_armed = False
                        if self.hang_up_on_look:
                            return
                        if self.on_look:
                            conn.sendall(self.on_look)
                if user is not None and time.monotonic() - last_beat > 0.25:
                    last_beat = time.monotonic()
                    conn.sendall(frame(PLAY_KEEP_ALIVE, struct.pack(">q", 7)))
        except OSError:
            pass
        finally:
            if user is not None:
                with self.lock:
                    self.active_users.discard(user)
            conn.close()

    def close(self) -> None:
        self.stopped.set()
        self.listener.close()
        for t in self.threads:
            t.join(timeout=1.0)


def run_diff_test(server_a: str, server_b: str, scenario: str) -> tuple[int, dict[str, object]]:
    proc = subprocess.run(
        [
            BLOODCRAFT,
            "diff-test",
            "--server-a",
            server_a,
            "--server-b",
            server_b,
            "--scenario",
            scenario,
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    payload = json.loads(proc.stdout.strip())
    return proc.returncode, payload


class DiffTestE2ETests(unittest.TestCase):
    def test_identical_servers_with_spawn_offset_report_zero_differences(self) -> None:
        srv_a = FakeDiffServer(
            spawn=(0.5, 65.0, 0.5),
            welcome_extra=block_change_frame(1, 64, 0, 70000),
            stacks={36: (1, 8)},
        )
        srv_b = FakeDiffServer(
            spawn=(4.5, 65.0, 2.5),
            welcome_extra=block_change_frame(5, 64, 2, 70000),
            stacks={36: (1, 8)},
        )
        try:
            code, report = run_diff_test(srv_a.address(), srv_b.address(), SAMPLE_SCENARIO)
            self.assertEqual(code, 0)
            self.assertTrue(report["ok"])
            self.assertEqual(report["differences"], 0)
            self.assertEqual(report["steps"], 4)
            self.assertEqual(srv_a.seen_users, ["diffbot"])
            self.assertEqual(srv_b.seen_users, ["diffbot"])
        finally:
            srv_a.close()
            srv_b.close()

    def test_intentional_block_particle_and_inventory_differences_are_reported(self) -> None:
        scenario_text = (
            "version 1\n"
            "name diff-e2e\n"
            "step join user=diffbot\n"
            "step look yaw=90.0 pitch=0.0\n"
            "step wait ticks=3\n"
            "step move x=1.0 y=0.0 z=0.0\n"
            "step observe\n"
        )
        srv_a = FakeDiffServer(
            spawn=(0.5, 65.0, 0.5),
            welcome_extra=block_change_frame(1, 64, 0, 70000),
            stacks={36: (1, 8)},
            on_look=particles_frame(1.5, 65.5, 0.5, PARTICLE_FLAME, 2),
        )
        srv_b = FakeDiffServer(
            spawn=(0.5, 65.0, 0.5),
            welcome_extra=block_change_frame(1, 64, 0, 70001),
            stacks={36: (1, 4)},
            on_look=particles_frame(1.5, 65.5, 0.5, PARTICLE_SMOKE, 5),
        )
        with tempfile.NamedTemporaryFile("w", suffix=".scenario", delete=False) as handle:
            handle.write(scenario_text)
            scenario_path = handle.name
        try:
            code, report = run_diff_test(srv_a.address(), srv_b.address(), scenario_path)
            self.assertEqual(code, 1)
            self.assertFalse(report["ok"])
            self.assertGreaterEqual(report["block_differences"], 1)
            self.assertGreaterEqual(report["inventory_differences"], 1)
            self.assertGreaterEqual(report["particle_differences"], 1)
            kinds = {item["kind"] for item in report["details"]}
            self.assertIn("block", kinds)
            self.assertIn("inventory", kinds)
            self.assertIn("particle", kinds)
        finally:
            os.unlink(scenario_path)
            srv_a.close()
            srv_b.close()

    def test_same_host_port_disambiguates_usernames(self) -> None:
        srv = FakeDiffServer(reject_duplicate_users=True)
        try:
            code, report = run_diff_test(srv.address(), srv.address(), SAMPLE_SCENARIO)
            self.assertEqual(code, 0)
            self.assertTrue(report["ok"])
            self.assertEqual(report["differences"], 0)
            self.assertEqual(sorted(srv.seen_users), ["diffbot_a", "diffbot_b"])
        finally:
            srv.close()

    def test_single_sided_disconnect_reports_failure(self) -> None:
        srv_a = FakeDiffServer()
        srv_b = FakeDiffServer(hang_up_on_look=True)
        try:
            code, report = run_diff_test(srv_a.address(), srv_b.address(), SAMPLE_SCENARIO)
            self.assertEqual(code, 1)
            self.assertFalse(report["ok"])
            self.assertIn(srv_b.address(), report["message"])
        finally:
            srv_a.close()
            srv_b.close()

    def test_live_runner_refuses_without_allow_world_changes(self) -> None:
        proc = subprocess.run(
            [
                sys.executable,
                LIVE_RUNNER,
                "--server-a",
                "127.0.0.1:1",
                "--server-b",
                "127.0.0.1:1",
                "--bloodcraft",
                BLOODCRAFT,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("--allow-world-changes", proc.stderr)


if __name__ == "__main__":
    unittest.main()

"""End-to-end tests of `bloodcraft mcp` with bots that really join a server.

Every test runs the real binary, talks to it as an MCP client, and sends its
bots to a server this file opens on 127.0.0.1. That server knows one flat world
of dirt and stone and just enough rules to dig, chat, hurt and kick.

BLOODCRAFT names the binary; `make mcp-e2e` sets it.
"""

from __future__ import annotations

import base64
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import unittest
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "cli"))

from test_daemon_instances import (
    INTO_PLAY, PLAY_KEEP_ALIVE, PLAY_KEEP_ALIVE_ANSWER, eventually, frame, read_varint, varint,
)
from mcp_client import BLOODCRAFT, McpProcess, RpcRefused, ToolFailed
from test_transport_e2e import SseClient

# Packet ids from packages/mc_proto/src/generated/protocol.blood.
ENTITY_SPAWN = 0x01
DIG_ACKNOWLEDGED = 0x04
BLOCK_CHANGE = 0x08
WINDOW_ITEMS = 0x12
KICK = 0x20
PARTICLES = 0x2F
DISGUISED_CHAT = 0x21
MAP_CHUNK = 0x2D
POSITION = 0x48
HEALTH = 0x68
SYSTEM_CHAT = 0x79
CHAT_FROM_CLIENT = 0x09
CLIENT_COMMAND = 0x0C
DIG_FROM_CLIENT = 0x29

AIR, STONE, DIRT, TORCH = 0, 1, 10, 3370
HEART = 45  # In the particle registry.
SPAWN = (14.5, 64.0, 8.5)
OWN_ENTITY = 1


def nbt_text(value):
    raw = value.encode()
    return b"\x08" + struct.pack(">H", len(raw)) + raw


def packed(x, y, z):
    return struct.pack(">Q", (x & 0x3FFFFFF) << 38 | (z & 0x3FFFFFF) << 12 | y & 0xFFF)


def unpacked(raw):
    value = struct.unpack(">Q", raw)[0]
    x, z, y = value >> 38, value >> 12 & 0x3FFFFFF, value & 0xFFF
    return (x - (x >> 25 << 26), y - (y >> 11 << 12), z - (z >> 25 << 26))


def column(cx, cz, ground):
    """A chunk column filled with one block below y = 64 and air above."""
    data = b"".join(
        struct.pack(">hhBBBB", 0, 0, 0, ground if section < 8 else AIR, 0, 0) for section in range(24)
    )
    return frame(MAP_CHUNK, struct.pack(">ii", cx, cz) + varint(0) + varint(len(data)) + data + varint(0) * 7)


def health(points, food=20):
    return frame(HEALTH, struct.pack(">f", points) + varint(food) + struct.pack(">f", 5.0))


def system_chat(text):
    return frame(SYSTEM_CHAT, nbt_text(text) + b"\x00")


def spawn_entity(entity_id, kind, x, y, z):
    return frame(
        ENTITY_SPAWN,
        varint(entity_id) + bytes(16) + varint(kind) + struct.pack(">ddd", x, y, z) + b"\x00" + bytes(3) + varint(0),
    )


# West of x = 16 the ground is dirt, east of it stone.
WORLD = b"".join([
    INTO_PLAY,
    *(column(cx, cz, STONE if cx > 0 else DIRT) for cx in (-1, 0, 1) for cz in (-1, 0, 1)),
    frame(POSITION, varint(1) + struct.pack(">dddddd", *SPAWN, 0, 0, 0) + struct.pack(">ffI", 0, 0, 0)),
    health(20.0),
    frame(WINDOW_ITEMS, varint(0) + varint(1) + varint(46) + varint(0) * 46 + varint(0)),
])


class Player:
    """One bot's connection, seen from the server."""

    def __init__(self, conn, world):
        self.conn, self.world = conn, world
        self.user = None
        self.answers = 0
        self.chat = []
        self.respawns = 0
        self.packets = []
        self.sending = threading.Lock()
        self.closed = threading.Event()

    def send(self, raw):
        with self.sending:
            self.conn.sendall(raw)

    def run(self):
        try:
            self._serve()
        except OSError:
            pass
        self.conn.close()
        self.closed.set()

    def _serve(self):
        data, frames, beat = b"", 0, 0.0
        while not self.world.stopped.is_set():
            readable, _, _ = select.select([self.conn], [], [], 0.05)
            if readable:
                chunk = self.conn.recv(65536)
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
                    if self.world.mute:
                        continue
                    self.send(WORLD)
                elif frames > 2:
                    self._packet(packet_id, body[at:])
            if self.user is not None and not self.world.mute and time.monotonic() - beat > 0.25:
                beat = time.monotonic()
                self.send(frame(PLAY_KEEP_ALIVE, struct.pack(">q", 7)))

    def _packet(self, packet_id, body):
        self.packets.append((packet_id, body))
        if packet_id == PLAY_KEEP_ALIVE_ANSWER and len(body) == 8:
            self.answers += 1
        elif packet_id == CHAT_FROM_CLIENT:
            length, at = read_varint(body, 0)
            said = body[at:at + length].decode()
            self.chat.append(said)
            if not said.startswith("lost"):
                self.send(frame(DISGUISED_CHAT, nbt_text(said) + varint(1) + nbt_text(self.user) + b"\x00"))
        elif packet_id == DIG_FROM_CLIENT:
            status, at = read_varint(body, 0)
            cell = unpacked(body[at:at + 8])
            sequence, _ = read_varint(body, at + 9)
            if status == 2:
                self.send(frame(BLOCK_CHANGE, packed(*cell) + varint(AIR)))
            self.send(frame(DIG_ACKNOWLEDGED, varint(sequence)))
        elif packet_id == CLIENT_COMMAND and body == b"\x00":
            self.respawns += 1


class World:
    """A loopback Minecraft server. A mute one takes a login and never answers."""

    def __init__(self, mute=False):
        self.mute = mute
        self.stopped = threading.Event()
        self.players = []
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=16)
        self.listener.settimeout(0.05)
        self.port = self.listener.getsockname()[1]
        self.threads = [threading.Thread(target=self._accept)]
        self.threads[0].start()

    def _accept(self):
        while not self.stopped.is_set():
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            player = Player(conn, self)
            self.players.append(player)
            thread = threading.Thread(target=player.run)
            self.threads.append(thread)
            thread.start()

    def player(self, user):
        return next(p for p in reversed(self.players) if p.user == user)

    def close(self):
        self.stopped.set()
        for thread in self.threads:
            thread.join()
        self.listener.close()


def pixels_of(png):
    """The rows of an 8-bit RGB PNG, as lists of (r, g, b)."""
    at, head, packed_rows = 8, None, b""
    while at < len(png):
        size, kind = struct.unpack(">I4s", png[at:at + 8])
        body = png[at + 8:at + 8 + size]
        assert zlib.crc32(kind + body) == struct.unpack(">I", png[at + 8 + size:at + 12 + size])[0]
        head = struct.unpack(">IIBBBBB", body) if kind == b"IHDR" else head
        packed_rows += body if kind == b"IDAT" else b""
        at += 12 + size
    width, height, depth, colour = head[:4]
    assert (depth, colour) == (8, 2)
    raw = zlib.decompress(packed_rows)
    stride = width * 3 + 1
    rows = [raw[y * stride:(y + 1) * stride] for y in range(height)]
    assert all(row[0] == 0 for row in rows), "only unfiltered rows are expected"
    return [[tuple(row[1 + x * 3:4 + x * 3]) for x in range(width)] for row in rows]


class McpBotTest(unittest.TestCase):
    def world(self, **kwargs):
        world = World(**kwargs)
        self.addCleanup(world.close)
        return world

    def mcp(self, *flags):
        mcp = McpProcess(*flags)
        self.addCleanup(mcp.kill)
        mcp.handshake()
        return mcp

    def spawn(self, mcp, world, user):
        return mcp.call("bot_spawn", host="127.0.0.1", port=world.port, username=user)["bot_id"]

    def refused(self, code, mcp, tool, **arguments):
        with self.assertRaises(ToolFailed) as caught:
            mcp.call(tool, **arguments)
        self.assertEqual(caught.exception.code, code, caught.exception)
        self.assertTrue(caught.exception.message)
        return caught.exception

    def assert_clean_end(self, mcp, world, how):
        """The process ends by itself with nothing left open or half said."""
        began = time.monotonic()
        code, err = how()
        self.assertEqual((code, err), (0, ""))
        self.assertLess(time.monotonic() - began, 5.0)
        self.assertEqual(mcp.stray, [])
        for player in world.players:
            self.assertTrue(player.closed.wait(2.0), "a connection outlived the process")


class Lifecycle(McpBotTest):
    def test_a_bot_joins_answers_questions_and_leaves(self):
        world, mcp = self.world(), self.mcp()
        bot = self.spawn(mcp, world, "Alice")
        seen = mcp.call("bot_observe", bot_id=bot)
        self.assertTrue(seen["in_play"] and seen["alive"])
        self.assertEqual((seen["health"], seen["food"], seen["dimension"]), (20, 20, "minecraft:overworld"))
        self.assertAlmostEqual(seen["position"]["x"], SPAWN[0])
        self.assertAlmostEqual(seen["position"]["y"], SPAWN[1])
        self.assertIsNone(seen["action"])
        self.assertEqual(seen["control"]["mode"], "manual")
        self.assertFalse(seen["control"]["model_connected"])

        box = mcp.call("bot_query_blocks", bot_id=bot, **{"from": dict(x=15, y=63, z=8), "to": dict(x=16, y=64, z=8)})
        self.assertEqual(
            sorted((x, y, z, box["palette"][i]["block"]) for x, y, z, i in box["blocks"]),
            [(15, 63, 8, "dirt"), (16, 63, 8, "stone")],
        )
        self.assertEqual((box["air"], box["unloaded"], box["truncated"]), (2, 0, False))
        far = mcp.call("bot_query_blocks", bot_id=bot, **{"from": dict(x=500, y=63, z=8), "to": dict(x=501, y=63, z=8)})
        self.assertEqual((far["unloaded"], far["blocks"]), (2, []), "what was never sent is not made up")
        full = mcp.call("bot_query_blocks", bot_id=bot, **{"from": dict(x=0, y=48, z=0), "to": dict(x=15, y=63, z=15)})
        self.assertTrue(full["truncated"])
        self.assertEqual((full["not_air"], full["palette"][0]["count"]), (4096, 4096))
        self.assertLess(len(full["blocks"]), 4096)

        world.player("Alice").send(b"".join(spawn_entity(100 + i, 5, 10.0 - i, 64.0, 8.5) for i in range(3)))
        near = eventually(
            lambda: (lambda r: r if r["in_range"] == 3 else None)(
                mcp.call("bot_query_entities", bot_id=bot, radius=32, limit=2)), "three entities")
        self.assertEqual([e["entity_id"] for e in near["entities"]], [100, 101], "nearest first")
        self.assertTrue(near["truncated"])
        self.assertEqual(mcp.call("bot_query_particles", bot_id=bot)["particles"], [])
        self.assertEqual(mcp.call("bot_inventory", bot_id=bot)["slots"], [])

        gone = mcp.call("bot_disconnect", bot_id=bot, reason="done")
        self.assertTrue(gone["disconnected"])
        self.assertTrue(world.player("Alice").closed.wait(1.0))
        self.assertIn("stop_requested", self.refused("bot_ended", mcp, "bot_observe", bot_id=bot).message)
        self.refused("unknown_bot", mcp, "bot_observe", bot_id=bot + 1)
        self.assert_clean_end(mcp, world, mcp.end)

    def test_spawns_that_cannot_work_are_refused(self):
        world, mcp = self.world(), self.mcp("--max-bots", "2")
        here = dict(host="127.0.0.1", port=world.port)
        self.refused("auth_unsupported", mcp, "bot_spawn", username="Alice", auth="microsoft", **here)
        self.refused("invalid_username", mcp, "bot_spawn", username="no spaces", **here)
        self.refused("invalid_username", mcp, "bot_spawn", username="a\u00e9b", **here)
        self.refused("invalid_server", mcp, "bot_spawn", username="Alice", host="example.invalid", port=1)
        with socket.create_server(("127.0.0.1", 0)) as gone:
            closed = gone.getsockname()[1]
        self.refused("connect_failed", mcp, "bot_spawn", username="Alice", host="127.0.0.1", port=closed)
        self.assertEqual(world.players, [])
        # A server that hangs up during the login: its own reason, every time.
        rude = self.world(mute=True)
        for turn in range(5):
            joining = mcp.start("bot_spawn", username="Alice", host="127.0.0.1", port=rude.port)
            player = eventually(lambda: rude.players[turn] if len(rude.players) > turn else None, "the login")
            eventually(lambda: player.user, "the name")
            player.conn.shutdown(socket.SHUT_RDWR)
            with self.assertRaises(ToolFailed) as caught:
                mcp.finish(joining)
            self.assertEqual(caught.exception.code, "connection_closed", caught.exception)

        # Both ask for the same name at once: one gets it, and the refusals
        # above have not used up a place.
        calls = [mcp.start("bot_spawn", username=name, **here) for name in ("Alice", "aLICE")]
        codes = []
        for call in calls:
            try:
                mcp.finish(call)
                codes.append("ok")
            except ToolFailed as failure:
                codes.append(failure.code)
        self.assertEqual(sorted(codes), ["ok", "username_in_use"])
        calls = [mcp.start("bot_spawn", username=name, **here) for name in ("Bob", "Carol", "Dave")]
        codes = []
        for call in calls:
            try:
                mcp.finish(call)
                codes.append("ok")
            except ToolFailed as failure:
                codes.append(failure.code)
        self.assertEqual(sorted(codes), ["bot_limit_reached", "bot_limit_reached", "ok"])
        self.assertEqual(len(world.players), 2)
        self.assert_clean_end(mcp, world, mcp.end)

    def test_a_client_that_leaves_ends_every_bot(self):
        def leave(mcp):
            return mcp.end

        def interrupt(number):
            def how(mcp):
                def end():
                    mcp.proc.send_signal(number)
                    return mcp.ended()
                return end
            return how

        for name, how in (("eof", leave), ("int", interrupt(signal.SIGINT)), ("term", interrupt(signal.SIGTERM))):
            with self.subTest(how=name):
                world, silent, mcp = self.world(), self.world(mute=True), self.mcp()
                bots = [self.spawn(mcp, world, user) for user in ("Alice", "Bob")]
                # A long action, a long wait and a login that never finishes.
                calls = [
                    mcp.start("bot_dig", bot_id=bots[0], x=16, y=63, z=8),
                    mcp.start("bot_wait_event", bot_id=bots[1], event="death", timeout_ms=60000),
                    mcp.start("bot_spawn", host="127.0.0.1", port=silent.port, username="Carol"),
                ]
                eventually(lambda: silent.players and silent.players[0].user == "Carol", "Carol's login")
                self.assert_clean_end(mcp, world, how(mcp))
                self.assertTrue(silent.players[0].closed.wait(2.0))
                for call in calls:
                    with self.assertRaises(ToolFailed):
                        mcp.finish(call, 1.0)


class Control(McpBotTest):
    def test_a_busy_bot_holds_up_nobody(self):
        world, mcp = self.world(), self.mcp()
        alice, bob = (self.spawn(mcp, world, user) for user in ("Alice", "Bob"))
        # Stone takes seven and a half seconds with bare hands.
        digging = mcp.start("bot_dig", bot_id=alice, x=16, y=63, z=8)
        eventually(lambda: mcp.call("bot_observe", bot_id=alice)["action"] == "dig", "the dig")
        began = time.monotonic()
        self.assertIsNone(mcp.call("bot_observe", bot_id=bob)["action"])
        moved = mcp.call("bot_move_to", bot_id=bob, x=12.5, y=64, z=8.5)
        self.assertLess(time.monotonic() - began, 3.0)
        self.assertFalse(digging[1].done())
        self.assertAlmostEqual(moved["position"]["x"], 12.5, delta=0.6)
        busy = self.refused("bot_busy", mcp, "bot_move_to", bot_id=alice, x=12.5, y=64, z=8.5)
        self.assertIn("dig", busy.message)

        # The policy takes the body away in the middle of the dig.
        taken = mcp.call("bot_set_policy_mode", bot_id=alice, mode="policy")
        self.assertEqual((taken["mode"], taken["tool_actions_allowed"], taken["model_connected"]), ("policy", False, False))
        with self.assertRaises(ToolFailed) as caught:
            mcp.finish(digging, 2.0)
        self.assertEqual(caught.exception.code, "policy_in_control")
        self.refused("policy_in_control", mcp, "bot_dig", bot_id=alice, x=13, y=63, z=8)
        self.refused("policy_in_control", mcp, "bot_chat", bot_id=alice, message="hi")
        goal = mcp.call("bot_set_goal", bot_id=alice, goal="find wood", priority="high")
        self.assertEqual((goal["goal"], goal["model_connected"]), ("find wood", False))
        self.assertEqual(mcp.call("bot_observe", bot_id=alice)["control"]["goal"], "find wood")

        mcp.call("bot_set_policy_mode", bot_id=alice, mode="manual")
        dug = mcp.call("bot_dig", bot_id=alice, x=13, y=63, z=8)
        self.assertEqual(dug["broken"], "dirt")
        cell = dict(x=13, y=63, z=8)
        self.assertEqual(mcp.call("bot_query_blocks", bot_id=alice, **{"from": cell, "to": cell})["air"], 1)
        self.assert_clean_end(mcp, world, mcp.end)

    def test_what_is_not_offered_says_so(self):
        world, mcp = self.world(), self.mcp()
        bot = self.spawn(mcp, world, "Alice")
        at = dict(bot_id=bot, x=13, y=63, z=8)
        self.refused("unsupported", mcp, "bot_trade", bot_id=bot, entity_id=5, index=0)
        self.refused("unsupported", mcp, "bot_start_trace", bot_id=bot)
        self.refused("unsupported", mcp, "bot_move_to", sprint=True, **at)
        self.refused("unsupported", mcp, "bot_place", hand="off", **at)
        self.refused("raw_packet_disabled", mcp, "bot_raw_packet", bot_id=bot, packet="arm_animation")
        self.refused("nothing_to_dig", mcp, "bot_dig", bot_id=bot, x=13, y=65, z=8)
        self.refused("target_not_loaded", mcp, "bot_dig", bot_id=bot, x=900, y=65, z=8)
        self.refused("unknown_item", mcp, "bot_craft", bot_id=bot, item="no_such_thing")
        self.refused("missing_item", mcp, "bot_place", item="oak_log", **at)
        self.refused("unknown_entity", mcp, "bot_attack", bot_id=bot, entity_id=12345)
        for tool, arguments in (
            ("bot_observe", {}),
            ("bot_observe", {"bot_id": "one"}),
            ("bot_dig", {"bot_id": bot, "x": 1.5, "y": 2, "z": 3}),
            ("bot_query_entities", {"bot_id": bot, "limit": 100000}),
            ("bot_render_view", {"bot_id": bot, "width": 4000}),
            ("bot_query_blocks", {"bot_id": bot, "from": dict(x=0, y=0, z=0), "to": dict(x=63, y=63, z=63)}),
            ("no_such_tool", {}),
        ):
            with self.subTest(tool=tool, arguments=arguments), self.assertRaises(RpcRefused) as caught:
                mcp.call(tool, **arguments)
            self.assertEqual(caught.exception.error["code"], -32602)
        self.assert_clean_end(mcp, world, mcp.end)

    def test_raw_packets_go_out_only_with_the_flag(self):
        world, mcp = self.world(), self.mcp("--allow-raw-packets")
        bot = self.spawn(mcp, world, "Alice")
        sent = mcp.call("bot_raw_packet", bot_id=bot, packet="arm_animation", payload={"body_hex": "01"})
        self.assertEqual((sent["sent"], sent["confirmed"], sent["bytes"]), (True, False, 2))
        eventually(lambda: (0x3F, b"\x01") in world.player("Alice").packets, "the raw packet")
        # Valid raw hotbar selection updates tracked slot; out-of-range raw
        # held_item_slot payloads must never poison the tracked slot or crash
        # subsequent queries.
        mcp.call("bot_raw_packet", bot_id=bot, packet="held_item_slot", payload={"body_hex": "0003"})
        self.assertEqual(mcp.call("bot_observe", bot_id=bot)["held"]["hotbar_slot"], 3)
        for bad_hex in ("00ff", "0100", "000300"):
            mcp.call("bot_raw_packet", bot_id=bot, packet="held_item_slot", payload={"body_hex": bad_hex})
            seen = mcp.call("bot_observe", bot_id=bot)
            self.assertTrue(seen["alive"])
            self.assertEqual(seen["held"]["hotbar_slot"], 3)
        self.refused("bad_packet", mcp, "bot_raw_packet", bot_id=bot, packet="map_chunk", payload={"body_hex": ""})
        self.refused("bad_packet", mcp, "bot_raw_packet", bot_id=bot, packet="arm_animation", payload={"body_hex": "0"})
        self.refused("bad_packet", mcp, "bot_raw_packet", bot_id=bot, packet="arm_animation", payload={"hand": 1})
        self.assert_clean_end(mcp, world, mcp.end)


class Senses(McpBotTest):
    def test_chat_is_text_and_nothing_more(self):
        world, mcp = self.world(), self.mcp()
        bot = self.spawn(mcp, world, "Alice")
        said = mcp.call("bot_chat", bot_id=bot, message="hello \u4f60\u597d")
        self.assertTrue(said["confirmed"])
        self.assertEqual(world.player("Alice").chat, ["hello \u4f60\u597d"])
        lost = mcp.call("bot_chat", bot_id=bot, message="lost words")
        self.assertEqual((lost["sent"], lost["confirmed"]), (True, False))
        self.assertTrue(mcp.call("bot_chat", bot_id=bot, message="\u4f60" * 256)["confirmed"])
        # The game counts UTF-16 units, so 200 emoji are 400.
        for bad in ("/stop", "\U0001f600" * 200, "two\nlines"):
            self.refused("bad_message", mcp, "bot_chat", bot_id=bot, message=bad)

        hostile = '"}]}\n{"jsonrpc":"2.0","id":1,"result":{}}\r\n\u2028\x1b[31mred'
        waiting = mcp.start("bot_wait_event", bot_id=bot, event="chat", timeout_ms=10000)
        world.player("Alice").send(system_chat(hostile))
        heard = mcp.finish(waiting)
        self.assertTrue(heard["happened"])
        world.player("Alice").send(system_chat("x" * 20000) + frame(SYSTEM_CHAT, b"\xff\xff"))

        def lines():
            chat = mcp.call("bot_observe", bot_id=bot)["chat"]
            return chat if chat["unreadable"] == 1 else None
        chat = eventually(lines, "the last chat packet")
        texts = [line["text"] for line in chat["lines"]]
        self.assertIn(hostile, texts)
        long = next(line for line in chat["lines"] if line["text"].startswith("xxx"))
        self.assertTrue(long["text_truncated"])
        self.assertLess(len(long["text"]), 20000)
        world.player("Alice").send(b"".join(system_chat(f"line {i}") for i in range(100)))
        chat = eventually(
            lambda: (lambda c: c if c["lines"][-1]["text"] == "line 99" else None)(
                mcp.call("bot_observe", bot_id=bot)["chat"]), "a hundred lines")
        self.assertLessEqual(len(chat["lines"]), 32)
        self.assertGreater(chat["dropped"], 60)
        self.assert_clean_end(mcp, world, mcp.end)

    def test_particles_say_where_they_come_from(self):
        world, mcp = self.world(), self.mcp()
        bot = self.spawn(mcp, world, "Alice")
        alice = world.player("Alice")
        alice.send(frame(PARTICLES, b"\x00\x00" + struct.pack(">dddffffi", 13.5, 65, 8.5, 0, 0, 0, 0, 8) + varint(HEART)))

        def kinds():
            seen = mcp.call("bot_query_particles", bot_id=bot)["particles"]
            return {one["kind"]: one["source"] for one in seen}
        self.assertEqual(eventually(kinds, "the server's particles"), {"heart": "server"})
        # The server never sends the flame of a torch: the client makes it up
        # from the block, and has to say so.
        alice.send(frame(BLOCK_CHANGE, packed(13, 64, 8) + varint(TORCH)))
        seen = eventually(lambda: (lambda k: k if "flame" in k else None)(kinds()), "the flame of the torch")
        self.assertEqual(seen["flame"], "derived")

    def test_harm_death_and_a_kick_reach_the_caller(self):
        world, mcp = self.world(), self.mcp()
        bot, other = (self.spawn(mcp, world, user) for user in ("Alice", "Bob"))
        alice = world.player("Alice")
        nothing = mcp.call("bot_wait_event", bot_id=bot, event="any", timeout_ms=100)
        self.assertFalse(nothing["happened"])
        waiting = mcp.start("bot_wait_event", bot_id=bot, event="damage")
        alice.send(health(12.0))
        hurt = mcp.finish(waiting)
        self.assertEqual((hurt["event"], hurt["detail"]["health_before"], hurt["detail"]["health"]), ("damage", 20, 12))

        digging = mcp.start("bot_dig", bot_id=bot, x=16, y=63, z=8)
        eventually(lambda: mcp.call("bot_observe", bot_id=bot)["action"] == "dig", "the dig")
        alice.send(health(0.0))
        with self.assertRaises(ToolFailed) as caught:
            mcp.finish(digging)
        self.assertEqual(caught.exception.code, "died")
        self.assertTrue(mcp.call("bot_wait_event", bot_id=bot, event="death")["happened"], "a late caller still hears")
        self.refused("bot_dead", mcp, "bot_dig", bot_id=bot, x=13, y=63, z=8)
        eventually(lambda: alice.respawns > 0, "the respawn request")
        alice.send(health(20.0))
        eventually(lambda: mcp.call("bot_observe", bot_id=bot)["alive"], "a new life")

        waiting = [mcp.start("bot_wait_event", bot_id=bot, event="disconnect", timeout_ms=10000),
                   mcp.start("bot_dig", bot_id=bot, x=16, y=63, z=8)]
        eventually(lambda: mcp.call("bot_observe", bot_id=bot)["action"] == "dig", "the second dig")
        alice.send(frame(KICK, nbt_text("Kicked for testing")))
        left = mcp.finish(waiting[0])
        self.assertEqual((left["happened"], left["event"]), (True, "disconnect"))
        with self.assertRaises(ToolFailed) as caught:
            mcp.finish(waiting[1])
        self.assertEqual(caught.exception.code, "bot_ended")
        self.assertIn("disconnected", eventually(
            lambda: self.refused("bot_ended", mcp, "bot_observe", bot_id=bot), "the end").message)
        self.assertTrue(mcp.call("bot_observe", bot_id=other)["alive"], "the other bot flies on")
        self.assertNotEqual(self.spawn(mcp, world, "Alice"), bot, "the name and the place are free again")
        self.assert_clean_end(mcp, world, mcp.end)

    def test_a_picture_shows_the_loaded_world_the_right_way_round(self):
        world, mcp = self.world(), self.mcp()
        bot = self.spawn(mcp, world, "Alice")
        call = mcp.start("bot_render_view", bot_id=bot, yaw=0, pitch=30, width=320, height=180)
        result = mcp.finish(call, raw=True)
        image = next(part for part in result["content"] if part["type"] == "image")
        self.assertEqual(image["mimeType"], "image/png")
        rows = pixels_of(base64.b64decode(image["data"], validate=True))
        self.assertEqual((len(rows), len(rows[0])), (180, 320))
        view = result["structuredContent"]["result"]
        self.assertNotIn(image["data"], str(result["structuredContent"]))
        colour = {entry["block"]: entry["colour"] for entry in view["blocks"]}
        self.assertEqual(set(colour), {"dirt", "stone"})

        def at(x, y):
            return "#%02x%02x%02x" % rows[y][x]
        # Looking south, east is on the left: stone there, dirt on the right.
        self.assertEqual((at(2, 120), at(317, 120)), (colour["stone"], colour["dirt"]))
        # Looking west there is only dirt, and straight up there is nothing.
        west = mcp.call("bot_render_view", bot_id=bot, yaw=90, pitch=60)
        self.assertEqual([entry["block"] for entry in west["blocks"]], ["dirt"])
        up = mcp.call("bot_render_view", bot_id=bot, pitch=-90, width=16, height=16)
        self.assertEqual((up["blocks"], up["background_pixels"]), ([], 256))
        self.assertIn("unknown", up["light"])


class Transports(McpBotTest):
    def test_sse_bots_live_as_long_as_their_client(self):
        world = self.world()
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        proc = subprocess.Popen(
            [BLOODCRAFT, "mcp", "--transport", "sse", "--port", str(port), "--max-bots", "1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(lambda: (proc.kill(), proc.communicate()) if proc.returncode is None else None)
        self.assertIn(f"127.0.0.1:{port}/sse", proc.stderr.readline())
        for round_number in (1, 2):
            client = SseClient(port)
            status, _ = client.post({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "bot_spawn", "arguments": {
                    "host": "127.0.0.1", "port": world.port, "username": "Alice"}},
            })
            self.assertEqual(status, 202)
            result = client.next_event()["result"]
            self.assertFalse(result["isError"], result)
            self.assertEqual(result["structuredContent"]["result"]["bot_id"], round_number)
            if round_number == 1:
                client.close()
                self.assertTrue(world.players[0].closed.wait(5.0), "the bot outlived its client")
            else:
                proc.send_signal(signal.SIGTERM)
                out, err = proc.communicate(timeout=10)
                self.assertEqual((proc.returncode, out, err), (0, "", ""))
                self.assertTrue(world.players[1].closed.wait(2.0))
                client.close()

    def test_a_refused_command_line_leaves_stdout_alone(self):
        with socket.create_server(("127.0.0.1", 0)) as taken:
            port = str(taken.getsockname()[1])
            for flags, code, why in (
                (["--transport", "carrier-pigeon"], 2, "stdio or sse"),
                (["--max-bots", "17"], 2, "--max-bots"),
                (["--transport", "sse", "--port", port], 1, "cannot listen"),
            ):
                with self.subTest(flags=flags):
                    done = subprocess.run(
                        [BLOODCRAFT, "mcp", *flags], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
                    self.assertEqual((done.returncode, done.stdout), (code, ""))
                    self.assertIn(why, done.stderr)


if __name__ == "__main__":
    unittest.main()

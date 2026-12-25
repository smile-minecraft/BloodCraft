"""Plays on a real server through `bloodcraft mcp`, as an MCP client would.

Two bots join an offline-mode server over one stdio MCP connection. The first
one looks around, walks to a tree, fells some of it with bare hands, crafts a
table, places it, opens it, hits the second bot, chats, and is handed to the
policy and back. While it is busy the second one keeps answering. Every step
checks what the server confirmed, not that the call returned.

It needs no operator rights: the bots gather what they use. It does change the
world (a few logs, one table), so it refuses to start without
--allow-world-changes, and it is not part of `make verify`.

    python3 tests/mcp-live/probe_mcp.py --allow-world-changes [--host H] [--port P]

Exit code 0 when every step passed, 1 when one failed, 2 for a refused command
line. The names of the bots are random, so runs do not collide.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import uuid
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "mcp-e2e"))

from mcp_client import McpProcess, ToolFailed

LOGS_WANTED = 2
TRUNKS_TRIED = 4
# How far above its feet a bot looks for the lowest log of a trunk.
LOG_REACH = 4
# Boxes scanned for a tree. A bot reads its mail once a tick, so the scan sends
# a dozen questions at a time instead of waiting a tick for each.
SCAN = 16
SCAN_RINGS = 5
SCAN_AT_ONCE = 12
SCAN_HEIGHT = 28
# One walk is at most this many cells: a client that has the map plans the way
# itself and leaves the bot short searches.
LEG = 24
# What a body walks through.
PLANTS = {"short_grass", "tall_grass", "leaf_litter", "pink_petals", "wildflowers", "dandelion", "poppy", "fern", "bush"}


class StepFailed(Exception):
    pass


def check(condition, what):
    if not condition:
        raise StepFailed(what)


class Probe:
    def __init__(self, mcp, host, port):
        self.mcp, self.host, self.port = mcp, host, port
        self.steps = []
        self.names = ["Mcp" + uuid.uuid4().hex[:8] for _ in range(2)]
        self.bots = []
        self.trail = []

    def step(self, name, body):
        """Runs one step. A failed one is reported and ends the run, because the
        next ones build on it."""
        began = time.monotonic()
        try:
            detail, ok = body(), True
        except (StepFailed, ToolFailed) as failure:
            detail, ok = str(failure), False
        took = time.monotonic() - began
        self.steps.append({"name": name, "ok": ok, "seconds": round(took, 2), "detail": detail})
        print(f"  {name:<12}{'ok' if ok else 'FAILED':<8}{took:6.2f} s  {detail}", flush=True)
        return ok

    def call(self, tool, bot=0, **arguments):
        return self.mcp.call(tool, bot_id=self.bots[bot], **arguments)

    def feet(self, bot=0):
        at = self.call("bot_observe", bot)["position"]
        return at["x"], at["y"], at["z"]

    def cell(self, bot=0):
        return tuple(int(v // 1) for v in self.feet(bot))

    def blocks(self, low, high):
        """Every block that is not air in a box, as {(x, y, z): name}. An answer
        that was cut short is asked again in two halves."""
        seen = self.call("bot_query_blocks", **{"from": dict(zip("xyz", low)), "to": dict(zip("xyz", high))})
        if seen["truncated"]:
            middle = (low[1] + high[1]) // 2
            return {**self.blocks(low, (high[0], middle, high[2])), **self.blocks((low[0], middle + 1, low[2]), high)}
        names = [entry["block"] for entry in seen["palette"]]
        return {(x, y, z): names[i] for x, y, z, i in seen["blocks"]}

    def carried(self, suffix):
        return sum(slot["count"] for slot in self.call("bot_inventory")["slots"] if slot["item"].endswith(suffix))

    # ── the steps ───────────────────────────────────────────────────────────

    def join(self):
        calls = [self.mcp.start("bot_spawn", host=self.host, port=self.port, username=name) for name in self.names]
        self.bots = [self.mcp.finish(call)["bot_id"] for call in calls]
        seen = [self.call("bot_observe", bot) for bot in (0, 1)]
        check(all(s["in_play"] and s["alive"] for s in seen), f"not in play: {seen}")
        # The world around arrives over the next second or so.
        loaded, before, deadline = seen[0]["loaded_chunks"], 0, time.monotonic() + 10
        while loaded != before and time.monotonic() < deadline:
            time.sleep(0.5)
            before, loaded = loaded, self.call("bot_observe")["loaded_chunks"]
        return f"{', '.join(self.names)} at {self.cell()}, health {seen[0]['health']}, {loaded} chunks loaded"

    def look(self):
        x, y, z = self.cell()
        box = self.blocks((x - 4, y - 3, z - 4), (x + 4, y + 3, z + 4))
        check(box, "nothing but air around the bot")
        picture = self.mcp.finish(self.mcp.start("bot_render_view", bot_id=self.bots[0], pitch=30), raw=True)
        png = base64.b64decode(next(p["data"] for p in picture["content"] if p["type"] == "image"))
        check(png.startswith(b"\x89PNG"), "the picture is no PNG")
        return f"{len(box)} blocks nearby, a picture of {len(png)} bytes"

    def scan(self, boxes):
        found = {}
        for at in range(0, len(boxes), SCAN_AT_ONCE):
            calls = [self.mcp.start("bot_query_blocks", bot_id=self.bots[0], **{
                "from": dict(zip("xyz", low)), "to": dict(x=low[0] + SCAN - 1, y=low[1] + 3, z=low[2] + SCAN - 1),
            }) for low in boxes[at:at + SCAN_AT_ONCE]]
            for call in calls:
                seen = self.mcp.finish(call)
                names = [entry["block"] for entry in seen["palette"]]
                found.update({(x, y, z): names[i] for x, y, z, i in seen["blocks"]})
        return found

    def route(self):
        """The shortest way to a trunk: the lowest log of it and the cells to walk.
        It floods the scanned ground from the bot outwards, a step up or a drop
        of up to three at a time, and scans further out while it finds none."""
        x, y, z = self.cell()
        found = {}

        def free(cell):
            return found.get(cell) is None or found[cell] in PLANTS

        def stand(cell):
            below = found.get((cell[0], cell[1] - 1, cell[2]))
            return (below is not None and below not in PLANTS and below not in ("water", "lava")
                    and free(cell) and free((cell[0], cell[1] + 1, cell[2])))
        for ring in range(SCAN_RINGS):
            tiles = [(i, k) for i in range(-ring - 1, ring + 1) for k in range(-ring - 1, ring + 1)
                     if ring in (i, k) or -ring - 1 in (i, k)]
            found.update(self.scan([(x + i * SCAN, y + up, z + k * SCAN) for i, k in tiles
                                    for up in range(-SCAN_HEIGHT, SCAN_HEIGHT, 4)]))
            came, line = {(x, y, z): None}, deque([(x, y, z)])
            while line:
                here = line.popleft()
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    side = (here[0] + dx, here[1], here[2] + dz)
                    # A trunk counts from its lowest log, which hangs in the
                    # air where somebody else has felled the rest of the tree.
                    # Only pick logs visible from `here` (not wrapped in leaves).
                    low = next((up for up in range(LOG_REACH) if not free((side[0], side[1] + up, side[2]))), 0)
                    foot = next((down for down in range(0, -4, -1) if stand((side[0], side[1] + down, side[2]))), 0)
                    if (all(found.get((side[0], side[1] + low + up, side[2]), "").endswith("_log") for up in range(LOGS_WANTED))
                            and all(free((here[0], here[1] + low + up, here[2])) for up in range(LOGS_WANTED))):
                        self.foot = (side[0], side[1] + foot, side[2])
                        side = (side[0], side[1] + low, side[2])
                        way = [here]
                        while came[way[-1]]:
                            way.append(came[way[-1]])
                        return side, way[::-1]
                    for climb in (1, 0, -1, -2, -3):
                        there = (side[0], side[1] + climb, side[2])
                        # Room to jump here, or to fall over there.
                        clear = (free((here[0], here[1] + 2, here[2])) if climb > 0
                                 else all(free((side[0], here[1] + up, side[2])) for up in range(climb, 2)))
                        if there not in came and stand(there) and clear:
                            came[there] = here
                            line.append(there)
        raise StepFailed(f"no trunk to walk to within {SCAN * SCAN_RINGS} blocks")

    def walk(self):
        self.log, way = self.route()
        ticks = corrections = 0
        stops = way[LEG::LEG] + way[-1:]
        for stop in stops:
            moved = self.call("bot_move_to", x=stop[0] + 0.5, y=stop[1], z=stop[2] + 0.5)
            ticks += moved["ticks"]
            corrections += moved["server_corrections"]
            self.trail.append(stop)
        return f"{len(way)} cells to a {self.blocks(self.log, self.log)[self.log]} in {ticks} ticks, {corrections} corrections"

    def dig(self):
        """Fells trunks while the other bot goes on answering, until the logs are
        in the bag. Drops roll downhill and other players pick them up, so one
        trunk may not be enough."""
        self.answers, self.slowest, dug = 0, 0.0, []
        for trunk in range(TRUNKS_TRIED):
            if trunk:
                self.walk()
            for up in range(LOGS_WANTED):
                x, y, z = self.log
                dug.append(self.fell((x, y + up, z)))
            # The logs fall to the foot of the trunk.
            x, y, z = self.foot
            self.call("bot_move_to", x=x + 0.5, y=y, z=z + 0.5)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if self.carried("_log") >= LOGS_WANTED:
                    return (f"{', '.join(dug)}; meanwhile the other bot answered {self.answers} times, "
                            f"{self.slowest * 1000:.0f} ms at worst")
                time.sleep(0.1)
        raise StepFailed(f"felled {len(dug)} logs and picked up {self.carried('_log')}")

    def fell(self, cell):
        call = self.mcp.start("bot_dig", bot_id=self.bots[0], **dict(zip("xyz", cell)))
        while not call[1].done():
            began = time.monotonic()
            check(self.call("bot_observe", 1)["alive"], "the second bot is gone")
            self.slowest = max(self.slowest, time.monotonic() - began)
            self.answers += 1
            time.sleep(0.05)
        broken = self.mcp.finish(call)["broken"]
        check(cell not in self.blocks(cell, cell), "the log still stands")
        return broken

    def craft(self):
        log = next(s["item"] for s in self.call("bot_inventory")["slots"] if s["item"].endswith("_log"))
        planks = log.replace("_log", "_planks")
        self.call("bot_craft", item=planks, count=4 * LOGS_WANTED)
        self.call("bot_craft", item="crafting_table", count=1)
        check(self.carried("crafting_table") == 1, "there is no table in the inventory")
        return f"{log} -> {planks} -> crafting_table, {self.carried('_planks')} planks left"

    def place(self):
        x, y, z = self.cell()
        solid = self.blocks((x - 2, y - 1, z - 2), (x + 2, y + 1, z + 2))
        why = "no free ground next to the bot"
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1), (2, 0), (-2, 0), (0, 2), (0, -2)):
            ground, cell = (x + dx, y - 1, z + dz), (x + dx, y, z + dz)
            if solid.get(ground, "short_grass") in PLANTS or solid.get(cell, "short_grass") not in PLANTS:
                continue
            try:
                put = self.call("bot_place", item="crafting_table", face="up", **dict(zip("xyz", ground)))
            except ToolFailed as failure:
                why = str(failure)
                continue
            check(self.blocks(cell, cell).get(cell) == "crafting_table", "the table does not stand there")
            self.table = cell
            return f"{put['placed']} at {cell}"
        raise StepFailed(why)

    def open(self):
        opened = self.call("bot_interact", **dict(zip("xyz", self.table)))
        check(opened["effect"] == "window_opened", f"nothing opened: {opened}")
        return f"the table opened with {opened['window']['slots']} slots"

    def attack(self):
        x, y, z = self.cell()
        for stop in self.trail + [(x, y, z)]:
            self.call("bot_move_to", 1, x=stop[0] + 0.5, y=stop[1], z=stop[2] + 0.5)
        near = self.call("bot_query_entities", radius=8)["entities"]
        other = next((e for e in near if e["type"] == "player"), None)
        check(other, f"the second bot is not in sight: {near}")
        hurt = self.mcp.start("bot_wait_event", bot_id=self.bots[1], event="damage", timeout_ms=8000)
        hit = self.call("bot_attack", entity_id=other["entity_id"])
        felt = self.mcp.finish(hurt)
        check(felt["happened"], f"the second bot felt nothing: {hit}")
        return f"hit {other['type']} {other['entity_id']}; it went from {felt['detail']['health_before']} to {felt['detail']['health']}"

    def chat(self):
        words = "hello from " + self.names[0]
        heard = self.mcp.start("bot_wait_event", bot_id=self.bots[1], event="chat", timeout_ms=5000)
        said = self.call("bot_chat", message=words)
        check(said["confirmed"], f"not confirmed: {said}")
        deadline = time.monotonic() + 3
        while True:
            lines = self.call("bot_observe", 1)["chat"]["lines"]
            line = next((l for l in lines if l["text"] == words), None)
            if line:
                break
            check(time.monotonic() < deadline, f"the second bot did not hear it: {lines}")
        check(self.mcp.finish(heard)["happened"], "no chat event")
        return f"confirmed, and heard by the other bot as {line['kind']} chat from {line['sender']}"

    def hand_over(self):
        taken = self.call("bot_set_policy_mode", mode="policy")
        check(not taken["tool_actions_allowed"], f"still allowed: {taken}")
        try:
            self.call("bot_look_at", x=0, y=64, z=0)
            raise StepFailed("an action went through while the policy had control")
        except ToolFailed as failure:
            check(failure.code == "policy_in_control", str(failure))
        self.call("bot_set_policy_mode", mode="manual")
        x, y, z = self.feet()
        self.call("bot_look_at", x=x + 5, y=y, z=z)
        return f"refused while handed over, back afterwards; model connected: {taken['model_connected']}"

    def leave(self):
        for bot in (0, 1):
            check(self.call("bot_disconnect", bot, reason="done")["disconnected"], "still connected")
        code, err = self.mcp.end()
        check((code, err, self.mcp.stray) == (0, "", []), f"exit {code}, stderr {err!r}, stray {self.mcp.stray}")
        return "both bots left, the process ended with 0"


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--allow-world-changes", action="store_true", help="required: a run fells a tree and leaves a table")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=25565)
    parser.add_argument("--out", help="also write the steps to this file as JSON")
    args = parser.parse_args()
    if not args.allow_world_changes:
        parser.error("this changes the world of the server; pass --allow-world-changes to agree")

    mcp = McpProcess(patience=75.0)
    try:
        mcp.handshake()
        probe = Probe(mcp, args.host, args.port)
        began = time.monotonic()
        plan = [
            ("join", probe.join), ("look", probe.look), ("walk", probe.walk), ("dig", probe.dig),
            ("craft", probe.craft), ("place", probe.place), ("interact", probe.open), ("attack", probe.attack),
            ("chat", probe.chat), ("hand over", probe.hand_over), ("leave", probe.leave),
        ]
        ok = all(probe.step(name, body) for name, body in plan)
    finally:
        mcp.kill()
    done = {"ok": ok, "seconds": round(time.monotonic() - began, 1), "steps": probe.steps}
    print(f"{'every step passed' if ok else 'FAILED'} in {done['seconds']} s")
    if args.out:
        with open(args.out, "w") as out:
            json.dump(done, out, indent=2)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

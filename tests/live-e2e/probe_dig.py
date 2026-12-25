"""Live dig-time probe from a client that controls the STOP tick itself.

Why this probe still exists
---------------------------
`probe_live_dig.py` measures the dig through `bloodcraft`, which stops on its own
accumulated progress — the tick a real client picks. This probe speaks the
protocol directly, so it can send a STOP at an arbitrary tick and bisect the
smallest one the server accepts. That is the only question the bot cannot ask.

What the answer means
---------------------
The server does not treat an early STOP as an abort: it keeps its own progress
and completes the dig on its own tick. So the bisected minimum is **not** a
server-side threshold for the formula; it only tells you how early a STOP can
arrive without being ignored, which is why `probe_live_dig.py` reports the break
tick next to a `--stop-after 1` control instead of a bisected minimum.

Safety
------
The site is read before it is written and the probe aborts if a single cell it
needs is occupied; blocks go in with `setblock ... keep`, which cannot replace a
block that is already there; nothing is killed; cleanup puts the checked volume
back to air and reports a failure with a non-zero exit. Pass
``--allow-world-changes``; without it nothing is sent.
"""
import argparse
import json
import re
import sys

import mcproto as M
import liveharness as H

TICK_S = 0.05                  # one server tick at 20 TPS
FACE = 1                       # the face index the action packets carry (up)

SCENARIOS = [
    ("hand_stone", None, "minecraft:stone", 200),
    ("wood_pickaxe_stone", "minecraft:wooden_pickaxe", "minecraft:stone", 60),
    ("stone_pickaxe_stone", "minecraft:stone_pickaxe", "minecraft:stone", 50),
    ("iron_pickaxe_stone", "minecraft:iron_pickaxe", "minecraft:stone", 40),
    ("diamond_pickaxe_stone", "minecraft:diamond_pickaxe", "minecraft:stone", 40),
    ("hand_dirt", None, "minecraft:dirt", 40),
    ("hand_oak_log", None, "minecraft:oak_log", 140),
]


class Spot:
    """Issues fresh target cells from the arena floor, each used once."""

    def __init__(self, points):
        self.points = list(points)
        self.taken = 0

    def next(self):
        if self.taken >= len(self.points):
            raise H.ProbeError("ran out of fresh probe positions in the arena")
        point = self.points[self.taken]
        self.taken += 1
        return point


def gametime(rcon):
    out = rcon.call("time query gametime")
    match = re.search(r"(\d+)", out)
    if not match:
        raise H.ProbeError(f"gametime unreadable: {out!r}")
    return int(match.group(1))


def pace_ticks(conn, n):
    """Advances exactly n server ticks of wall time (20 TPS) while reading."""
    for _ in range(n):
        conn.pump(TICK_S)


def prepare(rcon, site, user):
    conn = H.new_conn(user)
    rcon.write(H.teleport_command(user, *site.centre()))
    conn.pump(1.0)
    return conn


def equip(rcon, conn, user, item):
    """Puts the tool in hand and waits for the SET_SLOT packet to arrive.

    ``give`` fills the first empty hotbar slot and the server then sends
    SET_SLOT; digging before that packet has been consumed measured the bare
    hand for every tool.
    """
    rcon.write(H.clear_inventory_command(user))
    if item:
        rcon.write(H.give_command(user, item, 1))
    conn.pump(0.7)


def probe_once(rcon, conn, spot, n_ticks, block):
    """START, wait n server ticks, STOP; True when the block was removed."""
    pos = spot.next()
    tx, ty, tz = pos
    rcon.place_block(tx, ty, tz, block)
    conn.pump(0.4)
    # The placement packet proves the coordinate holds the block before the dig
    # starts; without it a failed placement reads as an instant break.
    placed = any(p == pos and s != 0 for p, s in conn.block_changes)
    conn.block_changes.clear()
    if not placed:
        raise H.ProbeError(f"the block did not land at {pos}; the arena was not empty")
    conn.dig(tx, ty, tz, M.DIG_STATUS_START, FACE)
    pace_ticks(conn, n_ticks)
    conn.dig(tx, ty, tz, M.DIG_STATUS_STOP, FACE)
    conn.pump(0.15)
    broke = any(p == pos and s == 0 for p, s in conn.block_changes)
    rcon.restore_cell(tx, ty, tz)
    conn.pump(0.15)
    return broke


def min_break_ticks(rcon, conn, spot, block, hi=200):
    if not probe_once(rcon, conn, spot, hi, block):
        return None
    lo = 1
    while lo < hi:
        mid = (lo + hi) // 2
        if probe_once(rcon, conn, spot, mid, block):
            hi = mid
        else:
            lo = mid + 1
    return lo


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-world-changes", action="store_true",
                    help="required: this probe places blocks and teleports a bot")
    ap.add_argument("--site", default="300,80,300", help="arena centre x,y,z")
    ap.add_argument("--json-out", default="")
    ap.add_argument("--scenario", default="",
                    help="run only this scenario (one per process; a later "
                         "scenario in the same process inherits dig state that "
                         "makes it misreport)")
    args = ap.parse_args(argv[1:])

    H.require_world_changes(args.allow_world_changes, argv)

    rcon = H.open_rcon(argv)
    cleanup = H.Cleanup(rcon)
    exit_code = 0
    try:
        cx, cy, cz = (int(v) for v in args.site.split(","))
        reader = rcon.bot_name("read")
        site = H.Site(rcon, x1=cx - 3, y1=cy, z1=cz - 3,
                      x2=cx + 3, y2=cy + 4, z2=cz + 3)
        states = H.read_blocks(rcon, site.points(), user=reader)
        site.verify_empty(states)
        # Registered first, so a build that fails half way is still undone.
        cleanup.add_restore(site.corners(), "arena back to air")
        site.build()
        cleanup.add(H.clear_inventory_command(reader), "the reading bot's inventory")

        scenarios = SCENARIOS
        if args.scenario:
            scenarios = [row for row in scenarios if row[0] == args.scenario]
            if not scenarios:
                print(json.dumps({"error": f"unknown scenario {args.scenario}"}))
                return 2

        out = {"server": rcon.call("version").strip()[:120], "scenarios": []}
        spot = Spot(site.target_points())
        # One fresh session per scenario. Reusing the session let the previous
        # scenario's inventory and dig state leak into the next one, which made
        # every tool scenario after the first report "never breaks".
        for index, (name, item, block, hi) in enumerate(scenarios):
            user = rcon.bot_name(f"d{index:02d}")
            # A fresh throwaway identity: the name has no playerdata yet, so the
            # gamemode set here is created and dies with the session.
            rcon.write(f"gamemode survival {user}")
            cleanup.add(H.clear_inventory_command(user), f"{user} inventory")
            conn = prepare(rcon, site, user)
            try:
                if "bot" not in out:
                    out["bot"] = {"entity": conn.entity_id,
                                  "pos": [round(conn.x, 2), conn.y, round(conn.z, 2)],
                                  "game_mode": conn.game_mode}
                equip(rcon, conn, user, item)
                ticks = min_break_ticks(rcon, conn, spot, block, hi)
                row = {"scenario": name, "item": item or "hand", "block": block,
                       "server_ticks": ticks}
                out["scenarios"].append(row)
                print(json.dumps(row), flush=True)
            finally:
                conn.close()

        text = json.dumps(out, indent=1)
        if args.json_out:
            with open(args.json_out, "w", encoding="utf-8") as handle:
                handle.write(text)
        print(text)
    finally:
        failures = cleanup.run()
        if failures:
            for command, note, why in failures:
                print(f"cleanup failed: {note or command} -> {why}", file=sys.stderr)
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())

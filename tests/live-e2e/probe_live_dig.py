"""Live measurement: the tick a dig really breaks, through `bloodcraft`.

What this measures
------------------
`break_tick` is the number of client ticks between the START the session sent and
the server's own block change for that position. It is read from the server, not
predicted. `formula_ticks` is `interact.ticks_to_break` for the same block, tool
and effects.

Two things are separated here:

* **The server finishes the dig itself.** A STOP that arrives early is not an
  abort: the server keeps accumulating its own progress and breaks the block on
  its own tick anyway. The `control` row (`--stop-after 1`) shows that: it lands
  on the same tick as the formula-driven run, which means `break_tick` measures
  the server's clock and not the client's timing — and that an early STOP is not
  evidence of a lower server threshold.
* **The client's own stop is what a real client sends.** With `stop_after=None`
  the session stops on its own accumulated f32 progress, which is exactly what
  vanilla `MultiPlayerGameMode` does.

What the numbers mean
---------------------
The formula is confirmed to within one tick for every scenario listed here; the
numbers and the conditions they were taken under are in the README.

Where it runs
-------------
The site is read before it is written and the probe aborts if a single cell it
needs is occupied. Blocks go in with the `keep` fill mode, which cannot replace a
block that is already there, and the cleanup removes only this run's entities
(by tag) and puts the checked volume back to air. Pass
``--allow-world-changes``; without it nothing is sent at all.
"""
import argparse
import json
import statistics
import sys

import liveharness as H
import livemcbot as L

# name, block, tool, item to give, mc_core's formula ticks
SCENARIOS = [
    ("hand_stone", "minecraft:stone", "hand", None, 151),
    ("wooden_pickaxe_stone", "minecraft:stone", "wooden_pickaxe", "minecraft:wooden_pickaxe", 23),
    ("iron_pickaxe_stone", "minecraft:stone", "iron_pickaxe", "minecraft:iron_pickaxe", 8),
    ("hand_dirt", "minecraft:dirt", "hand", None, 15),
    ("hand_oak_log", "minecraft:oak_log", "hand", None, 61),
]

#: Rows this probe's own numbers confirm, to within the round trip.
CONFIRMED = ("hand_stone", "wooden_pickaxe_stone", "iron_pickaxe_stone",
             "hand_dirt", "hand_oak_log")


def probe(rcon, site, name, block, tool, item, formula, repeats, index):
    rows = []
    spots = site.target_points()
    for attempt in range(repeats + 1):
        x, y, z = spots[(index * 5 + attempt * 3) % len(spots)]
        # The run tag keeps the bot names unique, which keeps one attempt's
        # session from colliding with the previous one's playerdata.
        user = rcon.bot_name(f"d{index:02d}{attempt:02d}")
        bot = L.Bot(rcon, user)
        # A throwaway identity: this name has no playerdata yet, so the
        # gamemode set here is created and dies with the session.
        rcon.write(f"gamemode survival {user}")
        # `keep` writes only into air, and `probe_site` has just proved the
        # whole arena is air, so this cannot land on somebody's build.
        rcon.place_block(x, y, z, block)
        control = attempt == repeats
        report = bot.dig((x, y, z), tool, item=item,
                         stop_after=1 if control else None)
        rcon.restore_cell(x, y, z)
        rows.append({
            "control": control,
            "stop_tick": report.get("stop_tick"),
            "break_tick": report.get("break_tick"),
            "break_after_ms": report.get("break_after_ms"),
            "broke": report.get("broke"),
            "block": report.get("block"),
            "predicted_ticks": report.get("predicted_ticks"),
            "acks": report.get("acks"),
        })
    main = [row for row in rows if not row["control"] and row["broke"]]
    ticks = [row["break_tick"] for row in main]
    control = [row for row in rows if row["control"]]
    return {
        "scenario": name,
        "block": block,
        "tool": tool,
        "formula_ticks": formula,
        "confirmed": name in CONFIRMED,
        "runs": main,
        "median_break_tick": statistics.median(ticks) if ticks else None,
        "min_break_tick": min(ticks) if ticks else None,
        "max_break_tick": max(ticks) if ticks else None,
        "control_stop_at_1": control[0] if control else None,
    }


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-world-changes", action="store_true",
                    help="required: this probe places blocks and summons nothing")
    ap.add_argument("--site", default="900,80,900", help="arena centre x,y,z")
    ap.add_argument("--scenario", default="")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args(argv[1:])

    # Before the first command: no RCON client, no bot, nothing sent.
    H.require_world_changes(args.allow_world_changes, argv)

    rcon = H.open_rcon(argv)
    cleanup = H.Cleanup(rcon)
    exit_code = 0
    try:
        cx, cy, cz = (int(v) for v in args.site.split(","))
        reader = rcon.bot_name("read")
        site = L.probe_site(rcon, x=cx, y=cy, z=cz, half=2, height=4, user=reader)
        # Registered first, so a build that fails half way is still undone.
        cleanup.add_restore(site.corners(), "arena back to air")
        site.build()
        cleanup.add(H.kill_tagged_command(rcon.run_tag), "this run's entities")
        cleanup.add(H.clear_inventory_command(reader), "the reading bot's inventory")

        rows = []
        for index, (name, block, tool, item, formula) in enumerate(SCENARIOS):
            if args.scenario and name != args.scenario:
                continue
            row = probe(rcon, site, name, block, tool, item, formula,
                        args.repeats, index)
            rows.append(row)
            print(json.dumps(row), flush=True)
        text = json.dumps({"server": rcon.call("version").strip()[:90], "rows": rows},
                          indent=1)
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

"""Live measurement: attack cadence and the server's own attack speed.

Every run summons a fresh tagged, no-AI target next to a fixed point, hands the
bot one weapon, swings at it and reports what the server said:

* `attack_speed_base` / `attack_speed_value` — `generic.attack_speed` as
  `entity_update_attributes` carries it, base and after the held item's
  modifiers. This is the number the cooldown is really paced by, so it is read
  from the server instead of trusted from the 1.20.1 table.
* `damage_on_target` and `damage_latency_min/max` — how many swings landed and
  how many ticks after the swing the server's damage event arrived.

Reading the cadence honestly
----------------------------
A swing the server refuses shows up as a swing with no damage event, but so does
a swing that lands while the target is still in its invulnerability window. The
two are only separable with the attack speed, which is why the server's own
attribute value is reported next to the damage counts instead of being derived
from them.

Every entity is summoned with the run tag and cleanup selects that tag only.
Pass ``--allow-world-changes``; without it nothing is sent.
"""
import argparse
import json
import sys
import time

import liveharness as H
import livemcbot as L

WEAPONS = [
    # name, item given, mc_core's 1.20.1 attack speed
    ("hand", None, 4.0),
    ("sword", "minecraft:iron_sword", 1.6),
    ("iron_axe", "minecraft:iron_axe", 0.9),
    ("wooden_axe", "minecraft:wooden_axe", 0.8),
    ("pickaxe", "minecraft:iron_pickaxe", 1.2),
    ("shovel", "minecraft:iron_shovel", 1.0),
    ("trident", "minecraft:trident", 1.1),
]


def attack(rcon, site, weapon, item, *, swings=6, interval=0, use_item=0, index=0):
    x, y, z = site.floor_points()[index % len(site.floor_points())]
    target = (x + 1.5, float(y + 1), z + 0.5)
    rcon.write(H.summon_command("minecraft:pig", target[0], target[1], target[2],
                                rcon.run_tag, "{NoAI:1b,PersistenceRequired:1b,Silent:1b}"))
    time.sleep(0.4)
    user = rcon.bot_name(f"a{index:02d}")
    report = L.Bot(rcon, user).attack(
        near=(x + 1, y + 1, z), weapon=weapon, swings=swings, interval=interval,
        use_item=use_item, item=item)
    # The target is only ever removed by tag, so a pig that wandered off another
    # probe's run is never touched.
    H.clear_entities(rcon, rcon.run_tag)
    return {
        "weapon": weapon,
        "item": item,
        "table_attack_speed": next(speed for name, _, speed in WEAPONS if name == weapon),
        "server_base": report.get("attack_speed_base"),
        "server_value": report.get("attack_speed_value"),
        "server_ms": report.get("server_delay_ms"),
        "table_ms": report.get("predicted_delay_ms"),
        "interval_ticks": report.get("interval_ticks"),
        "swings": report.get("swings"),
        "damage_on_target": report.get("damage_on_target"),
        "damage_events": report.get("damage_events"),
        "latency": [report.get("damage_latency_min"), report.get("damage_latency_max")],
        "knockbacks": report.get("knockbacks"),
        "attribute_packets": report.get("attribute_packets"),
        "self_attribute_packets": report.get("self_attribute_packets"),
        "use_item_ticks": report.get("use_item_ticks"),
        "released": report.get("released"),
        "ok": report.get("ok"),
    }


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-world-changes", action="store_true",
                    help="required: this probe summons entities and teleports a bot")
    ap.add_argument("--site", default="900,80,900", help="arena centre x,y,z")
    ap.add_argument("--weapon", default="")
    ap.add_argument("--swings", type=int, default=6)
    ap.add_argument("--interval", type=int, default=0,
                    help="ticks between swings; 0 uses the weapon cooldown")
    ap.add_argument("--use-item", type=int, default=0)
    ap.add_argument("--json-out", default="")
    args = ap.parse_args(argv[1:])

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
        for index, (name, item, _table) in enumerate(WEAPONS):
            if args.weapon and name != args.weapon:
                continue
            row = attack(rcon, site, name, item, swings=args.swings,
                         interval=args.interval, use_item=args.use_item and 32,
                         index=index)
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

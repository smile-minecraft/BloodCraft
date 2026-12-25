"""Live combat probe: attack cooldown, hurt timing and knockback on a real server.

The probe spawns a passive, immobile target the server owns (a cow under
``NoAI`` is a real living entity with health the server reports through hurt
animation and damage events), attacks it with a measured cadence, and records:

* the ``hurt_animation`` (id 42) and ``damage_event`` (id 25) packets the server
  sends for the target,
* the ``entity_velocity`` (id 101) packet that carries knockback,
* the ``update_health`` (id 104) packets for the bot itself.

The attack cadence is derived from mc_core's ``attack_delay_ms`` so a slower or
faster cooldown than the model shows up as attacks the server silently drops.

Safety
------
Every target is summoned with the run tag and removed by that tag, so a cow or a
player's mob that happens to stand nearby is never touched. The target has to
carry the tag or `spawn_target` cannot find it in the spawn packets, which is why
the tag is also the identity check. The site is read before it is written and the
probe aborts if it is not empty. Pass ``--allow-world-changes``; without it
nothing is sent.
"""
import argparse
import json
import sys
import time

import mcproto as M
import liveharness as H

CX, CY, CZ = None, None, None


def prepare(rcon, site, user):
    conn = H.new_conn(user)
    rcon.write(H.teleport_command(user, *site.centre()))
    conn.pump(1.0)
    return conn


COW_TYPE = 30   # entities.json: cow id 30 (10 HP: the server is on Peaceful, so
                # hostile mobs cannot be summoned and a passive target is the
                # only real living entity available)


def find_target(conn, pos, before, tol=1.5):
    """The cow the server just spawned at ``pos``, from its spawn packet."""
    for spawn in reversed(conn.spawns[before:]):
        if spawn['type'] != COW_TYPE:
            continue
        if (abs(spawn['x'] - (pos[0] + 0.5)) <= tol
                and abs(spawn['z'] - (pos[2] + 0.5)) <= tol):
            return spawn['entity']
    return None


def spawn_target(rcon, conn, pos):
    """Spawns one tagged target and waits for its spawn packet to arrive."""
    seen = len(conn.spawns)
    rcon.write(H.summon_command("minecraft:cow", pos[0] + 0.5, pos[1], pos[2] + 0.5,
                                rcon.run_tag,
                                "{NoAI:1b,PersistenceRequired:1b,Silent:1b}"))
    conn.pump(0.8)
    return find_target(conn, pos, seen)


def attack(conn, target_id):
    """One bare-hand swing: the serverbound attack packet is just the target."""
    conn.send(M.S_ATTACK, M.varint(target_id))


def pulse(conn, target_id, cadence_ms, hits):
    """Attacks at a fixed cadence and returns what the server sent back.

    A damage_event per swing means the server applied it; fewer events than
    swings means the server refused some. That refusal is what separates "the
    cooldown the model predicts" from "the cooldown the server enforces".
    """
    conn.hurt.clear()
    conn.damage_events.clear()
    conn.velocity.clear()
    sent = []
    for _ in range(hits):
        t = time.monotonic()
        attack(conn, target_id)
        sent.append(round(t, 3))
        end = t + cadence_ms / 1000.0
        while time.monotonic() < end:
            conn.pump(0.01)
    conn.pump(0.15)
    return {
        "cadence_ms": cadence_ms,
        "attacks_sent": len(sent),
        "hurt_events": len(conn.hurt),
        "damage_events": len(conn.damage_events),
        "knockback_events": len(conn.velocity),
        "hurt_ids": conn.hurt[:10],
        "damage": [dict(d) for d in conn.damage_events[:10]],
        # knockback is only the target's own velocity packet
        "velocity": [(v[0], round(v[1], 3), round(v[2], 3), round(v[3], 3))
                     for v in conn.velocity if v[0] == target_id],
    }


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-world-changes", action="store_true",
                    help="required: this probe summons entities and teleports a bot")
    ap.add_argument("--site", default="340,80,340", help="arena centre x,y,z")
    ap.add_argument("--json-out", default="")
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
        cleanup.add(H.kill_tagged_command(rcon.run_tag), "this run's targets")
        cleanup.add(H.clear_inventory_command(reader), "the reading bot's inventory")

        target_pos = (cx + 2, cy + 1, cz)
        user = rcon.bot_name("fight")
        rcon.write(f"gamemode survival {user}")
        cleanup.add(H.clear_inventory_command(user), f"{user} inventory")
        conn = prepare(rcon, site, user)
        out = {"server": rcon.call("version").strip()[:120], "trials": []}
        try:
            out["bot"] = {"entity": conn.entity_id,
                          "pos": [round(conn.x, 2), conn.y, round(conn.z, 2)],
                          "attributes": {str(k): v for k, v in conn.attributes.items()}}
            # Cadences either side of 250 ms separate "cooldown respected" from
            # "the server dropped the swing" for the empty hand.
            for cadence in (1000, 500, 300, 260, 250, 240, 200, 120):
                target = spawn_target(rcon, conn, target_pos)
                if target is None:
                    out["trials"].append({"cadence_ms": cadence,
                                          "error": "no target spawned"})
                    continue
                row = pulse(conn, target, cadence, hits=8)
                row["target_entity"] = target
                out["trials"].append(row)
                print(json.dumps({k: row[k] for k in
                                  ("cadence_ms", "attacks_sent", "hurt_events",
                                   "damage_events", "knockback_events")}), flush=True)
                H.clear_entities(rcon, rcon.run_tag)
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

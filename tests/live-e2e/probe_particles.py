"""Live particle probe: /particle coverage and the splash-potion world event.

Asks the server for a known number of particles of several kinds and records
what the client actually received, then spawns a splash and a lingering potion
and records the `world_event` they produce. A splash potion arrives as
`world_event` 2002 carrying the potion colour in `data` — the finding that made
`mc_core` expand 2002 into a potion cloud instead of dropping it.

Safety
------
Particles are a visual effect at coordinates this probe owns, and both potions
carry the run tag, so the cleanup removes exactly them and nothing else. The site
is read before it is written and the probe aborts if it is not empty. Pass
``--allow-world-changes``; without it nothing is sent.
"""
import argparse
import json
import sys

import liveharness as H

STIMULI = [("minecraft:flame", 1), ("minecraft:flame", 20),
           ("minecraft:smoke", 30), ("minecraft:crit", 10),
           ("minecraft:heart", 5), ("minecraft:portal", 40)]

POTIONS = ("minecraft:splash_potion", "minecraft:lingering_potion")


def clear_buffers(conn):
    conn.particles.clear()
    conn.world_events.clear()
    conn.entity_status.clear()
    conn.animations.clear()
    conn.damage_events.clear()


def stimulus_particle(rcon, conn, centre, name, count):
    clear_buffers(conn)
    command = (f"particle {name} {centre[0]} {centre[1]} {centre[2]} "
               f"0.5 0.5 0.5 0.1 {count}")
    rcon.write(command)
    conn.pump(0.8)
    return {
        "command": command,
        "requested": count,
        "level_particles": [
            {"particle_id": p["particle_id"], "amount": p["amount"],
             "x": round(p["x"], 2), "y": round(p["y"], 2), "z": round(p["z"], 2),
             "offset": [round(v, 2) for v in p["offset"]],
             "data": p["data"]}
            for p in conn.particles
        ],
        "captured_total": sum(max(1, p["amount"]) for p in conn.particles),
        "world_events": [dict(w) for w in conn.world_events],
    }


def stimulus_potion(rcon, conn, centre, kind):
    """Spawns a tagged potion; breaking it is the world_event the spec calls out.

    A summoned potion entity breaks on its own when it lands, which needs no
    client-side item handling. The server then sends `world_event` 2002 carrying
    the potion colour in `data`.
    """
    clear_buffers(conn)
    rcon.write(H.summon_command(kind, centre[0], centre[1], centre[2],
                                rcon.run_tag, f'{{Item:{{id:"{kind}",count:1}}}}'))
    conn.pump(1.5)
    return {
        "stimulus": kind,
        "world_events": [dict(w) for w in conn.world_events],
        "level_particles": [{"particle_id": p["particle_id"], "amount": p["amount"]}
                            for p in conn.particles],
    }


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-world-changes", action="store_true",
                    help="required: this probe spawns particles and potions")
    ap.add_argument("--site", default="320,80,320", help="arena centre x,y,z")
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
        cleanup.add(H.kill_tagged_command(rcon.run_tag), "this run's potions")
        cleanup.add(H.clear_inventory_command(reader), "the reading bot's inventory")

        user = rcon.bot_name("part")
        rcon.write(f"gamemode survival {user}")
        cleanup.add(H.clear_inventory_command(user), f"{user} inventory")
        conn = H.new_conn(user)
        out = {"server": rcon.call("version").strip()[:120], "stimuli": []}
        try:
            rcon.write(H.teleport_command(user, *site.centre()))
            centre = (cx + 0.5, cy + 1.5, cz + 0.5)
            conn.pump(1.0)
            out["bot"] = {"entity": conn.entity_id,
                          "pos": [round(conn.x, 2), conn.y, round(conn.z, 2)]}
            for name, count in STIMULI:
                row = stimulus_particle(rcon, conn, centre, name, count)
                row["stimulus"] = name
                out["stimuli"].append(row)
                print(json.dumps({k: row[k] for k in
                                  ("stimulus", "requested", "captured_total",
                                   "level_particles")}), flush=True)
            for kind in POTIONS:
                row = stimulus_potion(rcon, conn, centre, kind)
                out["stimuli"].append(row)
                print(json.dumps({"stimulus": row["stimulus"],
                                  "world_events": row["world_events"]}), flush=True)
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

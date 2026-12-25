"""Live measurement: particle capture through `bloodcraft particles`.

The command joins, records every particle packet for the window, expands each
into the ring buffer and clusters once a second. This script asks the server for
a known number of particles and checks that the bot captured exactly that many,
then reports the clustering cost.

Capture is exact by construction: `/particle <kind> ... <count>` makes the server
send one `world_particles` packet carrying `count`, and the expansion pushes
exactly `amount` particles (or one when `amount <= 0`). A splash potion is one
`world_event` 2002, which expands into the potion-cloud burst.

The particles are a visual effect at coordinates this probe owns, and the potion
is a tagged entity the cleanup removes by that tag. Pass
``--allow-world-changes``; without it nothing is sent.
"""
import argparse
import json
import sys
import time

import liveharness as H
import livemcbot as L

# kind name -> the number the run asks for, and the report field it lands in
KINDS = [
    ("minecraft:flame", 20, "flame"),
    ("minecraft:smoke", 30, "smoke"),
    ("minecraft:crit", 10, "crit"),
    ("minecraft:portal", 40, "portal"),
    ("minecraft:heart", 5, "heart"),
]


def run(rcon, site, *, duration_s=10, index=0):
    x, y, z = site.floor_points()[index % len(site.floor_points())]
    place = (x + 0.5, float(y + 1), z + 0.5)
    user = rcon.bot_name("p")
    args = ["particles", "--host", H.SERVER, "--port", str(H.PORT), "--user",
            user, "--duration-s", str(duration_s), "--json"]
    bot = L.Bot(rcon, user)
    import subprocess

    proc = subprocess.Popen([bot.binary] + args, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    try:
        if not bot.wait_online():
            raise H.ProbeError(f"{user} never logged in")
        rcon.write(H.teleport_command(user, *place))
        rcon.write(f"gamemode survival {user}")
        time.sleep(1.0)
        for particle, amount, _name in KINDS:
            rcon.write(f"particle {particle} {x + 0.5} {y + 1.5} {z + 0.5} "
                       f"0.5 0.5 0.5 0 {amount}")
            time.sleep(0.4)
        # A splash potion: one world_event 2002, which expands into a potion
        # cloud. It carries the run tag so the cleanup can find it.
        rcon.write(H.summon_command(
            "minecraft:splash_potion", x + 0.5, y + 1.5, z + 0.5, rcon.run_tag,
            '{Item:{id:"minecraft:splash_potion",count:1}}'))
        time.sleep(0.8)
        out, _ = proc.communicate(timeout=duration_s + 90)
    finally:
        if proc.poll() is None:
            proc.kill()
    lines = [line for line in out.strip().splitlines() if line.strip().startswith("{")]
    if not lines:
        raise H.ProbeError(f"bloodcraft printed no report: {out.strip()[-600:]}")
    return json.loads(lines[-1])


def main(argv=None):
    argv = list(sys.argv if argv is None else argv)
    ap = argparse.ArgumentParser()
    ap.add_argument("--allow-world-changes", action="store_true",
                    help="required: this probe spawns particles and a potion")
    ap.add_argument("--site", default="900,80,900", help="arena centre x,y,z")
    ap.add_argument("--duration", type=int, default=10)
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

        report = run(rcon, site, duration_s=args.duration)
        rows = [{"kind": name,
                 "requested": amount,
                 "captured": report.get(name, 0),
                 "exact": report.get(name, 0) == amount}
                for _, amount, name in KINDS]
        summary = {
            "server": rcon.call("version").strip()[:90],
            "packets": report.get("level_particles"),
            "world_events": report.get("world_events"),
            "captured_total": report.get("captured"),
            "overwritten": report.get("overwritten"),
            "world_event_ids": report.get("world_event_ids"),
            "clusters": report.get("clusters"),
            "cluster_peak": report.get("cluster_peak"),
            "cluster_passes": report.get("cluster_passes"),
            "cluster_passes_with_particles": report.get("cluster_passes_with_particles"),
            "cluster_median_us": report.get("cluster_median_us"),
            "cluster_max_us": report.get("cluster_max_us"),
            "rows": rows,
            "all_exact": all(row["exact"] for row in rows),
            "potion_splash_seen": 2002 in (report.get("world_event_ids") or []),
            "potion_cloud": report.get("effect", 0),
        }
        text = json.dumps(summary, indent=1)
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

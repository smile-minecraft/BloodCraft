"""Drive the wired `bloodcraft` live commands against a server you are allowed to modify.

Live CLI test harness: it starts the real CLI, puts the
bot where the action needs it (the server only ever learns the bot's position
from the server's own teleport, so the move happens after login) and returns the
JSON the command printed.

Two rules are enforced here rather than left to the caller:

* the bot is only ever teleported, given items and cleared **by its own name** —
  a selector would reach other players, and `liveharness.Rcon` refuses one;
* every entity a probe summons carries the run tag from `liveharness`, and the
  cleanup list only ever names that tag.

Nothing here is part of `make verify`: it needs a server to be up and it changes
the world (it places blocks and summons entities).
"""
import json
import subprocess
import time

import liveharness as H


class Bot:
    """One bot name, one binary, one run tag."""

    def __init__(self, rcon, user, *, binary=None, host=H.SERVER, port=H.PORT,
                 duration_s=40):
        self.rcon = rcon
        self.user = user
        self.binary = binary or H.bot_binary()
        self.host = host
        self.port = port
        self.duration_s = duration_s

    def wait_online(self, seconds=20.0):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self.user in self.rcon.call("list"):
                return True
            time.sleep(0.1)
        return False

    def run(self, args, duration_s=None, *, place=None, item=None):
        """Runs one bloodcraft command that prints JSON and returns that report.

        `place` is where the bot is teleported once it is in, `item` what is
        handed to it after the login. Both happen after the login on purpose:
        `give` to a player who is not online yet silently does nothing, which
        once measured every tool as a bare hand.
        """
        duration_s = self.duration_s if duration_s is None else duration_s
        proc = subprocess.Popen([self.binary] + args, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        try:
            if not self.wait_online():
                raise H.ProbeError(f"{self.user} never logged in")
            if place is not None:
                x, y, z = place
                self.rcon.write(H.teleport_command(self.user, x, y, z))
            self.rcon.write(H.clear_inventory_command(self.user))
            if item:
                self.rcon.write(H.give_command(self.user, item, 1))
            time.sleep(0.4)
            out, _ = proc.communicate(timeout=duration_s + 120)
        finally:
            if proc.poll() is None:
                proc.kill()
            self.rcon.write(H.clear_inventory_command(self.user))
        lines = [line for line in out.strip().splitlines() if line.strip().startswith("{")]
        if not lines:
            raise H.ProbeError(f"bloodcraft printed no report: {out.strip()[-600:]}")
        return json.loads(lines[-1])

    def dig(self, target, tool, *, item=None, stop_after=None, abort_after=None,
            duration_s=None):
        tx, ty, tz = target
        args = ["dig", "--host", self.host, "--port", str(self.port), "--user",
                self.user, "--target", f"{tx},{ty},{tz}", "--tool", tool,
                "--duration-s", str(duration_s or self.duration_s), "--json"]
        if stop_after is not None:
            args += ["--stop-after", str(stop_after)]
        if abort_after is not None:
            args += ["--abort-after", str(abort_after)]
        return self.run(args, duration_s, place=(tx - 0.5, ty, tz + 0.5), item=item)

    def attack(self, *, near, weapon="hand", swings=6, interval=0, use_item=0,
               item=None, duration_s=None):
        nx, ny, nz = near
        args = ["attack", "--host", self.host, "--port", str(self.port), "--user",
                self.user, "--near", f"{nx},{ny},{nz}", "--weapon", weapon,
                "--swings", str(swings), "--interval", str(interval),
                "--duration-s", str(duration_s or self.duration_s), "--json"]
        if use_item:
            args += ["--use-item", str(use_item)]
        return self.run(args, duration_s, place=(nx - 0.5, ny, nz + 0.5), item=item)

    def particles(self, *, place, duration_s=None):
        px, py, pz = place
        args = ["particles", "--host", self.host, "--port", str(self.port),
                "--user", self.user, "--duration-s",
                str(duration_s or self.duration_s), "--json"]
        return self.run(args, duration_s, place=place)


def probe_site(rcon, *, x, y, z, half=2, height=4, user):
    """Reads the arena and returns it only when every cell it needs is empty.

    The read goes through the bot's own chunk view, which is the only block read
    this server answers. A single occupied cell aborts here, before the probe's
    first write.
    """
    site = H.Site(rcon, x1=x - half, y1=y, z1=z - half,
                  x2=x + half, y2=y + height, z2=z + half)
    states = H.read_blocks(rcon, site.points(), user=user)
    site.verify_empty(states)
    return site

"""Shared plumbing for the live probes against a real Minecraft/Folia test server.

The probes measure a *real* server, and that server belongs to somebody else.
Everything in this module exists to make that safe by construction:

* **Nothing is global.** Every entity a probe summons carries a run tag
  (``bloodcraft_probe_<run>``) and cleanup only ever selects that tag. The guard in
  `Rcon.write` refuses any command whose selector is not pinned to the run tag,
  so a kill that selects everything except players is an exception, not a
  mistake.
* **Writes need an explicit opt-in.** `require_world_changes` stops a probe
  before its first command when ``--allow-world-changes`` is missing, and the
  client itself refuses every write while ``allow_world_changes`` is false.
* **Nothing is overwritten.** The arena is read first (through the bot's own
  chunk view, which is the only read path this server gives us) and the probe
  aborts if a single cell it needs is occupied. Blocks are then placed with the
  ``keep`` mode, which cannot replace a block that is already there.
* **Cleanup is reported.** `Cleanup` collects what still has to be removed and
  a failure is an exception with the command in it, never a silent pass.

Configuration is environment-only: this file must not carry a personal path.

    BLOODCRAFT_RCON_ENDPOINT    the MCP endpoint that fronts the server console
    BLOODCRAFT_RCON_TOKEN       the bearer token itself
    BLOODCRAFT_RCON_TOKEN_FILE  ... or a file that holds it
    BLOODCRAFT_BINARY           optional, the bloodcraft binary (default build/bin/bloodcraft)
"""
import json
import os
import re
import subprocess
import sys
import time

ENV_ENDPOINT = "BLOODCRAFT_RCON_ENDPOINT"
ENV_TOKEN = "BLOODCRAFT_RCON_TOKEN"
ENV_TOKEN_FILE = "BLOODCRAFT_RCON_TOKEN_FILE"
ENV_BINARY = "BLOODCRAFT_BINARY"

SERVER = "127.0.0.1"
PORT = 25565
TICK_S = 0.05
DEFAULT_BINARY = "build/bin/bloodcraft"

#: Commands that only read. They are still refused before opt-in, because the
#: probe must not talk to the server at all until the operator agreed to it.
READ_COMMANDS = frozenset({
    "version", "list", "seed", "time query", "forceload query", "data get",
    "help", "plugins", "tps",
})

#: Commands a probe may use to change the world. Everything here is scoped to
#: the run: a selector must carry the run tag, a player target must be the
#: probe's own bot.
WRITE_COMMANDS = frozenset({
    "fill", "setblock", "summon", "kill", "tp", "teleport", "gamemode",
    "clear", "give", "particle",
})

#: Anything a console line could use to smuggle a second command, or to make the
#: endpoint log something other than what is sent.
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")

#: Where each player-scoped command puts the player. `give <player> <item>`,
#: `gamemode <mode> <player>` — reading the wrong word used to let
#: `give SomebodyElse stone <prefix>` through while refusing a legal `give`.
PLAYER_TARGET_INDEX = {
    "gamemode": 2,
    "give": 1,
    "clear": 1,
    "tp": 1,
    "teleport": 1,
}


class ProbeError(RuntimeError):
    """A probe refused to do something, or the server refused it."""


def new_run_tag(run_id=None):
    """A per-run entity tag. Everything a probe summons carries it."""
    if run_id is None:
        run_id = f"{os.getpid():d}{int(time.time() * 1000) % 100000:05d}"
    return f"bloodcraft_probe_{run_id}"


def require_world_changes(allowed, argv=None):
    """Stops a world-changing probe before its first command.

    Called from ``main`` before anything else happens: no RCON client, no bot
    connection, no command. Without this the rest of the guard only protects
    against mistakes, not against running the probe at all.
    """
    if allowed:
        return
    name = os.path.basename(argv[0]) if argv else "probe"
    raise ProbeError(
        f"{name} changes the world (it places blocks, summons entities and "
        "teleports a bot). Pass --allow-world-changes to run it against a "
        "server you are allowed to modify. Nothing was sent.")


def _env(environ):
    return environ if environ is not None else os.environ


def config_from_env(environ=None):
    """Endpoint and token from the environment, with no default anywhere."""
    env = _env(environ)
    endpoint = env.get(ENV_ENDPOINT, "").strip()
    if not endpoint:
        raise ProbeError(
            f"{ENV_ENDPOINT} is not set: point it at the MCP endpoint that "
            "fronts the server console (for example http://host:port/mcp/server). "
            f"No default is built in on purpose.")
    token = env.get(ENV_TOKEN, "").strip()
    if not token:
        path = env.get(ENV_TOKEN_FILE, "").strip()
        if not path:
            raise ProbeError(
                f"set {ENV_TOKEN} to the console token, or {ENV_TOKEN_FILE} to "
                "a file that holds it. No default is built in on purpose.")
        try:
            with open(path, "r", encoding="utf-8") as handle:
                token = handle.read().strip()
        except OSError as err:
            raise ProbeError(f"{ENV_TOKEN_FILE}={path!r} cannot be read: {err}") from err
        if not token:
            raise ProbeError(f"{ENV_TOKEN_FILE}={path!r} is empty")
    return {"endpoint": endpoint, "token": token}


def http_transport(endpoint, token, command, timeout):
    """Sends one console command through the MCP endpoint in front of it."""
    import urllib.request

    body = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "rcon", "arguments": {"command": command}}}
    req = urllib.request.Request(
        endpoint, data=json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + token,
                 "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=timeout) as response:
        out = json.loads(response.read().decode())
    text = "".join(c.get("text", "") for c in out.get("result", {}).get("content", []))
    try:
        return json.loads(text)["data"]["output"]
    except (ValueError, KeyError):
        return text


def command_verb(command):
    """The sub-command of a server command, for the guard's allow list."""
    words = command.strip().split()
    if not words:
        return ""
    head = words[0].lstrip("/").lower()
    if head in ("forceload", "time") and len(words) > 1:
        return f"{head} {words[1].lower()}"
    return head


def check_command(command, *, run_tag, bots, allow_world_changes, restore=None):
    """Refuses a command that could reach past this probe's own run.

    The rules are deny-by-default, because an allow list of selector shapes is
    only as good as the last game update:

    1. No control characters. A newline would let one "command" carry two.
    2. The only selector a probe may send is the exact ``kill`` that
       `kill_tagged_command` builds. Any other ``@``, in any command, is refused.
    3. A player-scoped command must name one of this run's bots in the word that
       command puts the player in (``give <player> <item>`` is not
       ``give <x> <y> <player>``), and the name must be exactly a registered
       one, not a prefix of one.
    4. ``summon`` data has to start with the run tag, as `summon_command` builds
       it, and may not carry passengers or a second ``Tags``.
    5. ``fill``/``setblock`` are ``keep``-only. The one exception is the restore
       path, which the caller has to mark and which is checked against the range
       or cell this run registered after reading the world.
    6. Only commands on the read/write lists are allowed, and writes need the
       opt-in.
    """
    text = command.strip()
    if text.startswith("/"):
        text = text[1:]
    if not text:
        raise ProbeError("refusing an empty command")
    if _CONTROL.search(text):
        raise ProbeError(
            f"refusing a command that carries a control character: {text!r}")

    verb = command_verb(text)
    words = text.split()

    # Matching whole shapes rather than searching for a tag means quoted text,
    # nested NBT and a second selector have nowhere to hide.
    if verb == "kill":
        if not re.fullmatch(
                rf"kill @e\[tag={re.escape(run_tag)}(,type=[a-z0-9_:]+)?\]", text):
            raise ProbeError(
                f"refusing a kill that is not exactly this run's tagged "
                f"selector ({run_tag}): {text!r}. A probe may only touch what "
                "it summoned itself.")
    elif "@" in text:
        raise ProbeError(f"refusing a selector outside the tagged kill: {text!r}")

    if verb in PLAYER_TARGET_INDEX:
        index = PLAYER_TARGET_INDEX[verb]
        target = words[index] if len(words) > index else ""
        if not target:
            raise ProbeError(
                f"{verb} must name this run's own bot: {text!r}")
        # `give <player>` names the player but has no item, and `gamemode
        # <mode>` names no player at all: both are refused here rather than
        # reaching the console as a half command.
        if verb == "give" and len(words) <= index + 1:
            raise ProbeError(f"{verb} needs an item after the player: {text!r}")
        if target not in bots:
            raise ProbeError(
                f"{verb} must name a bot this run logged in ({sorted(bots)}), "
                f"not {target!r}: {text!r}")

    if verb == "summon":
        data = words[5:] and text.split(None, 5)[5] or ""
        head = f'{{Tags:["{run_tag}"]'
        rest = data[len(head):]
        if (not data.startswith(head) or rest[:1] not in (",", "}")
                or re.search(r"Tags|Passengers", rest, re.IGNORECASE)):
            raise ProbeError(
                f"refusing a summon that does not carry this run's tag "
                f"({run_tag}) in its Tags list: {text!r}")

    if verb in ("fill", "setblock"):
        mode = words[-1].lower()
        if mode != "keep":
            if restore is None:
                raise ProbeError(
                    f"refusing a {verb} that is not 'keep': {text!r}. A probe "
                    "never replaces a block; the only exception is the restore "
                    "path for a range or cell it registered.")
            _check_restore(verb, words, restore, text)

    if verb in READ_COMMANDS:
        return "read"
    if verb in WRITE_COMMANDS:
        if not allow_world_changes:
            raise ProbeError(
                f"refusing to change the world without --allow-world-changes: {text!r}")
        return "write"
    raise ProbeError(
        f"refusing a command the probe allow list does not carry: {text!r}")


def _check_restore(verb, words, restore, text):
    """Allows a `replace` write only where this run already read the ground."""
    kind, target = restore
    if verb == "fill":
        if kind != "range":
            raise ProbeError(
                f"a fill restore needs a registered range, got {kind!r}: {text!r}")
        if [w.lower() for w in words[-2:]] != ["minecraft:air", "replace"]:
            raise ProbeError(
                f"a fill restore may only put air back: {text!r}")
        try:
            coords = tuple(int(w) for w in words[1:7])
        except ValueError as err:
            raise ProbeError(f"a fill restore needs six coordinates: {text!r}") from err
        if coords != tuple(target):
            raise ProbeError(
                f"a fill restore may only cover the range this run read as "
                f"empty ({tuple(target)}), not {coords}")
        return
    if kind != "cell":
        raise ProbeError(
            f"a setblock restore needs a registered cell, got {kind!r}: {text!r}")
    if [w.lower() for w in words[-2:]] != ["minecraft:air", "replace"]:
        raise ProbeError(f"a setblock restore may only put air back: {text!r}")
    try:
        cell = tuple(int(w) for w in words[1:4])
    except ValueError as err:
        raise ProbeError(f"a setblock restore needs three coordinates: {text!r}") from err
    if cell != tuple(target):
        raise ProbeError(
            f"a setblock restore may only cover the cell this run placed "
            f"({tuple(target)}), not {cell}")


def open_rcon(argv, **kwargs):
    """The opted-in client, or a clean exit when the configuration is missing.

    A missing environment variable is an operator mistake, not a stack trace:
    it is printed as one line and the probe exits with 2 before any command.
    """
    try:
        return Rcon(allow_world_changes=True, **kwargs)
    except ProbeError as err:
        name = os.path.basename(argv[0]) if argv else "probe"
        print(f"{name}: {err}", file=sys.stderr)
        raise SystemExit(2) from None


class Rcon:
    """A console client that can only do what the guard allows."""

    def __init__(self, config=None, *, bot_prefix=None, run_tag=None,
                 allow_world_changes=False, transport=None, timeout=30.0):
        self._config = config if config is not None else config_from_env()
        self._transport = transport or http_transport
        self.run_tag = run_tag or new_run_tag()
        # Every bot this run logs in is named with this prefix, which is what
        # the player-scoped guard checks. It is derived from the run tag so a
        # stray login from an older run cannot be addressed by a newer one.
        self.bot_prefix = bot_prefix or self.run_tag.split("_")[-1][:8]
        self.allow_world_changes = allow_world_changes
        self.timeout = timeout
        self.sent = []
        #: Bot names this run actually logged in. A command may only address one
        #: of these; the prefix alone is not enough, because a same-prefix name
        #: is somebody else's bot.
        self.bots = set()
        #: Ranges this run read as empty, and cells it placed into. Both are
        #: what the restore path is allowed to put air back onto.
        self.empty_ranges = []
        self.placed_cells = set()

    def bot_name(self, suffix):
        """A bot name this run owns, unique enough to have no playerdata yet."""
        name = f"{self.bot_prefix}{suffix}"
        self.bots.add(name)
        return name

    def register_empty(self, cells):
        """Records a range as read-and-empty, which is what a restore may cover."""
        self.empty_ranges.append(tuple(cells))

    def place_block(self, x, y, z, block):
        """Puts a block in with `keep`: air only, never a replacement."""
        output = self.write(f"setblock {x} {y} {z} {block} keep")
        if _refused(output):
            raise ProbeError(f"{block} did not land at {x},{y},{z}: {output.strip()}")
        self.placed_cells.add((x, y, z))

    def restore_cell(self, x, y, z):
        """Puts one cell this run placed back to air."""
        command = f"setblock {x} {y} {z} minecraft:air replace"
        return self.call(command, restore=("cell", (x, y, z)))

    def restore_fill(self, cells):
        """Puts a range this run read as empty back to air."""
        wanted = tuple(cells)
        x1, y1, z1, x2, y2, z2 = wanted
        command = f"fill {x1} {y1} {z1} {x2} {y2} {z2} minecraft:air replace"
        return self.call(command, restore=("range", wanted))

    def call(self, command, *, restore=None):
        """Sends one guarded command and returns its output."""
        if not self.allow_world_changes:
            # The second line of defence behind `require_world_changes`: even a
            # read is a command on somebody else's server, so nothing at all is
            # sent until the operator opted in.
            raise ProbeError(
                "refusing to send any command without --allow-world-changes: "
                f"{command!r}. Nothing was sent.")
        if restore is not None:
            # Checked here because every restore, cleanup included, ends here.
            scope, target = restore
            known = (tuple(target) in self.empty_ranges if scope == "range"
                     else tuple(target) in self.placed_cells)
            if not known:
                raise ProbeError(
                    f"refusing to restore {scope} {tuple(target)}: this run "
                    "never read it as empty or placed there")
        kind = check_command(command, run_tag=self.run_tag, bots=self.bots,
                             allow_world_changes=self.allow_world_changes,
                             restore=restore)
        self.sent.append((kind, command))
        return self._transport(self._config["endpoint"], self._config["token"],
                               command, self.timeout)

    def read(self, command):
        kind = check_command(command, run_tag=self.run_tag, bots=self.bots,
                             allow_world_changes=self.allow_world_changes)
        if kind != "read":
            raise ProbeError(f"{command!r} is not a read-only command")
        return self.call(command)

    def write(self, command):
        """A write, whose refusal the caller has to handle."""
        return self.call(command)

    def fill_keep(self, cells, block):
        """A `keep` fill: it can only fill air, never replace a block."""
        x1, y1, z1, x2, y2, z2 = cells
        return self.write(f"fill {x1} {y1} {z1} {x2} {y2} {z2} {block} keep")


class Cleanup:
    """What a probe still has to undo, with failures that cannot be silent.

    A probe adds the commands that undo its own work; `run` executes them and
    keeps the ones that failed. The probe's exit code is non-zero when anything
    is left behind, and the message names the command so an operator can undo it
    by hand.
    """

    def __init__(self, rcon):
        self.rcon = rcon
        self.steps = []
        self.failures = []

    def add(self, command, note="", *, restore=None):
        self.steps.append((command, note, restore))

    def add_restore(self, cells, note=""):
        """A cleanup step that goes through the registered restore path."""
        x1, y1, z1, x2, y2, z2 = cells
        self.add(f"fill {x1} {y1} {z1} {x2} {y2} {z2} minecraft:air replace",
                 note, restore=("range", tuple(cells)))

    def add_cell_restore(self, cell, note=""):
        x, y, z = cell
        self.add(f"setblock {x} {y} {z} minecraft:air replace", note,
                 restore=("cell", tuple(cell)))

    def run(self):
        for command, note, restore in reversed(self.steps):
            try:
                output = self.rcon.call(command, restore=restore)
            except (ProbeError, OSError, ValueError) as err:
                # Recorded, reported, and turned into a non-zero exit by
                # `raise_on_failure`: a cleanup that half-worked must not pass.
                self.failures.append((command, note, str(err)))
                continue
            if _refused(output):
                self.failures.append((command, note, output.strip()))
        self.steps = []
        return self.failures

    def raise_on_failure(self):
        if not self.failures:
            return
        detail = "; ".join(f"{note or command} -> {why}" for command, note, why
                           in self.failures)
        raise ProbeError(
            "cleanup did not finish, the server may still hold this probe's "
            f"blocks or entities: {detail}")


def _refused(output):
    """True when the console answered with a refusal rather than a result."""
    if not output:
        return False
    lowered = output.lower()
    # "No entity was found" is deliberately not here: a tagged kill that finds
    # nothing has already achieved what it wanted, so a second run is quiet.
    return ("unknown or incomplete command" in lowered
            or "incorrect argument" in lowered
            or "unexpected error" in lowered
            or "could not set the block" in lowered)


# ---------------------------------------------------------------------------
# world helpers
#
# The arena is read before it is written: `read_blocks` asks the bot's own chunk
# view (the only block read this server answers) and `Site.verify_empty` aborts
# before the first write when any cell the probe needs is occupied.
# ---------------------------------------------------------------------------

def bot_binary(environ=None):
    env = _env(environ)
    return env.get(ENV_BINARY, "").strip() or DEFAULT_BINARY


def read_blocks(rcon, points, *, user, binary=None, duration_s=6, host=SERVER,
                port=PORT):
    """Reads the block state at each point through the bot's chunk view.

    This is a read-only pass: it logs a throwaway bot in, teleports it to the
    site (the only way its chunks get loaded) and reads what the session
    decoded. Returns the state id or None when the chunk never arrived.
    """
    if not points:
        return []
    binary = binary or bot_binary()
    args = [binary, "connect", "--host", host, "--port", str(port),
            "--user", user, "--duration-s", str(duration_s), "--json"]
    for x, y, z in points:
        args += ["--query", f"{x},{y},{z}"]
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True)
    try:
        if not _wait_online(rcon, user, seconds=25.0):
            raise ProbeError(f"{user} never logged in, so the site could not be read")
        # The site has not been built yet, so there is nothing to stand on. The
        # bot is re-placed over the column once a second for as long as the read
        # runs: it keeps the chunks loaded without touching the world.
        x, y, z = points[0]
        deadline = time.time() + duration_s + 60
        while proc.poll() is None and time.time() < deadline:
            rcon.write(teleport_command(user, x + 0.5, y + 2, z + 0.5))
            time.sleep(1.0)
        out, _ = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    lines = [line for line in out.strip().splitlines() if line.strip().startswith("{")]
    if not lines:
        raise ProbeError(f"the site read produced no report: {out.strip()[-400:]}")
    report = json.loads(lines[-1])
    return [None if not q.get("loaded") else q.get("state")
            for q in report.get("queries", [])]


def _wait_online(rcon, user, seconds=20.0):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if user in rcon.call("list"):
            return True
        time.sleep(0.1)
    return False


class Site:
    """A probe arena: a floor layer and the air above it.

    `verify_empty` is the only thing that may run before `build`, and `build`
    only ever places into cells the check just found empty, using the ``keep``
    mode so a block that appeared in the meantime is left alone instead of being
    replaced.
    """

    def __init__(self, rcon, *, x1, y1, z1, x2, y2, z2, floor_block="minecraft:stone"):
        self.rcon = rcon
        self.x1, self.y1, self.z1 = x1, y1, z1
        self.x2, self.y2, self.z2 = x2, y2, z2
        self.floor_block = floor_block

    def centre(self):
        """A safe place to stand: on the floor, in the middle of the arena."""
        x = (self.x1 + self.x2) // 2
        z = (self.z1 + self.z2) // 2
        return (x + 0.5, float(self.y1 + 1), z + 0.5)

    def corners(self):
        return (self.x1, self.y1, self.z1, self.x2, self.y2, self.z2)

    def points(self):
        """Every cell the arena owns, floor first."""
        out = []
        for y in range(self.y1, self.y2 + 1):
            for x in range(self.x1, self.x2 + 1):
                for z in range(self.z1, self.z2 + 1):
                    out.append((x, y, z))
        return out

    def floor_points(self):
        return [(x, self.y1, z)
                for x in range(self.x1, self.x2 + 1)
                for z in range(self.z1, self.z2 + 1)]

    def target_points(self):
        """Air cells on top of the floor where a probe may place a dig target.

        Two columns are left out. The westmost one, because the bot stands one
        block west of its target and needs floor under it. The centre one,
        because `centre()` is where `probe_dig.py` puts the bot: a target in that
        column would be placed inside the bot's own body and dug from there, so
        the run would measure something other than the block it named.
        """
        centre_x = (self.x1 + self.x2) // 2
        return [(x, self.y1 + 1, z)
                for x in range(self.x1 + 1, self.x2 + 1)
                for z in range(self.z1, self.z2 + 1)
                if x != centre_x]

    def verify_empty(self, states):
        """Aborts when any cell the arena needs is already occupied."""
        if len(states) != len(self.points()):
            raise ProbeError(
                f"the site check returned {len(states)} of {len(self.points())} cells")
        offenders = [(point, state) for point, state in zip(self.points(), states)
                     if state not in (None, 0)]
        missing = [point for point, state in zip(self.points(), states) if state is None]
        if missing:
            first = missing[0]
            raise ProbeError(
                f"the site at {first} is not loaded, so the probe cannot prove "
                f"it is empty ({len(missing)} cells unloaded). Nothing was written.")
        if offenders:
            point, state = offenders[0]
            raise ProbeError(
                f"the site is not empty: {offenders[0][0]} already holds block "
                f"state {state} ({len(offenders)} occupied cells). Nothing was "
                "written; pick another site or clear it yourself.")
        # Only a range that came back empty may ever be restored wholesale.
        self.rcon.register_empty(self.corners())

    def build(self):
        """Floors the arena and clears the air above it, without replacing.

        `keep` is the fill mode that only writes into air, so a cell that was
        empty at `verify_empty` and got filled in between keeps whatever it now
        holds.
        """
        self.rcon.fill_keep((self.x1, self.y1, self.z1,
                             self.x2, self.y1, self.z2), self.floor_block)
        self.rcon.fill_keep((self.x1, self.y1 + 1, self.z1,
                             self.x2, self.y2, self.z2), "minecraft:air")

    def restore(self):
        """Puts the arena back to the air it was read as, through the guard."""
        return self.rcon.restore_fill(self.corners())


def new_conn(user, settle=1.5, host=SERVER, port=PORT):
    """The direct protocol client, for the probes that need their own tick control."""
    import mcproto

    conn = mcproto.Conn(host=host, port=port, user=user)
    conn.connect()
    conn.login_play(settle=settle)
    return conn


def summon_command(kind, x, y, z, run_tag, extra=""):
    """A summon that always carries the run tag, so cleanup can find it again."""
    data = f"Tags:[\"{run_tag}\"]"
    if extra:
        inner = extra.strip()
        if inner.startswith("{") and inner.endswith("}"):
            inner = inner[1:-1]
        data = f"{data},{inner}"
    return f"summon {kind} {x} {y} {z} {{{data}}}"


def kill_tagged_command(run_tag, kind=None):
    """The only kill this repository is allowed to send."""
    selector = f"@e[tag={run_tag}"
    if kind:
        selector += f",type={kind}"
    selector += "]"
    return f"kill {selector}"


def clear_entities(rcon, run_tag, kind=None):
    """Removes the entities this run summoned, and nothing else."""
    return rcon.write(kill_tagged_command(run_tag, kind))


def gamemode_command(user, mode):
    return f"gamemode {mode} {user}"


def give_command(user, item, count=1):
    return f"give {user} {item} {count}"


def clear_inventory_command(user):
    return f"clear {user}"


def teleport_command(user, x, y, z):
    return f"tp {user} {x} {y} {z}"

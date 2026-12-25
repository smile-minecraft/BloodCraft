# Live E2E probes

These probes measure digging, combat, and particles against a **real** server instead
of only against the recorded fixtures the unit tests use.

They are not part of `make verify`: each one needs a server to be up and it
changes the world (it places blocks, spawns particles and summons entities). Run
them by hand while investigating live-server behavior.

## Rules this directory follows

The server these run against belongs to somebody else, so the harness enforces
four rules instead of trusting each probe to remember them:

1. **Nothing is global, and the guard denies by default.** Every entity a probe
   summons carries a run tag (`bloodcraft_probe_<run>`), and cleanup selects that tag
   and nothing else. `liveharness.check_command` refuses *any* command that
   carries an `@` unless it is exactly this run's kill, matched against the whole
   command line as a regular expression rather than searched for a tag:

   ```
   kill @e\[tag=<run tag>(,type=[a-z0-9_:]+)?\]
   ```

   That is `kill`, one space, `@e[`, the literal `tag=<run tag>`, an optional
   `,type=<id>`, and a closing bracket, with nothing before or after. Any other `@` anywhere in any command is refused with an exception, so
   a sigil the game adds later is refused too instead of being trusted. A
   command carrying a newline or any other control character is refused before
   any of this, because one "command" would otherwise be two.
2. **Only this run's bots.** `gamemode`, `clear`, `give`, `tp` and the other
   player-scoped commands must name one of this run's throwaway bots *in the word
   that command puts the player in* (`give <player> <item>`, `gamemode <mode>
   <player>`), and the name must match exactly what this run logged in — a
   same-prefix name is somebody else's bot.
3. **Writes need an explicit opt-in.** Every probe refuses to start without
   `--allow-world-changes`, and the client refuses to send *any* command (even a
   read) while the opt-in is missing. Nothing is sent before the operator agreed.
4. **Nothing is overwritten, and cleanup is reported.** The arena is read first
   through the bot's own chunk view — the only block read this server answers —
   and the probe aborts if a single cell is occupied. Placement is `keep`-only
   (it fills air and cannot replace a block). The only `replace` write the guard
   accepts is the restore path: `restore_fill` for a range this run read as
   empty, `restore_cell` for a cell this run placed. Any cleanup step that fails
   is printed and the probe exits non-zero; no failure is ever silent.

Configuration comes from the environment, with no defaults anywhere in the repo:

```sh
export BLOODCRAFT_RCON_ENDPOINT='http://<host>:<port>/mcp/server'
export BLOODCRAFT_RCON_TOKEN_FILE=...   # or BLOODCRAFT_RCON_TOKEN for the value itself
export BLOODCRAFT_BINARY=build/bin/bloodcraft   # optional
```

## The probes

`probe_survival.py` is described in its own section below: it plays the game
instead of measuring one module, and it needs no operator rights and no RCON.

The others come in two families. The `bloodcraft` ones measure the code that ships; the `mcproto` ones
stay for the two questions the bot cannot be asked.

```sh
make build
python3 tests/live-e2e/probe_live_dig.py --allow-world-changes
python3 tests/live-e2e/probe_live_attack.py --allow-world-changes
python3 tests/live-e2e/probe_live_particles.py --allow-world-changes

python3 tests/live-e2e/probe_dig.py --allow-world-changes --scenario hand_stone
python3 tests/live-e2e/probe_combat.py --allow-world-changes
python3 tests/live-e2e/probe_particles.py --allow-world-changes
```

| file | what it measures |
| --- | --- |
| `liveharness.py` | the guard, the environment config, the arena (read → verify → `keep` → restore) and the cleanup that reports |
| `livemcbot.py` | drives `build/bin/bloodcraft`: logs the bot in, moves it into place, hands it an item, returns the JSON the command printed |
| `probe_live_dig.py` | the client tick between START and the server's own block change, per block/tool, next to `interact.ticks_to_break`, with a `--stop-after 1` control |
| `probe_live_attack.py` | the server's `generic.attack_speed` (base and after the held item's modifiers) and how many of N swings landed at a given cadence |
| `probe_live_particles.py` | `/particle` capture rate per kind, the splash-potion `world_event`, and the clustering cost per pass |
| `probe_dig.py` | the smallest STOP tick the server accepts, from a client that controls the STOP itself; one `--scenario` per process, because a later scenario in the same process inherits dig state and every attempt spends a fresh target cell (the run stops with `ran out of fresh probe positions` instead of reusing one) |
| `probe_combat.py` | attack cadence against the damage events the server actually sends, from the same direct client |
| `probe_particles.py` | `/particle` coverage and the `world_event` ids a splash and a lingering potion produce |
| `mcproto.py` | a minimal 26.x play-protocol client (uncompressed framing, the packet ids from `packages/mc_proto/src/generated/protocol.blood`) |
| `probe_survival.py` | the whole survival chain, several runs in a row, with a JSON summary of every step |
| `test_probe_safety.py` | the offline tests for the probes above it |
| `test_probe_survival.py` | the offline tests for `probe_survival.py` and `benchmarks/tick_cpu.py` |

## The survival chain

```sh
make build
python3 tests/live-e2e/probe_survival.py --allow-world-changes \
    --host 127.0.0.1 --port 25565 --runs 3 --out build/survival.json
```

Each run is one `bloodcraft survive` process: one bot, one connection, a fresh name
starting with `surv`. It walks to the nearest tree it can reach, takes five logs,
makes planks and a crafting table, puts the table down and opens it, makes sticks,
a wooden pickaxe and a chest there, puts the chest down, stores a stack, closes and
reopens the chest to see that the stack is really in it, takes the stack out, and
finds and hits an animal. It sends no command. It leaves a felled trunk, a table
and a chest behind.

A step counts as done only when the server showed it: the block update after a
dig or a placement, the slot updates after a click, the contents of a reopened
chest, the damage event that names this bot as its cause. Clicks claim no result
of their own, so the server has to send every change back, and a refused click
cannot look like a successful one.

The first step that fails ends the run with exit code 1, the step's name and one
reason word (`placement_refused`, `click_refused`, `target_gone`, `no_tree_found`,
`inventory_full`, `deadline`, ...). Every wait and every retry is counted, and
`--duration-s` bounds the whole run. The probe exits 0 only when every run
succeeded.

What can go wrong is tested without a server in
`packages/mc_core/src/session/survival_tests.blood`: a server made of plain data
reads the packets the session writes, and then refuses clicks or placements,
lets another player fell the tree, makes the animal vanish, fills the inventory,
kills the player or stops answering.

On 2026-12-24, against a Folia 26.2 server in offline mode, `--runs 3` passed three
times in a row (93.6 s, 94.7 s and 101.9 s; exit code 0, no position correction
from the server). `benchmarks/tick_cpu.py` plays
the same chain and passed six more in a row that day, without a failure. Typical times per step:

| step | seconds |
| --- | --- |
| find a tree it can reach | 11 to 13 |
| walk to it, about 100 blocks | 34 to 51 |
| fell it and pick up five logs | 17 to 31 |
| all crafting and both placements | 5 to 7 |
| store and take back a stack | 0.5 to 0.8 |
| find and hit an animal | 4 to 24 |

What it needs from the world: a tree of at least five logs that can be reached on
foot inside the loaded view (213 chunk columns in these runs), and one attackable
animal. Natural ground usually has both; on a bare or fenced-in spawn the run
ends with `no_tree_found` instead of searching further. Every run uses up a tree,
so the walk gets longer with the number of runs.

## Offline tests

```sh
python3 -m unittest discover -s tests/live-e2e -t tests/live-e2e
```

They cover the deny-by-default selector rule (every sigil, either case, negated
or empty tags), control characters, the player-target word for each command, the
opt-in (including that a probe's `main` sends nothing without it), the missing
environment variables, the empty-site abort, `keep`-only placement, the restore
path being limited to what this run read or placed, and the cleanup that reports
a failure instead of swallowing it. Nothing in them opens a socket.

The `bloodcraft` side has the same treatment in the Blood tests: the swing cadence is
locked tick by tick (`packages/mc_core/src/session/live_tests.blood`), holding an
item sends **one** `use_item` and releases at the end of the window (the vanilla
client sends it once when the key goes down, not every tick), a dig whose target
turns into another *mining kind* ends early instead of running to the deadline,
and an attribute packet is combined by operation rather than in packet order.

## What the measurements say

Measured on 2026-12-24 on Folia 26.2-7 (protocol 775, 20.0 ticks/s) with a
`build/bin/bloodcraft` built from commit `afe3918`, on a freshly generated world.
`break_tick` is the client tick between the START the session sent and the
server's own block change; `formula` is `interact.ticks_to_break`.

| scenario | formula | measured | control (`--stop-after 1`) |
| --- | --- | --- | --- |
| hand / stone | 151 | 151 x6, 152 x2 | 149 |
| wooden pickaxe / stone | 23 | 23, 24, 24, 24, 24 | 22 |
| stone pickaxe / stone | 12 | 12, 13, 13, 12, 12 | 12 |
| iron pickaxe / stone | 8 | 8, 9, 8, 8, 8 | 8 |
| diamond pickaxe / stone | 6 | 6, 6, 7, 6, 7 | 5 |

Every row agrees with the formula to within one tick. An earlier run recorded 11
and 12 for the iron pickaxe. This run did not reproduce it; those numbers are
close to the stone pickaxe's row, but what that bot really held was not recorded.
The stone and diamond rows were measured by calling `bloodcraft dig` directly:
`probe_live_dig.py` has no scenario for them.

Two rows come from the earlier run only, two attempts each, with an older build:
hand / dirt (formula 15, measured 16, 16) and hand / oak_log (61, measured 61, 62).

Digging next to another bot needs a build that reads section batches. When two
blocks of one 16x16x16 section change in the same tick, the server sends one
`multi_block_change` instead of two `block_change` packets, and `afe3918` only
looked for its target in the latter. Eight bots digging stone by hand in one
section lost two breaks that way ("the server never changed the target block")
with the server at full speed. The build that reads both saw all eight, at 151 x7
and 152 x1.

The control rows also settle an interpretation question: a STOP one tick after
START does **not** abort the dig. The server keeps its own progress and completes
the block on its own tick, so an early STOP is not evidence of a lower
server-side threshold. That is why `probe_dig.py`'s bisected "minimum STOP tick"
is not quoted as a formula threshold.

`bloodcraft dig` now reports `target_changed` as well: the server changed the target
before the client stopped. Whether that ends a formula-driven dig depends on the
mining kind, not on the block name. Removing the target ends it and counts as a
break. Another mining kind ends it with an abort. A block of the same kind does
not end it (stone, granite, diorite, andesite and tuff are one kind), and a block
outside the mining table is treated as stone. A dig that keeps going this way and
never sees a break is still reported as failed, with the change as its reason.

One `use_item` followed by a release does consume the item. A golden apple was
gone after a hold of 32, 33 or 40 ticks and still there after 10, and a potion
held for 40 ticks became a glass bottle. That is read from the inventory the
server sends on the next login, not from the packets the bot sent.

An iron sword landed 6 of 6 swings at its 12-tick cadence. Bare hands landed 4 of
8 at 5 ticks, because the target is invulnerable for 10 ticks after a hit.

`clear <player> <item> 0` is not evidence on this server: it reports a match even
for an item the player never had.

`generic.attack_speed` as the server reports it (base 4.0 after the held item's
modifiers), against the table in `mc_core`:

| weapon | server | table |
| --- | --- | --- |
| hand | 4.0000 | 4.0 |
| iron sword | 1.6000 | 1.6 |
| iron axe | 0.9000 | 0.9 |
| wooden axe | 0.8000 | 0.8 |
| iron pickaxe | 1.2000 | 1.2 |
| iron shovel | 1.0000 | 1.0 |
| trident | 1.1000 | 1.1 |

Every weapon matches, and the cooldown derived from the server's own number
equals the one derived from the table (250 / 625 / 1111 / 1250 / 833 / 1000 /
909 ms).

Particles: `/particle` capture is exact — flame 20/20, smoke 30/30, crit 10/10,
portal 40/40, heart 5/5 — with 0 overwritten ring entries. A splash potion
arrives as `world_event` 2002, or 2007 when the potion acts at once (healing,
harming), and expands into its 16-particle potion cloud.
Clustering costs 8 µs median and 49 µs peak per pass, far below the 0.3 ms
budget.

## What a probe needs from the operator

The server assigns the bot's position and the entity ids, so a probe has to put
the bot in place *after* it logs in:

* the bot is teleported once its name appears in `list`. Every bot name is unique
  per run *and* per attempt: re-logging in under the same offline name while the
  previous session is still closing makes the server treat the newcomer as a
  duplicate, and the run then captures nothing. Unique names also mean the
  playerdata a probe writes (its gamemode) belongs to an identity that did not
  exist before, so there is nothing of anybody else's to restore;
* `give` happens after the login too. Handing an item to a player who is not
  online yet silently does nothing, which once measured every tool as a bare hand;
* a target block in an Overworld column has to sit **below y = 64**: the column
  is stone up to y = 63 and air above, so a dig at y = 64 finds air;
* the server is on Peaceful, so combat work uses passive targets, and a target's
  invulnerability window (not the weapon cooldown) is what limits how many
  swings actually deal damage in a fixed window.

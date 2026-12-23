# Local vanilla test server scripts

`scripts/testserver/` is a Python 3 standard-library tool for running a real,
vanilla Minecraft Java server on this machine for Phase 1 acceptance
(real-server verification of `mcbot`). It is deliberately conservative:

- the server binds **127.0.0.1 only** (`server-ip=127.0.0.1`) and runs in
  **offline mode** (`online-mode=false`, `enforce-secure-profile=false`);
- the data directory and the server jar must live **outside** the checkout
  (default `/Volumes/Smile-Data/agent-data/bloodcraft/testserver`, on the
  external volume), so nothing large ever lands in the repo or on the system
  disk;
- `eula.txt` is written **only** when `MCBOT_ACCEPT_EULA=1` is set in the
  environment; otherwise every start refuses and points at
  <https://aka.ms/MinecraftEULA>;
- the downloaded jar is verified against Mojang's SHA-1 and against the
  protocol this repo mirrors (`tools/codegen/spec/26.1/version.json`:
  version `26.1` = protocol `775`).

Nothing here is wired into the `Makefile`; run the scripts directly.

## Commands

Run from the repository root:

```sh
# 1. Download server.jar for the default version (26.1.2) and verify its sha1
python3 scripts/testserver/mcserver.py fetch

# 2. Start it in the background; waits for the vanilla "Done (...)! For help" line
MCBOT_ACCEPT_EULA=1 python3 scripts/testserver/mcserver.py start

# 3. Inspect, talk to and stop it
python3 scripts/testserver/mcserver.py status
python3 scripts/testserver/mcserver.py command say hello from mcbot
python3 scripts/testserver/mcserver.py logs --lines 40
python3 scripts/testserver/mcserver.py stop
```

`mcserver.py --help` (and `<command> --help`) lists the flags.

| command | what it does |
| --- | --- |
| `fetch` | Reads Mojang's `version_manifest_v2.json`, resolves the version, checks it belongs to the 26.1 series (protocol 775), downloads `server.jar` to the data dir, verifies size + sha1, checks `protocol_version` from the jar's own `version.json` when present, and caches the sha1 in `<jar>.sha1`. A repeat fetch of an intact jar needs no network at all. |
| `start` | Writes `eula.txt` (only with `MCBOT_ACCEPT_EULA=1`), merges `server.properties`, launches `java -Xmx<memory> -jar <jar> nogui` detached, records the pid **plus its process identity** in `run/server.pid`, and waits for the ready line in `logs/testserver.log`. Refuses to start while a recorded pid is alive, unless that pid provably belongs to another process (a recycled pid), in which case the stale pid file is replaced. |
| `status` | Prints running/stopped with pid, port and data dir. Exit 0 when running, 3 when stopped. A pid file whose identity no longer matches is stale: it is removed and nothing is signalled. If the identity cannot be checked at all, exit 1 and a warning to check the process by hand. |
| `command <words...>` | Sends one console command line to the running server through the stdin named pipe `run/console.in` (e.g. `command say hi`, `command list`, `command op mcbot`). Multi-line input and empty commands are refused. |
| `logs [--lines N] [--path]` | Prints the tail of the captured server output, or the log path. |
| `stop` | Verifies the recorded process identity, sends the console `stop` command, waits up to `--timeout` seconds (default 60) for a clean exit, then escalates to SIGTERM and finally SIGKILL, re-verifying the identity before each signal. Idempotent when the server is not running; stale pid files are cleaned up without signalling the current holder of the pid. |

Exit codes: `0` ok (or status: running), `1` configuration/fetch/lifecycle
failure, `2` argparse usage error, `3` status: not running, `4` the EULA has
not been accepted.

## Why a named pipe

A background server cannot read commands from a terminal, so `start` gives it
`run/console.in` (a FIFO) as stdin, opened read-write. The server therefore
never sees EOF between commands, and `command` simply opens the FIFO for
writing, writes one line, and closes its handle. Both the server and the
`command` process must run as the same user.

## Pid file identity checks

`run/server.pid` is a small JSON record written by `start`:

```json
{"jar": "/Volumes/Smile-Data/agent-data/bloodcraft/testserver/server-26.1.2.jar",
 "pid": 41234,
 "started": "macos:1798017914.160747"}
```

`started` is the process start time read back from the operating system and
`jar` is the jar path that must appear in the process command line. `status`,
`stop` and `command` re-probe the pid and compare both before trusting it:

- **verified**: the pid is alive, started at the recorded time, and its command
  line contains the recorded jar path. Only then is it reported as running or
  sent a console command or signal.
- **mismatch**: the pid is alive but is a different process (the pid was
  recycled, or the command line has no such jar). The pid file is treated as
  stale, removed, and **no signal of any kind is sent**. `stop` re-checks
  again before SIGTERM and before SIGKILL, so a pid recycled mid-stop is never
  escalated.
- **unknown**: the identity cannot be checked (legacy pid file that holds only
  a number, or no probe backend can read the process). This is fail-closed:
  nothing is signalled, the pid file is left in place, and the command reports
  that the process has to be checked manually.

Probe backends, first one that works wins: Linux `/proc/<pid>/stat` start time
plus `/proc/<pid>/cmdline`; on macOS `libproc` `proc_pidinfo`
(`PROC_PIDTBSDINFO`) start time plus `sysctl` `KERN_PROCARGS2` argv, both via
`ctypes` from the standard library; otherwise `ps -o lstart= -p <pid>` and
`ps -ww -o command= -p <pid>`. The recorded token is prefixed with its backend
(`macos:`, `proc:`, `ps:`); if only a different backend can read the pid at
check time the verdict is `unknown`, never `verified`.

`start` captures the stored token right after launch (retrying briefly until the
child's command line shows the jar path). If the identity cannot be recorded,
the just-launched child is terminated and `start` fails, so no server is ever
left running that `status`/`stop` could not verify.

## Configuration

Environment variables (CLI flags of the same meaning win over them):

| variable | CLI flag | default | meaning |
| --- | --- | --- | --- |
| `MCBOT_MC_VERSION` | `--version` | `26.1.2` | Minecraft version to download and run; must be in the 26.1 series |
| `MCBOT_TEST_DATA_DIR` | `--data-dir` | `/Volumes/Smile-Data/agent-data/bloodcraft/testserver` | server data directory (must be outside the repo) |
| `MCBOT_TEST_JAR` | `--jar` | `<data dir>/server-<version>.jar` | jar location (must be outside the repo) |
| `MCBOT_TEST_PORT` | `--port` | `25565` | fixed port written to `server-port` (bound on 127.0.0.1) |
| `MCBOT_TEST_MEMORY` | `--memory` | `2G` | JVM `-Xmx` value, e.g. `2G` or `1536M` |
| `MCBOT_TEST_VIEW_DISTANCE` | `--view-distance` | `6` | `view-distance` and `simulation-distance` (2..32) |
| `MCBOT_TEST_FLAT` | `--flat` / `--no-flat` | `1` | flat world (`level-type=minecraft:flat`, no structures) |
| `MCBOT_TEST_JAVA` | – | `java` | java executable to launch |
| `MCBOT_MANIFEST_URL` | – | `https://launchermeta.mojang.com/mc/game/version_manifest_v2.json` | manifest endpoint |
| `MCBOT_ACCEPT_EULA` | – | unset | must be exactly `1` for `eula.txt` to be written and the server to start |

`server.properties` is merged, not replaced: keys this tool owns are rewritten
on every start (`online-mode`, `server-ip`, `server-port`,
`enforce-secure-profile`, `view-distance`, `simulation-distance`,
`level-type`, `generator-settings`, `generate-structures`,
`pause-when-empty-seconds`), defaults are added only when missing (`level-name`,
`motd`, `difficulty`, `white-list`), and any other key you added by hand is
preserved. `pause-when-empty-seconds=0` keeps the server simulating while no
player is connected, which is what a bot test harness needs.

## Files in the data directory

```
<data dir>/
  server-<version>.jar          downloaded vanilla server
  server-<version>.jar.sha1     sha1 recorded at fetch time, reused by start
  eula.txt                      only written with MCBOT_ACCEPT_EULA=1
  server.properties             merged on every start
  world/ ...                    created by the server itself
  logs/testserver.log           stdout+stderr of the current run
  logs/testserver.prev.log      previous run (log is rotated per start)
  run/server.pid                pid + recorded start time and jar path (JSON)
  run/console.in                FIFO used as the server's stdin
```

Rotating the log per start is what makes readiness detection reliable: the
"Done (...)" line is only ever looked for in the log of the current run.

## Version and protocol checks

`fetch` accepts only `26.1` and `26.1.x` version ids, and rejects anything the
manifest or version metadata marks as a different `protocolVersion`. After the
jar is downloaded (or reused) it also reads `version.json` out of the jar
(`version.json` at the root, or the inner `META-INF/versions/.../server-*.jar`
of the bundler jar) and requires `protocol_version == 775`. The printed
`protocol:` line states where the confirmation came from. If neither the
metadata nor the jar carries a protocol field, the fetch still succeeds and
says so: the 26.1-series pin from `tools/codegen/spec/26.1/version.json` is
then the only reference.

## Tests

The unit tests need neither network access nor Java: the manifest and jar come
from in-memory fakes, and the "java" process is a Python fake server launched
through the same argv shape. Identity checks are covered with real sleeping
Python children (one plays the "recycled pid" that must never be signalled) and
with synthetic `/proc` and `ps` fixtures.

```sh
python3 -m unittest discover -s scripts/testserver/tests -t scripts/testserver/tests
```

Scratch files go to `<repo>/.tmp/testserver-tests/` (gitignored) and are
removed per test; the default external data directory is never touched.

## Module layout

| file | role |
| --- | --- |
| `scripts/testserver/mcserver.py` | entry point; bootstraps `scripts/` onto `sys.path` |
| `scripts/testserver/cli.py` | argparse front end, exit codes, command dispatch |
| `scripts/testserver/config.py` | env/flag resolution, repo-containment refusal, `server.properties` rendering |
| `scripts/testserver/fetch.py` | manifest lookup, sha1 verification, `version.json` protocol check |
| `scripts/testserver/lifecycle.py` | pid file, FIFO console, readiness detection, log tail, start/stop |
| `scripts/testserver/identity.py` | pid record format, process start-time/command probes (/proc, libproc+sysctl, ps), identity verdicts |
| `scripts/testserver/tests/` | unittest suites and the fake-server helper |

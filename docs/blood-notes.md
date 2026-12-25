# Blood 0.0.19 notes

Field notes from building BloodCraft with Blood. Everything here was observed
against the pinned compiler (0.0.19), not guessed; where a note contradicts a
habit from another Blood release, the observation wins.

## Toolchain

- The compiler used here lives at `~/.blood/default/blood`. `BLOOD=` overrides it
  in the Makefile and in every gate script, so nothing hardcodes a personal path.
- A workspace pins its compiler in `workspace.blood`:

      Workspace {
          members: ["packages/mc_proto", ...]
          toolchain: "0.0.19"
      }

  `blood toolchain use 0.0.19` is what writes that field. There is no
  `blood.toml`; the workspace manifest is the only place a pin can live.
  `scripts/check-toolchain-lock.py` refuses a missing field, a pin that disagrees
  with `scripts/toolchain.lock`, and an installed compiler that disagrees with
  either.
- Every probe of the installed compiler runs with `BLOOD_TOOLCHAIN=local`:
  the Makefile exports it, and `scripts/check-toolchain-lock.py` sets it on
  the `blood -V` call itself. Without it a mismatched pin makes the compiler
  print `toolchain <pin> pinned by ./workspace.blood; auto-installing...` on
  stderr and go to the network for a toolchain. The gate reads only a
  successful (exit 0) `blood -V` whose stdout starts `blood <semver>`.
- The compiler keeps one store per workspace root in `./.blood/`. Leave it
  there (gitignored): do not force a shared `--db` between checkouts.
- `BLOOD_CACHE_DIR`, `BLOOD_CACHE_MAX_GB` and `TMPDIR` are exported by the
  Makefile into `./.tmp/`. The toolchain gate fails if any of them points
  outside the checkout, so a build cannot quietly fill the system disk.
- `ar` prints `couldn't create cache file .../xcrun_db-* (Operation not
  permitted)` in sandboxes that block writes to `/var/folders`. The archive is
  still produced; the message comes from xcrun, not from the linker.

## Packages and the workspace

- Package directories hold `package.blood` and a source directory named by
  `src: "src"`; file names inside it are free (`mc_core.blood`,
  `mc_core_tests.blood`). Test files are discovered automatically and form their
  own batch (builds skip them, `blood test` picks them up).
- Underscore package names (`mc_proto`, `mc_core`, ...) are accepted, as are
  nested member paths such as `"packages/mc_core"` in `members`.
- A workspace dependency is written as a bare name: `Dep { name: "mc_proto" }`.
  Blood resolves it against `members`, so no `.Path` source is needed.
- `blood check`, `blood test` and `blood lint` run from the workspace root and
  cover every member; running them inside one package directory still resolves
  the enclosing workspace.

## Services, `provide` and the ffi capability

Three traps cost time here; all three are easy to hit again.

1. **`provide` only at a root.** `pub fn f() -> u32 { provide { Shm } { ... } }`
   is refused: "this call needs X, which the enclosing definition does not
   hold". A helper declares `needs { Shm }` and the root (`main` or a `test`)
   provides. Cross-package `needs` names are written `mc_core.Shm`.
2. **The package that provides an extern service must declare its own `ffi`
   block, not merely depend on one that does.** `provide { mc_core.Shm }` inside
   `mc_cli` failed with "package does not declare capability .Ffi" until
   `packages/mc_cli/package.blood` gained
   `ffi: Ffi { symbols: ["mcbot_*"] ... }`.
3. **Every `Dep` on an ffi-declaring package needs `allow_ffi: true`.**
   `Dep { name: "mc_core", allow_ffi: true }`. Without it the dependency's ffi
   capability is stripped and the dependent's tests fail with the same "does
   not declare capability .Ffi" error, which is a confusing place to look for
   the cause.

An `extern service` method maps to a C symbol with `= "mcbot_shm_create"`. Keep
every parameter and result a fixed-width integer (u64/u32/i32). That avoids
mapping `str`, `[u8]` or struct layout across the boundary entirely and keeps
the ABI auditable in one header.

## The ffi link lives inside the package

`c_sources`, `include_dirs`, `libs` and `lib_dirs` must stay inside the package
that declares the `ffi` block: Blood rejects `../../ffi-thin/src/x.c` and
`../../build/ffi-thin` with "a path stays inside its package".

Consequences for this repository:

- `ffi-thin/` owns the C sources and headers (one auditable place).
- `make ffi-thin-lib` compiles them with `clang -Wall -Wextra -Werror -fPIC` and
  publishes `libmcbot.a` into `packages/mc_core/native/` and
  `packages/mc_cli/native/` (both gitignored). `native/` is skipped by the
  dependency scanner.
- Packages link it with `libs: ["mcbot"]`, `lib_dirs: ["native"]`.

## Link warnings and the deployment target

Blood's runtime links for macOS 15.0. Objects compiled for a newer target make
the linker print `object file was built for newer 'macOS' version (27.2) than
being linked (15.0)`. The Makefile therefore compiles ffi-thin with
`-mmacosx-version-min=$(MACOSX_DEPLOYMENT_TARGET)`, default `15.0`, on Darwin.

## The shared-memory channel

`ffi-thin/include/mcbot_shm.h` defines one versioned channel (`McShmChannel`) in
a POSIX shared-memory segment (`shm_open` + `mmap`): two rings, one producer and
one consumer each. `obs` goes from the creator (Blood) to the peer, `act` comes
back. Every field is fixed width, the C side proves `sizeof`/`offsetof` with
`_Static_assert`, and `tests/shm-poc` mirrors the same numbers and compares them
against the compiled library (`make shm-contract`).

Naming: `/mcb2_<16 hex digits of the token>`. The name depends on the token alone,
so the second process opens the same object without exchanging a pid. macOS
limits shared-memory names to 31 bytes; the longest form here is 22 plus the NUL.
`ftruncate` sizes the object exactly once at create, and `read()` does not work
on the descriptor, so everything is inspected through the mapping.

### Ordering, and what it does not cover

- C peers: the producer stores the payload word relaxed and publishes it with a
  `memory_order_release` store to its head counter; the consumer
  `memory_order_acquire`-loads that head before touching the payload and advances
  its tail with a `memory_order_release` store.
- Python has no atomics and arm64 is weakly ordered, so the Python peer never
  loads or stores a counter itself. It calls `mcbot_shm_consume_ready`,
  `mcbot_shm_wait`, `mcbot_shm_consume_address`, `mcbot_shm_consume_release`,
  `mcbot_shm_produce_reserve`, `mcbot_shm_produce_put` and
  `mcbot_shm_produce_commit`, which do the acquire and release in C on the same
  counters, and touches only payload words, through the address those calls
  return. The body stays zero-copy; the barriers stay in C. An aligned 64-bit
  load or store is single-copy atomic on arm64 and x86-64, and the call boundary
  is the compiler barrier on both sides of it.
- Not covered: more than one producer or consumer per direction, crash atomicity
  (a peer that dies mid-write leaves what it wrote), peer liveness (the header
  carries the core's own heartbeat, but nothing in it proves the peer is alive:
  an unanswered tick is a caller timeout and the core falls back to its safe
  default action), durability across reboot, and trust in a third process that
  maps the segment and ignores the protocol.

### The header is untrusted input

A peer can rewrite the header, so ffi-thin validates the geometry once at
create/open and caches it in the per-process handle; the hot path never reads
capacity, offsets or the segment size from shared memory again. The validator
reloads the published magic after it has read the geometry and hands the values
it verified back to its caller, and the rings are built from that copy, so a
header rewritten between validation and attach cannot move a ring. The head and
tail counters are still read from shared memory on every access, so they are
validated as untrusted input: `head < tail`, or more words in flight than the
cached capacity, is `MCBOT_SHM_CORRUPT` rather than an index. That is why a zeroed
capacity cannot divide by zero and a raised one cannot make the writer run past
the end of its ring. `tests/shm-poc/negative.py` and
`tests/shm-poc/asan_driver.c` reproduce both by rewriting a live header from
outside the protocol, with a canary word in the neighbouring ring to prove it was
not touched.

### The frames, and the tick when the peer is late

Both frames are fixed-size structs of 64-bit words, so no single field can tear:
`McObservationFrame` (152 words: sequence and tick, own position, velocity,
view, health, hunger, flags and dimension, 8 entity slots, Top-K 8 cluster
slots, `goal_dims`, `goal_hash` and a 16-dimension `goal_embedding`) and
`McActionFrame` (16 words: forward and strafe, yaw and pitch delta, an 8-bit
button mask, the action code, flags, hotbar slot and an optional target). Every
word has a `MCBOT_SHM_OBS_WORD_*` / `MCBOT_SHM_ACT_WORD_*` index and a
`mcbot_shm_observation_offset` / `mcbot_shm_action_offset` accessor, so neither
side hard-codes an offset; the field tables in the header are the contract.

`mc_core.write_observation` stamps an observation with the sequence and the
core's monotonic clock (`mcbot_shm_monotonic_ms`, CLOCK_MONOTONIC) and zeroes
all six reserved words; the tick is the clock, never the sequence, so a policy
can subtract two observations' ticks for elapsed time and a heartbeat_ms and
policy_ms are readings of the same clock.

`mc_core.core_tick` is the per-tick protocol: heartbeat the tick, publish one
observation, then wait up to the caller's millisecond timeout for an answer
carrying the same sequence. The timeout is one deadline taken once when the
answer phase starts: every re-wait after a stale answer spends only the time
that is left of it, so no number of stale answers, and never a full timeout
each, can stretch a tick past the timeout it was given. An answer for another sequence is dropped and
counted in `control.stale_count`; no answer at all is counted in
`control.default_count` and the core takes the safe default action
(`ACTION_NONE`, `ACTION_FLAG_SAFE_DEFAULT`, no movement, no look delta, no
buttons held) instead of inventing one. The heartbeat keeps advancing through
both cases, so a late policy costs a tick of policy, never the channel's
liveness.

### Bounded waits and cleanup

Every wait takes a millisecond timeout (`nanosleep` polling) and returns 0 when it
expires, so nothing spins without a limit. A POSIX shm object may be reported
rounded up to a whole page (macOS does that), so every path that reads a size
from `fstat` - open, the create-time reclaim probe and the owner probe behind
destroy - accepts at most `mcbot_shm_max_object_bytes()`, the geometry cap
rounded to one page, and `open` still validates the geometry the header claims
against the mapping. A missing peer is `NO_SEGMENT`, and a
creator that has created the name but not yet published its header is
`NOT_PUBLISHED`; the peer retries both until its attach timeout.
`create` never replaces a segment whose recorded creator is still alive
(`BUSY`), so use `mcbot_shm_process_token` or a random token per run. A creator
that died before recording its pid needs an explicit `mcbot_shm_unlink`. A wrong magic,
ABI version or size is an immediate, explicit code. The creator unlinks on
destroy.

`create` never clears a segment because it looks stale. When the name already
exists it reads `owner_pid` out of the mapped header and reclaims the segment
only if that pid is a valid pid (`1..INT32_MAX`) and `kill(pid, 0)` reports it
gone; the claim is a compare-and-swap from the dead pid to 0, so of N creators
racing on one abandoned segment exactly one wins the swap and the rest get
`BUSY`. A pid of 0 or a negative or out-of-range value is never signalled and
never reclaimed: it counts as live, `create` returns `BUSY`, and the segment
needs an explicit `mcbot_shm_unlink`. The winner unlinks the claimed name and
retries `shm_open(O_CREAT|O_EXCL)`, so the segment it publishes is its own.

### Python: do not reach for multiprocessing.shared_memory

`multiprocessing.shared_memory.SharedMemory` registers its segment with
`resource_tracker`, which unlinks it when the creating process exits or is
garbage collected. A Blood-created segment would be unlinked underneath the other
side, and a Python-created one would vanish when the peer exits first.
`tests/shm-poc` therefore loads `build/ffi-thin/libmcbot.{dylib,so}` with ctypes
and speaks only to ffi-thin.

### Shared memory in a sandbox

Some restricted sandboxes refuse `shm_open` with `EPERM`. That is a limit of the
sandbox, not of macOS or Blood: do not replace the backing with a regular file to
get a green run. The gates then fail with the returned code (`IO`, -9) and the
rest is reported as unverified outside the sandbox.

On Linux, `shm_open` and `shm_unlink` live in `librt` before glibc 2.34, so any
link that includes `ffi-thin` needs `-lrt` there. The Makefile sets `SHM_LIBS`
to `-lrt` on Linux for the shared library and the AddressSanitizer driver; a
Blood binary built on an older glibc needs the same flag on its final link.

## Testing

- `blood test` uses the native engine by default. `Pure` tests are cached between
  runs (the second run reports `cached=true`); `HostEffectful` tests - anything
  that touches an extern service, the filesystem or stdio - are always
  re-executed by design. `scripts/check-incremental.py` gates exactly that: every
  pure case cached, the same set of effectful cases re-run.
- A test block's quoted name shares the namespace with definitions:
  `test "abi" { ... }` next to `pub fn abi()` fails the load as
  `duplicate_definition`. Use descriptive names ("reports the abi").
- Inside a test block `?` is allowed without a `fails` row: a failure fails the
  test, which is why the JSON round-trip tests read naturally.
- A program entry must return `()` or `u8`. `pub fn main() -> i32` is rejected at
  lowering.
- `std.os.args()` yields only the program's own arguments (argv without argv[0]),
  so `--self-check` is `args[0]`. It needs `std.sys.Env`, which `std.sys.Host`
  provides.

## Warnings and lint

`blood check` gives structured diagnostics; `blood lint` gives findings and exits
1 when there are warnings. Observed facts:

- `blood --json check` reports `ok`, `cold`, `diagnostics` and `seal_hit`.
- `blood --json lint` reports `warnings`, `advice` and `findings`.
- `blood lint --dead` flags every unused library function; library crates have
  no entry point that calls everything yet, so the gate runs plain `blood lint`
  and reports `advice` without failing on it.
- `unwired_export` fires when a package with an `entry` has a `pub fn` that
  only its tests reach ("public and tested, but no production code reaches
  it"). A package without an `entry` reports it for nothing, so the lint
  fixture in `scripts/check-blood-warnings.py --self-test` carries an entry.
- `blood --json check` reports a rejected program's diagnostics as plain
  strings, not objects; a gate that only reads `dict` diagnostics drops the
  reason. Accept both.
- The rule `empty_catch_swallow` fires on `catch { E { .. } => "" }`. The fix is to
  propagate (`?`) and let the root choose the exit code, which is what
  `mc_cli.main` does; the gate must never be satisfied by silencing the rule.
- Unused `let` bindings are not reported at the time of writing; `empty_catch`
  and dead code are.

## std, JSON and `jsonrpc`

`std.json` ships with the toolchain (`@derive(std.Json)`, `encode`,
`decode<T>(text)?`). `jsonrpc` is one of Blood's own packages and is not part of
`std`: add it with `blood pkg add jsonrpc`, which fetches the version matching
the compiler. `packages/mc_mcp` currently holds only a placeholder envelope on
`std.json`; the MCP server replaces it with the `jsonrpc` package.

## Codegen output

`tools/codegen` turns `spec/frames.json` into Blood constants. The generated file
is committed so `blood check` works without running Python first, and
`python3 -m codegen --check` fails when the file drifts. Constants are
`pub const NAME: u16 = 1u16`; string interpolation in Blood is `$name` for a bare
name and `${expr}` for anything else.

The same generator renders the pinned minecraft-data snapshot in
`tools/codegen/spec/26.1/` (protocol 775, Minecraft 26.1; files are verified
against `SHA256SUMS` before rendering, see `NOTICE.md` for the MIT attribution)
into `packages/mc_proto/src/generated/{protocol,blocks,entities,particles}.blood`.
`python3 -m codegen --snapshot tools/codegen/spec/26.1 --generated
packages/mc_proto/src/generated --check` fails on missing, extra or stale files,
and `make codegen` / `make codegen-check` drive both generators. Packet ids are
emitted both as `PACKET_<STATE>_<DIRECTION>_<NAME>_ID` constants and as a
dispatch table; packet field types live in an indexed schema graph
(`TYPE_NODES`, `TYPE_FIELDS`, `TYPE_BRANCHES`, `TYPE_MAPPINGS`, ...) so the
module stays pure data and compiles warning-free. Block states are one compact
`min_state..max_state` range per block rather than one symbol per state.

## Gate layout

`scripts/verify.sh` execs `make verify`; every gate is a Make target so a local
run and a CI run cannot diverge:

- `toolchain` - `scripts/check-toolchain-lock.py` (plus `--self-test`)
- `codegen` / `codegen-check` - generator and freshness
- `unittest` - `tools/codegen/tests` and `sdk/python/tests`
- `c-warnings` - `clang -Werror` over ffi-thin (plus `--self-test`)
- `dep-matrix` - `scripts/check-dep-matrix.py` (plus `--self-test`): namespace
  references (including `jsonrpc`, which only `mc_mcp` may use), every
  `package.blood` `deps`/libs list, and the workspace member list
- `blood-check`, `blood-warnings` - `blood check` and the zero-warning gate
  (plus `--self-test`)
- `blood-test` - the whole workspace's tests
- `ffi-thin-lib`, `build`, `smoke` - the archive, `build/bin/bloodcraft` and its
  `--version` / `--self-check`
- `incremental` - `scripts/check-incremental.py`

The self-tests build their fixtures under `build/` and delete them again, so no
negative case can leak into the tree.

Three further gates cover the shared-memory channel, attached to `verify` as a
second prerequisite list so the list above stays as it is:

- `shm-contract` - the Python mirror of the header layout against the numbers
  the compiled library reports, and the header text. Needs no shared memory.
- `shm-roundtrip` - 100,000 zero-copy round trips between Blood and an
  independent Python process, then the header-tampering negative cases.
- `shm-asan` - the same C code, tampering included, under AddressSanitizer.

All three of the processes use real POSIX shared memory, so a host that refuses
`shm_open` fails them with the returned code instead of skipping.

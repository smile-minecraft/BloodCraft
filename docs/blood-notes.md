# Blood 0.0.19 notes

Field notes from building the Phase 0 skeleton. Everything here was observed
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

## Shared memory in a sandbox

The ring is a POSIX shared-memory object (`shm_open` + `mmap`). Some agent
sandboxes refuse `shm_open` with `EPERM`. That is a limit of the sandbox, not of
macOS or Blood: do not replace the backing with a regular file to get a green
run. Report the failure and let the gate run outside the sandbox.

macOS specifics: names are limited to 31 bytes, `ftruncate` can size an object
only once, and `read()` does not work on a shared-memory descriptor.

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
- `blood lint --dead` flags every unused library function; Phase 0 libraries have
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
- `ffi-thin-lib`, `build`, `smoke` - the archive, `build/bin/mcbot` and its
  `--version` / `--self-check`
- `incremental` - `scripts/check-incremental.py`

The self-tests build their fixtures under `build/` and delete them again, so no
negative case can leak into the tree.

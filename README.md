# BloodCraft (`mcbot`)

English | [繁體中文](./README.zh-TW.md)

**BloodCraft** is a GC-free, headless, high-frequency Minecraft bot engine (`mcbot`) written in the [Blood](https://github.com/anomalyco/blood) systems language, with a deliberately tiny C boundary (`ffi-thin`) and no Java runtime anywhere in the pipeline.

## Overview

`mcbot` is built around a dual-brain architecture:

- **System 2 (CLI & native MCP server)**: connect to real Minecraft servers from test harnesses or LLM agents for functional verification, behavioural regression testing, differential server testing and high-level play.
- **System 1 (real-time decision control)**: lock-free POSIX shared-memory observation/action channels for RL policies and behaviour trees — one versioned header, one producer and one consumer per direction, ordered with C11 acquire/release and read in place (zero copy) — at 20 Hz live or >1,000 TPS in headless simulation.

## Architecture

```
ffi-thin/            C11 + OS symbols only: ABI facade and the shared-memory channel
packages/mc_proto/   wire types and the codegen output
packages/mc_core/    sessions, the one FFI binding, channel framing
packages/mc_mcp/     JSON-RPC envelopes for the MCP surface
packages/mc_render/  read-only views over packed snapshots
packages/mc_cli/     the `mcbot` binary, entry `mc_cli.main`
sdk/python/          Python SDK skeleton (ABI contract only in Phase 0)
tools/codegen/       frame table + minecraft-data snapshot -> Blood tables (Python stdlib only)
tests/integration/   cross-package smoke of the dependency direction
```

Dependencies are one-way and enforced by `scripts/check-dep-matrix.py`:

| module | may use | may never use |
| --- | --- | --- |
| `ffi-thin` | OS symbols, optional OpenSSL | any Blood business logic |
| `mc_proto` | Blood std, the codegen output, verify | mc_core, mc_mcp, mc_cli |
| `mc_core` | mc_proto, ffi-thin (shared memory only) | mc_mcp, mc_cli, mc_render |
| `mc_mcp` | mc_core, `jsonrpc` | mc_cli, the SDK |
| `mc_render` | mc_core read-only snapshots, std | mc_mcp, mc_cli |
| `mc_cli` | mc_core, mc_mcp, mc_render, ffi-thin | the SDK |
| `sdk/python` | ffi-thin/include/mcbot.h, mcbot_shm.h | any Blood source, libmcbot |
| `tools/codegen` | Python standard library | anything else |

The gate reads each `package.blood` `deps` list, the workspace member list and the Blood namespace references themselves, so `jsonrpc` is reachable from `mc_mcp` only. `mc_cli`'s `ffi-thin` entry is deliberate: `mc_cli` declares the `ffi` block that wires the `mcbot_*` crypto symbols.

## Key principles

- **Zero Blood dependency for end users**: shipped as native CLI binaries, C ABI libraries, `py3-none-<platform>` Python wheels and Docker images.
- **Strict copyright boundary**: no Mojang textures, `client.jar`, sounds or copyrighted resource packs are ever bundled in the repository, releases, wheels or container images.
- **No Java runtime dependency**: pure native headless protocol, physics, pathfinding, particle clustering, CPU semantic raycasting and optional GPU offscreen rendering.

## Status

Phase 0 is gated end to end. The toolchain is pinned in `workspace.blood` (`toolchain: "0.0.19"`), `make verify` runs every gate, and the shared-memory FFI chain is proven across processes: Blood creates the versioned `McShmChannel`, an independent Python process maps the same segment, and the two complete 100,000 zero-copy observation/action round trips with no error, flat resident memory and a clean AddressSanitizer run (`make shm-roundtrip`, `make shm-asan`). Ordering is C11 acquire/release on the counters; the Python side has no atomics, so it reaches that same code through ctypes and only touches payload words in place. Each direction is single-producer/single-consumer, with bounded waits and explicit codes when the peer is missing, the header is from another build or the counters do not add up.

The gated six-phase roadmap:

0. Toolchain pinning and the shared-memory FFI proof
1. Codegen, the `verify.Spec` state machine and the minimal client
2. Physics, the full action set and particle clustering
3. `provide` three-mode runtime and the shared-memory/Python SDK
4. Full CLI, MCP server and dual-server `diff-test`
5. Rendering tiers and cross-platform CI/CD

## Building and verifying

```sh
make verify     # every Phase 0 gate plus the packaging artifacts; scripts/verify.sh is what CI calls
make codegen    # regenerate packages/mc_proto/src/generated.blood
make build      # build/bin/mcbot
make smoke      # run the binary's --version and --self-check
make package     # release artifacts in dist/: libraries, headers, CLI, wheel
make package-verify  # install the wheel in a clean venv and call the C ABI
make image-smoke     # run the four image smoke scripts here, without Docker
```

`make verify` covers: the toolchain pin (`scripts/toolchain.lock`), codegen freshness, the Python unit tests, a zero-warning gate for both C and Blood (each with a negative self-test), the one-way dependency matrix (with a negative self-test), `blood check`, `blood test`, a CLI smoke test, an incrementality check that the second run is served from the compiler's store and cache, and the packaging gates below. Three of those gates cover the shared-memory channel: `make shm-contract` compares the Python mirror of the header layout against the compiled build, `make shm-roundtrip` runs the 100,000 Blood <-> Python round trips plus the header-tampering negative cases, and `make shm-asan` runs the same C code under AddressSanitizer. They use real POSIX shared memory (`shm_open`), so a sandbox that refuses it fails them with the returned code rather than skipping them. One more gate covers the session's timeouts: `make session-timeout` starts real TCP listeners and fails unless `mcbot connect` ends near its budget with the named error, against a peer that accepts the connection and never writes a byte and against one that sends a partial frame one byte at a time. A budget charged only when a receive times out would never arrive in the second case.

## Packaging

`make package` builds everything a release publishes, and audits it before anything can be pushed:

| artifact | what it is |
| --- | --- |
| `dist/lib/libmcbot.{dylib,so}` + `dist/include/mcbot.h`, `mcbot_shm.h` | ffi-thin's audited C ABI, compiled release-only |
| `dist/lib/libmcbot_engine.{dylib,so}` + `dist/include/mcbot_engine.h` | the Blood half of the C ABI, from `--emit cdylib --emit-header` |
| `dist/mcbot` | the CLI binary, built with `BLOOD_CPU=generic` |
| `dist/mcbot_sdk-<v>-py3-none-<platform>.whl` | the SDK wheel, carrying its own `libmcbot` |
| `docker/Dockerfile`, `docker/Dockerfile.render` | the slim and software-Vulkan images |

The wheel is `py3-none-<platform>`: one artifact per platform that any Python 3.11+ interpreter can install, because the SDK reaches the native library through `ctypes` and never through the CPython ABI. It is assembled by `packaging/build-wheel.py` rather than `bdist_wheel`, so its payload is a fixed list rather than whatever a package tree happens to contain, and it is byte-for-byte reproducible (fixed timestamps, sorted entries, normalised modes).

`make package-verify` is the acceptance check for it: it creates a throwaway venv, installs the wheel with `--no-index --no-deps`, and calls the C ABI from it with `PYTHONPATH` and `MCBOT_LIBRARY` removed, so the only library reachable is the one inside the wheel.

Three properties are enforced, and each one has a negative self-test that proves the gate rejects what it claims to:

- **No toolchain, internal documents, Mojang assets or build-host paths** in the wheel (`packaging/check-wheel.py`, 17 cases) or in `dist/`, the Dockerfiles and their build contexts (`packaging/check-artifacts.py`, 18 cases). Both gates read bytes, so a marker in a string table is found whether or not it is printable. The base images are digest-pinned and every `apt-get install` names a version, so two builds of one commit install the same interpreter and the same driver.
- **The wheel's member list is a contract**, not a copy of a directory: the SDK modules, `mcbot_sdk/lib/libmcbot.<ext>`, the two public headers and `dist-info`. A stray `.blood` source, a C file, a `native/` archive or a `.project-doc` page is a failure rather than a warning.
- **An image installs artifacts, never a checkout.** Every `COPY` source starts with `dist/` or `docker/`, and each Dockerfile's `.dockerignore` excludes everything first and re-includes only those two directories, so the daemon never receives the compiler, the build store or the repository's history.

Both images run their acceptance test at build time, so a broken image fails `docker build` rather than a user's first run: the CLI's `--version`, `--self-check` and `render-selftest`, the installed wheel loading its own library and completing a real channel round trip, and the Blood engine library's three exports. The render image adds Mesa's Lavapipe: it asserts that a Vulkan ICD is discoverable (and fails the build if `MCBOT_REQUIRE_VULKAN=1` and none is) and validates the PNG the CPU raycaster writes by its own signature and `IHDR`. Neither image carries a compiler, and no Mojang asset is fetched at build or run time.

`make image-smoke` runs all four of those scripts on the build host, without Docker, against `dist/`. They are the container acceptance path, and a script that only ever executes inside a `docker build` is a script nobody checks — the `consume_ready` comparison that failed both image builds was exactly that. Each script takes its artifact as an argument, so the image and the host exercise the same code, and the harness drops the inherited `PYTHONPATH` and `MCBOT_LIBRARY` so the wheel step behaves as it does in a container.

Honest gap: the Tier 2 `libmcbot_render` plugin is separate work. The render image installs the software Vulkan device the plugin will load into and proves the Tier 1 CPU path there, but it does not yet ship the plugin itself.

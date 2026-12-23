# BloodCraft (`mcbot`)

English | [繁體中文](./README.zh-TW.md)

**BloodCraft** is a GC-free, headless, high-frequency Minecraft bot engine (`mcbot`) written in the [Blood](https://github.com/anomalyco/blood) systems language, with a deliberately tiny C boundary (`ffi-thin`) and no Java runtime anywhere in the pipeline.

## Overview

`mcbot` is built around a dual-brain architecture:

- **System 2 (CLI & native MCP server)**: connect to real Minecraft servers from test harnesses or LLM agents for functional verification, behavioural regression testing, differential server testing and high-level play.
- **System 1 (real-time decision control)**: lock-free POSIX shared-memory observation/action rings for RL policies and behaviour trees, at 20 Hz live or >1,000 TPS in headless simulation.

## Architecture

```
ffi-thin/            C11 + OS symbols only: ABI facade and the shared-memory ring
packages/mc_proto/   wire types and the codegen output
packages/mc_core/    sessions, the one FFI binding, ring framing
packages/mc_mcp/     JSON-RPC envelopes for the MCP surface
packages/mc_render/  read-only views over packed snapshots
packages/mc_cli/     the `mcbot` binary, entry `mc_cli.main`
sdk/python/          Python SDK skeleton (ABI contract only in Phase 0)
tools/codegen/       frame table -> Blood constants (Python stdlib only)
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

Phase 0 is in progress (the cross-process shared-memory round trip is not verified yet). Already gated: the toolchain is pinned in `workspace.blood` (`toolchain: "0.0.19"`), `make verify` runs every gate, and the single-process shared-memory FFI chain is exercised (Blood workspace -> `mc_core` binding -> `ffi-thin` C -> a real shared mapping, plus the built `mcbot --self-check`).

The gated six-phase roadmap:

0. Toolchain pinning and the shared-memory FFI proof
1. Codegen, the `verify.Spec` state machine and the minimal client
2. Physics, the full action set and particle clustering
3. `provide` three-mode runtime and the shared-memory/Python SDK
4. Full CLI, MCP server and dual-server `diff-test`
5. Rendering tiers and cross-platform CI/CD

## Building and verifying

```sh
make verify     # every Phase 0 gate; scripts/verify.sh is what CI calls
make codegen    # regenerate packages/mc_proto/src/generated.blood
make build      # build/bin/mcbot
make smoke      # run the binary's --version and --self-check
```

`make verify` covers: the toolchain pin (`scripts/toolchain.lock`), codegen freshness, the Python unit tests, a zero-warning gate for both C and Blood (each with a negative self-test), the one-way dependency matrix (with a negative self-test), `blood check`, `blood test`, a CLI smoke test, and an incrementality check that the second run is served from the compiler's store and cache.

# BloodCraft (`mcbot`)

English | [繁體中文](./README.zh-TW.md)

**BloodCraft** is a GC-free, headless, high-frequency Minecraft bot engine (`mcbot`) built with the [Blood](https://github.com/jkindrix/blood) systems language (LLVM 18 backend) and a C11 systems runtime (`c-sys`).

## Overview

`mcbot` is designed around a dual-brain architecture:

- **System 2 (CLI & Native MCP Server)**: Connect to Minecraft servers from automated test harnesses or LLM agents for functional verification, behavioral regression testing, differential server testing, and high-level gameplay.
- **System 1 (Decision Model Real-Time Control)**: Lock-free POSIX Shared Memory zero-copy observation/action rings (with optional C FFI embedded inference) for RL policies and behavior trees at 20 Hz live or >1,000 TPS in headless simulation.

## Key Architectural Principles

- **Zero Blood dependency for end users**: Distributed as native CLI binaries, C ABI libraries, `py3-none-<platform>` Python wheels, and Docker images.
- **Strict copyright boundary**: No Mojang textures, `client.jar`, sounds, or copyrighted resource packs are ever bundled in the repository, releases, wheels, or container images.
- **No Java runtime dependency**: Pure native headless protocol, physics, pathfinding, dual-source particle clustering, CPU semantic raycasting, and optional GPU offscreen rendering plugin.

## Status

Repository initialized. Implementation follows a gated six-phase roadmap (Phase 0 through Phase 5):

0. Blood toolchain pinning & C11 FFI / GAP-15 / GAP-16 PoC
1. `c-sys` runtime, data-driven protocol codegen & minimal linear-typed client
2. 20 TPS vanilla physics, full action set & dual-source particle clustering engine
3. Algebraic Effects three-mode runtime (Live / Sim / Replay) & lock-free SHM + Python SDK
4. Full CLI, multi-bot daemon, dual-server `diff-test` & native MCP Server
5. Optional offscreen rendering tiers (CPU DDA + GPU plugin) & cross-platform CI/CD release

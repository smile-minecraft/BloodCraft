# BloodCraft (`bloodcraft`)

English | [繁體中文](./README.zh-TW.md)

**BloodCraft** is a GC-free, headless, high-frequency Minecraft bot engine (`bloodcraft`) written in the [Blood](https://github.com/anomalyco/blood) systems language, with a minimal C11 ABI boundary (`ffi-thin`) and zero Java, Node.js, or Blood toolchain dependency for end users.

It targets **Minecraft 26.1 / 26.2 (protocol 775)** and combines an MCP tool server for LLM agents, sub-millisecond POSIX shared-memory control for RL policies (`bloodcraft-sdk`), deterministic wire-trace replay, an in-memory simulation world, multi-bot daemon orchestration, dual-server differential testing, and clean-room two-tier headless rendering.

---

## Core Capabilities

### 1. Single Native Binary (`bloodcraft`)

End users run a single native executable (`bloodcraft`) with no JVM, no Node.js runtime, and no Blood compiler installation.

Available CLI commands and modes:

| Command / Flag | Purpose |
| --- | --- |
| `bloodcraft connect --host H [--port P] [--user U] [--auth offline\|microsoft] [--duration-s N] [--query x,y,z] [--walk-to x,y,z] [--shm NAME] [--json]` | Connect to a server, query block states, walk to a target, or attach a live POSIX SHM policy channel (`--shm`). |
| `bloodcraft dig --host H --target x,y,z [--port P] [--user U] [--face N] [--tool NAME] [--efficiency N] [--stop-after N] [--abort-after N] [--duration-s N] [--json]` | Run a live block-breaking measurement against a server. |
| `bloodcraft attack --host H [--entity ID] [--near x,y,z] [--port P] [--user U] [--weapon NAME] [--swings N] [--interval N] [--use-item N] [--duration-s N] [--json]` | Run live entity combat / item-use ticks. |
| `bloodcraft particles --host H [--port P] [--user U] [--duration-s N] [--json]` | Capture and cluster live server particles. |
| `bloodcraft survive --host H [--port P] [--user U] [--duration-s N] [--samples] [--json]` | Run the built-in end-to-end survival chain with optional per-tick CPU cycle sampling. |
| `bloodcraft daemon [--socket PATH] [--max-bots N] [--render-plugin PATH] [--json]` | Run the multi-bot control daemon over an owner-only Unix domain socket (up to `60` bots). |
| `bloodcraft mcp [--transport stdio\|sse] [--port P] [--max-bots N] [--allow-raw-packets] [--json]` | Start the native MCP server (`stdio` or loopback `127.0.0.1` SSE, default port `8765`, up to `16` bots). |
| `bloodcraft record --out PATH [--duration-s N] [--host H] [--port P] [--user U] [--json]` | Record raw wire traffic and per-tick state hashes to a `BCTR` v3 trace file. |
| `bloodcraft replay --trace PATH [--verify-hash] [--json]` | Replay a `BCTR` v3 trace deterministically on a virtual clock and verify all tick state hashes. |
| `bloodcraft diff-test --server-a HOST[:PORT] --server-b HOST[:PORT] --scenario FILE [--json]` | Run a synchronized scenario concurrently against two servers and report state differences. |
| `bloodcraft render-selftest --out PATH [--render-plugin PATH] [--assets-dir DIR] [--require-gpu] [--json]` | Render the built-in self-test scene to PNG via Tier 1 CPU DDA or the optional Tier 2 Vulkan plugin. |
| `bloodcraft login [--client-id ID] [--ca-file PEM] [--timeout-s N] [--json]` | Verify a Microsoft account via OAuth2 device code and print profile info without saving tokens to disk. |
| `bloodcraft --version` / `--self-check` / `--shm-roundtrip <token>` / `shm-core ...` | Version/ABI check, internal self-check, SHM cross-process stress loop, and SDK core driver. |

---

### 2. Dual-Brain AI Architecture

#### System 2: Native MCP Server (`bloodcraft mcp`)

- Implements MCP (`2025-06-18`, backward-compatible with `2025-03-26` and `2024-11-05`) with `serverInfo.name = "bloodcraft"` over `stdio` or loopback-only HTTP/SSE (`127.0.0.1:8765`).
- Exposes **23 tools across 11 categories** (`lifecycle` and `observe` are listed by default on `tools/list`; other categories—`query`, `movement`, `build`, `item`, `combat`, `social`, `debug`, `policy`, `event`—expand on demand via `category` or `categories` parameters).
- Supports **hot-switching steering modes** via `bot_set_policy_mode` (`manual`, `assist`, `policy`) and updating policy objectives via `bot_set_goal` (`low`, `normal`, `high`), while reporting live `model_connected` state when attached to a `--shm` / `shm` channel.
- `bot_raw_packet` stays disabled unless `--allow-raw-packets` is passed explicitly.

Example `stdio` MCP client configuration:

```json
{
  "mcpServers": {
    "bloodcraft": {
      "command": "bloodcraft",
      "args": ["mcp", "--transport", "stdio", "--max-bots", "4"]
    }
  }
}
```

Example loopback `sse` launch & client URL:

```sh
bloodcraft mcp --transport sse --port 8765 --max-bots 4
# Client connects to http://127.0.0.1:8765/sse
```

#### System 1: Sub-Millisecond POSIX Shared Memory + Python SDK (`bloodcraft-sdk`)

- **Package & API**: Install via `pip install ./sdk/python` or a built `dist/bloodcraft_sdk-<v>-py3-none-<platform>.whl` wheel (`import bloodcraft_sdk`). Public classes include `BloodCraftEnv` (`gymnasium.Env` in `"live"` and `"train"` modes), `BloodCraftVectorEnv`, `ObservationView`, `Action`, and `ShmChannel`.
- **Zero-copy shared memory**: Two lock-free single-producer/single-consumer (SPSC) rings ordered by C11 acquire/release in `libmcbot` (`152`-word `McObservationFrame` and `16`-word `McActionFrame`, `384`-byte `MCB2` header). Python attaches by name via `ShmChannel.attach_name(name)` (FNV-1a 64-bit token matching `--shm NAME` or MCP `bot_spawn(..., shm=NAME)`) and exposes zero-copy `numpy` and `torch` tensor views (`tensor.data_ptr()` points directly into the mapped slot).
- **20 Hz live observation & control**: Publishes live position, velocity/look, health, food, dimension, goal embedding, up to 8 nearest entities (with player/hostile flags), and up to 8 particle clusters; reads policy movement, look deltas, attack/use/hotbar actions back onto the real TCP session.
- **Measured latency & resilience**:
  - **20 Hz round-trip latency p95 ~321 µs** (gated `< 1 ms` by `make sdk-bench`).
  - **Silent-model resilience**: When the Python policy stops responding, `bloodcraft` falls back to safe neutral defaults (`flags & 1`), keeps ticking, answers server `KeepAlive` packets without disconnecting, and updates `model_connected` cleanly.
  - **Multi-bot concurrency**: Per-slot handle-table locking and thread-local error isolation in `ffi-thin` support simultaneous channels (`make shm-thread-safety` exercises 16 concurrent channels / 32 handles; `make shm-create-race` verifies atomic reclamation).

---

### 3. Unified Core: Live × Deterministic Replay × In-Memory Simulation

All execution modes run through the same effect-layered `mc_core` (`provide` services swap only the transport and clock):

- **Live play**: Real TCP socket and system clock. On Apple M4 (macOS 27.2, release build) against Folia 26.2, `bloodcraft survive` averaged **0.405 ms CPU time per tick** across 5,656 ticks, with live particle clustering averaging **0.007 ms/tick** (`benchmarks/README.md`).
- **Deterministic wire replay**: `bloodcraft record` writes raw compressed/framed server packets plus per-tick hashes into a **`BCTR` v3** trace file (16-byte header with IEEE CRC-32 body checksum). `bloodcraft replay --verify-hash` drives the virtual clock and verifies **9-part per-tick state hashes** (`tick`, `position`, `look`, `vitals`, `inventory`, `window`, `particles`, `packets`, `plan`) at **~17k–19.5k TPS** (~13.5k–17.7k TPS in the recorded `benchmarks/README.md` runs, ~0.5% live recording overhead).
- **In-memory simulation world**: `packages/mc_core/src/session/memory_world.blood` answers packet writes without a socket; `blood bench -k bench_memory` measures **~3.1–3.4 µs/tick (~300k–320k TPS)** for a single instance.

---

### 4. Multi-Bot Daemon & Differential Server Testing

- **`bloodcraft daemon`**: Manages up to **60 concurrent bots** (`MAX_DAEMON_BOTS = 60`) over a user-private Unix domain socket (`~/.bloodcraft/daemon.sock`, `0700` dir, peer-EUID verified), reading JSON-line commands (`spawn`, `list`, `stop`, `shutdown`). In multi-bot runs, 60 online idle bots use **~1.0% of one CPU core** with linear backlog draining on shutdown.
- **`bloodcraft diff-test`**: Replays a `.scenario` file (`version 1`) concurrently against `--server-a` and `--server-b`, disambiguating usernames if both point to the same server, and diffs every step across **position/look** (`0.0001` tolerance), **`u32` block states**, **inventory slots**, **nearby particles** (`0.001` tolerance), **snapshot drops**, and **step outcomes**.

---

### 5. Clean-Room Two-Tier Headless Rendering & Packaging

- **Tier 1 (Built-in CPU DDA)**: Pure CPU semantic raycaster producing depth, block, light, entity, and particle channel counts and PNG output with zero external dependencies.
- **Tier 2 (Optional Headless Vulkan Plugin)**: `libbloodcraft_render.{dylib,so}` in `plugins/render/` is dynamically loaded via `dlopen()` only when `--render-plugin PATH` is passed (`bloodcraft` itself never links Vulkan or the plugin). It uses greedy meshing, clean-room procedural textures, and minimal self-declared Vulkan 1.0 bindings (zero Vulkan SDK build dependency).
  - Runs in GPU-less containers via **Mesa Lavapipe** (`docker/Dockerfile.render`).
  - Gracefully falls back to Tier 1 on missing plugin, ABI mismatch, or missing Vulkan device (unless `--require-gpu` is passed).
  - `--assets-dir DIR` optionally loads operator-provided local PNG block overrides and rejects `..` path traversal.
- **Release Artifacts (`make package`)**:
  - `dist/bloodcraft` (CLI binary built with `BLOOD_CPU=generic`)
  - `dist/lib/libmcbot.{dylib,so}` + `dist/include/mcbot.h`, `mcbot_shm.h`
  - `dist/lib/libmcbot_engine.{dylib,so}` + `dist/include/mcbot_engine.h`
  - `dist/plugins/libbloodcraft_render.{dylib,so}`
  - `dist/bloodcraft_sdk-<v>-py3-none-<platform>.whl` (reproducible, self-contained wheel bundling `libmcbot` and headers)
  - `docker/Dockerfile` (slim runtime image) and `docker/Dockerfile.render` (slim + Mesa Lavapipe + render plugin)

> **C ABI Naming Note**: While public products and packages are named `bloodcraft`, `bloodcraft-sdk`, and `libbloodcraft_render`, the low-level `ffi-thin` C ABI intentionally retains the `mcbot_` symbol prefix (`libmcbot`, `mcbot.h`, `mcbot_shm.h`, `mcbot_*`, `mcbot_render_*`) for binary compatibility.

---

## Architecture & Dependency Matrix

```text
ffi-thin/            C11 + OS symbols only: ABI facade, POSIX SHM, crypto/TLS, plugin loader
plugins/render/      Optional Tier 2 headless Vulkan plugin (libbloodcraft_render)
packages/mc_proto/   Wire codec, auth/TLS bindings, and codegen tables (Minecraft 26.1 / protocol 775)
packages/mc_core/    Sessions, physics, pathfinding, survival planner, particles, replay, memory_world, SHM bridge
packages/mc_mcp/     MCP 2025-06-18 JSON-RPC server, stdio & loopback SSE transports, 23-tool registry
packages/mc_render/  Read-only snapshot raycaster (Tier 1) and Tier 2 plugin loader bindings
packages/mc_cli/     `bloodcraft` binary (`mc_cli.main`), daemon, diff-test, login, shm-core
sdk/python/          `bloodcraft-sdk` Python package (ctypes ABI mirror, numpy/torch zero-copy, gymnasium envs)
tools/codegen/       Frame & minecraft-data 26.1 snapshot -> Blood tables (Python stdlib only)
tests/               Unit, ASan/UBSan, SHM race/thread-safety, MCP E2E, daemon E2E, diff-test, render & asset audits
```

Module dependencies are strictly one-way and enforced by `scripts/check-dep-matrix.py`:

| Module | Allowed Dependencies | Forbidden |
| --- | --- | --- |
| `ffi-thin` | OS symbols, optional OpenSSL | Any Blood business logic |
| `mc_proto` | Blood `std`, codegen tables, `verify`, `ffi-thin` (crypto/TLS) | `mc_core`, `mc_mcp`, `mc_cli` |
| `mc_core` | `mc_proto`, Blood `std`, `ffi-thin` (SHM only) | `mc_mcp`, `mc_cli`, `mc_render` |
| `mc_mcp` | `mc_core`, Blood `std`, `jsonrpc` | `mc_cli`, `bloodcraft_sdk` |
| `mc_render` | `mc_core` (read-only snapshots), Blood `std`, `ffi-thin` (`mcbot_render_*` loader) | `mc_mcp`, `mc_cli` |
| `mc_cli` | `mc_core`, `mc_mcp`, `mc_render`, `ffi-thin`, `mc_proto` (`login` only) | `bloodcraft_sdk` |
| `sdk/python` | `ffi-thin/include/mcbot.h`, `mcbot_shm.h`, `numpy`, `torch`, `gymnasium` | Any Blood source, `libmcbot_engine` |
| `tools/codegen` | Python standard library only | Everything else |

---

## Building, Testing & Packaging

Toolchain is pinned in `workspace.blood` (`toolchain: "0.0.19"`).

```sh
make verify           # Run full gate suite (toolchain, codegen, warnings, dep-matrix, Blood/C/Python/E2E tests, packaging & image smoke)
make build            # Build build/bin/bloodcraft
make smoke            # Run bloodcraft --version and --self-check
make codegen          # Regenerate protocol & snapshot Blood tables from tools/codegen/spec/26.1
make blood-check      # Type/effect check the entire Blood workspace
make blood-test       # Run Blood unit tests across all workspace members
make mcp-e2e          # Run MCP stdio/SSE transport and live loopback bot tests
make daemon-e2e       # Run multi-bot daemon tests
make diff-test-e2e    # Run differential server tests
make sdk-check        # Verify bloodcraft_sdk ABI layout against mcbot_shm.h
make sdk-test         # Run Python SDK zero-copy & E2E tests (requires numpy, torch, gymnasium, shm_open)
make sdk-bench        # Run 20 Hz SHM round-trip latency benchmark (fails if p95 >= 1 ms)
make package          # Build audited release artifacts under dist/
make package-verify   # Install built wheel in a clean venv and verify C ABI isolation
make image-smoke      # Run container acceptance smoke scripts against dist/
make clean            # Remove build/, dist/, .tmp/, .blood/, and packages/*/native/
```

---

## Known Boundaries

- **Target protocol**: Pinned to Minecraft **26.1 / 26.2 (protocol `775`)**.
- **Authentication mode**: `bloodcraft connect`, `daemon`, and `mcp` join servers in **offline mode** (`connect --auth microsoft` returns `not_implemented`, exit code `3`). `bloodcraft login` implements the Microsoft OAuth2 device-code flow (verified in `make auth-tls` against local TLS contract suites) and intentionally does not persist tokens to disk.
- **Optional GPU renderer**: The Tier 2 Vulkan plugin (`libbloodcraft_render`) is loaded dynamically only when `--render-plugin` is supplied; without it (or without a Vulkan driver), `bloodcraft` stays purely on Tier 1 CPU DDA.
- **Benchmark conditions**: Reported latency, TPS, and CPU figures were measured on Apple M4 (macOS 27.2) against local Folia 26.2 and loopback servers; see [benchmarks/README.md](./benchmarks/README.md) and [sdk/python/README.md](./sdk/python/README.md) to reproduce on your hardware.

---

## Security & License

- Security policy & local boundary model: [SECURITY.md](./SECURITY.md)
- License: [MIT](./LICENSE)

---

## Disclaimer & Zero-Asset Policy

**NOT AN OFFICIAL MINECRAFT PRODUCT. NOT APPROVED BY OR ASSOCIATED WITH MOJANG OR MICROSOFT.**

BloodCraft strictly excludes all Mojang copyrighted assets. No vanilla textures, `client.jar`, sounds, or `.minecraft` resource packs are included in this repository, its release binaries, Python wheels, render plugin, or Docker images—enforced continuously by [tests/render/test_no_mojang_assets.py](./tests/render/test_no_mojang_assets.py), `packaging/check-wheel.py`, and `packaging/check-artifacts.py`.

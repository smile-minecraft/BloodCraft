# Security Policy

## Reporting a Vulnerability

Please report security vulnerabilities privately through **GitHub Security Advisories** rather than opening a public GitHub issue or pull request.

- If you have access to the repository's **Security** tab, use **Report a vulnerability** (`https://github.com/smile-minecraft/BloodCraft/security/advisories/new`).
- If private advisory reporting is unavailable for your account, contact the maintainers privately through GitHub before sharing any exploit details publicly.

When reporting an issue, please include:

- Affected component (`bloodcraft` CLI/daemon/MCP server, `bloodcraft-sdk`, `ffi-thin`, or `plugins/render`)
- Version or commit SHA and host platform/architecture
- Minimal reproduction steps or proof-of-concept
- Do **not** include live Microsoft/Minecraft credentials, session tokens, or unredacted `bloodcraft record` trace files containing third-party server chat or player names

## Local Security Model and Default Boundaries

BloodCraft is designed as a local-first, headless bot engine with strict boundaries around network exposure, credential handling, untrusted trace files, shared memory, and third-party assets:

### 1. MCP Server (`bloodcraft mcp`)

- **Loopback-only SSE binding**: `bloodcraft mcp --transport sse` binds exclusively to `127.0.0.1` (default port `8765`, configurable via `--port`). There is deliberately no CLI option to bind a public network interface.
- **HTTP request validation**: On the SSE transport (`GET /sse`, `POST /message?sessionId=...`), the server verifies:
  - `Host` must match `127.0.0.1:<port>` or `localhost:<port>`.
  - `Origin` must be absent (non-browser local clients) or match `http://127.0.0.1:<port>` or `http://localhost:<port>`; `Origin: null` and foreign origins are rejected with `403 Forbidden`.
  - `POST /message` requires `Content-Type: application/json` and the active stream's cryptographically random 16-byte hex `sessionId`.
  - Request headers are bounded to `16 KiB` and JSON-RPC request bodies to `16 MiB`.
- **Raw packets disabled by default**: The `bot_raw_packet` MCP tool is disabled by default (`raw_packet: false`) and is only exposed for execution when `--allow-raw-packets` is explicitly passed on the command line.
- **Offline mode & lifecycle cleanup**: `bloodcraft mcp` runs bots in offline mode only (up to `--max-bots`, hard-capped at `16`) and terminates every active bot when the MCP client disconnects.

### 2. Daemon Control Socket (`bloodcraft daemon`)

- By default, `bloodcraft daemon` listens on `~/.bloodcraft/daemon.sock` inside a `0700` directory created by `bloodcraft`.
- When `--socket PATH` is specified, the daemon verifies that only the owning user can reach the socket or its parent directory (`only_owner_reaches`), and validates the peer process's effective UID via OS socket credentials (`same_user`) on every connection.

### 3. Account Verification (`bloodcraft login`)

- `bloodcraft login` performs a Microsoft OAuth2 device-code flow solely to verify an account and print its player name and UUID.
- **No credentials or tokens are written to disk**: `access_token` and `refresh_token` are held in linear `Secret` buffers and overwritten in memory via `KeyWiper` before the command returns (`token_saved: false`).
- `bloodcraft connect --auth microsoft` is not implemented and returns exit code `3` (`not_implemented`); live bot commands (`connect`, `daemon`, `mcp`) operate in offline mode.

### 4. Wire Recordings and Replay (`bloodcraft record` / `bloodcraft replay`)

- **Transcript sensitivity**: A trace file written by `bloodcraft record` captures raw server wire frames, which include server chat messages and player names mentioned during the session. Treat recordings as conversation transcripts and do not share them where you would not share the underlying chat.
- **Untrusted trace parsing**: `bloodcraft replay` treats `--trace PATH` as untrusted input. Before reading, it checks the file size against the `64 MiB` ceiling (`TRACE_FILE_MAX_BYTES`), validates the 16-byte header (`BCTR` magic, format version `3`, and whole-body IEEE CRC-32 checksum), and enforces per-record tag (`1..5`) and payload length limits before allocating memory.

### 5. Shared Memory Channels (`McShmChannel`)

- POSIX shared-memory channels (`MCB2` magic, `MCBOT_SHM_ABI_VERSION`, `384`-byte header) validate magic, ABI version, header size, and segment geometry on `open()`, refusing mismatched or tampered headers with explicit error codes (`BAD_MAGIC`, `BAD_VERSION`, `BAD_SIZE`).

### 6. Clean-Room Assets and `--assets-dir`

- The BloodCraft repository, release binaries, Python wheels, render plugin, and Docker images contain zero Mojang copyrighted textures, `client.jar`, sounds, or `.minecraft` assets.
- `--assets-dir` (for optional Tier 2 render block overrides) is strictly opt-in for operator-supplied local PNG files and rejects any path containing a `..` segment at both the CLI boundary (`exit 2`) and inside the plugin (`MCBOT_RENDER_BAD_ARGUMENT`).

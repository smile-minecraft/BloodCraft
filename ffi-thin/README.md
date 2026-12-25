# ffi-thin

The only non-Blood code in BloodCraft, and deliberately the smallest part of
it: a C11 boundary that exposes OS symbols and nothing else.

- `include/mcbot.h` - ABI revision and version strings.
- `include/mcbot_shm.h` - the versioned shared-memory channel (`McShmChannel`):
  one 320-byte header and two u64 rings, `obs` (creator -> peer) and `act`
  (peer -> creator), each single-producer/single-consumer with C11
  acquire/release counters. The header states what the ordering does and does
  not guarantee; `tests/shm-poc` is the second implementation that keeps the
  layout honest.
- `include/mcbot_crypto.h`, `include/mcbot_tls.h` - the online login's crypto and
  its verified TLS connections, both forwarded to the system's OpenSSL, which is
  bound at run time. See "Trust model" below.
- `src/mcbot_version.c`, `src/mcbot_shm.c` - the implementations (no allocator,
  no global state beyond a static handle table, no BloodCraft business logic).

Rules for anything added here:

1. Fixed-width integers only. No strings, slices, structs or allocators cross
   the boundary, so there is nothing to keep in sync about layout or encodings.
2. A handle is an index into this process's table; `0` means none, and a
   negative result is a small code, never an OS errno.
3. The caller destroys what it created, exactly once.
4. Public symbols must be declared in one of these headers:
   `scripts/check-dep-matrix.py` refuses a Blood `extern service` binding to a
   symbol the headers do not declare.

`make ffi-thin-lib` compiles the sources with `clang -Wall -Wextra -Werror` and
publishes `libmcbot.a` next to the packages that link it (`mc_core`, `mc_cli`),
because Blood only links archives that live inside the package declaring the
`ffi` block. `make c-warnings` is the gate, and `docs/blood-notes.md` records
what a sandboxed build cannot test (`shm_open` is refused there).
`make ffi-thin-dylib` builds the same objects as a shared library for the
ctypes peer in `tests/shm-poc`.

## Trust model of the TLS connections

`mcbot_tls_open()` hands out a handle only for a peer whose certificate chain,
validity dates and host name have been verified over TLS 1.2 or 1.3. There is no
way to turn a check off, only a way to choose the trust roots.

- **Which libssl.** The one next to the libcrypto that `mcbot_crypto` bound, and
  only if it resolved to that same loaded libcrypto. `MCBOT_CRYPTO_LIB` therefore
  pins both. OpenSSL 3.0 or later is required: that is where libssl can be told to
  clear received plaintext from its own buffers.
- **Which roots.** One PEM file: the caller's, or else the first that exists of
  OpenSSL's own default and the usual places on Debian, Fedora, openSUSE and
  macOS. With Homebrew's OpenSSL that is Mozilla's bundle from `ca-certificates`.
  Without any the connection is refused before the name is looked up.
- **What that leaves out.** The macOS Keychain is not consulted, so a root an
  administrator installed or distrusted there has no effect here; behind a proxy
  that re-signs TLS, name its root file explicitly. `SSL_CERT_FILE` and
  `SSL_CERT_DIR` are ignored. Revocation (OCSP, CRL) is not checked.
- **What is cleared.** libssl's record buffers, which `make auth-tls` proves by
  searching every block OpenSSL frees. Buffers the caller passes in are the
  caller's; the kernel's socket buffers only ever hold ciphertext.

`make auth-tls` tests all of this against TLS servers on 127.0.0.1.

# ffi-thin

The only non-Blood code in BloodCraft, and deliberately the smallest part of
it: a C11 boundary that exposes OS symbols and nothing else.

- `include/mcbot.h` - ABI revision and version strings.
- `include/mcbot_shm.h` - a fixed-size ring of u64 words in a shared mapping.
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

# mcbot-sdk (Phase 0 skeleton)

The Python side of BloodCraft talks to the native side through exactly two
headers:

- `ffi-thin/include/mcbot.h` - the version and ABI facade;
- `ffi-thin/include/mcbot_shm.h` - the u64 shared-memory ring.

Nothing else is imported, read or re-implemented here. No Blood source is
touched, and `libmcbot` is not loaded yet: the ring binding arrives in phase 3
together with the three `provide` modes. What exists today is the contract,
plus a test that fails the moment the headers and the Python constants drift.

    PYTHONPATH=sdk/python/src python3 -m unittest discover -s sdk/python/tests -t sdk/python/tests

`make unittest` sets `PYTHONPATH` for both suites, so prefer it. The SDK is
not installed into the interpreter: it is imported straight from `src/`, which
is also what the packaging metadata declares.

The test locates the checkout by walking up to the directory that contains
`ffi-thin/`, so it also runs from an installed copy inside the repository.

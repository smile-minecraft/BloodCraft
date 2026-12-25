# bloodcraft-sdk

Python SDK for BloodCraft's ffi-thin shared-memory ABI. The package mirrors
only the two native headers:

- `ffi-thin/include/mcbot.h` - the version and ABI facade;
- `ffi-thin/include/mcbot_shm.h` - the versioned u64 shared-memory channel.

Every counter, ring reservation, wait, commit, acquire and release goes
through `libmcbot` (`make ffi-thin-dylib` builds `build/ffi-thin/libmcbot`);
Python never implements the ordering itself. The layout constants live in
`bloodcraft_sdk.abi` and are checked against the header and the compiled library by
`tests/sdk/test_header_contract.py`, so the Python mirror and the C
structs cannot drift independently.

## Install

```sh
python -m pip install ./sdk/python            # or: uv pip install ./sdk/python
```

From a built wheel (the release artifact, which carries `libmcbot` inside the
package so nothing else has to be installed):

```sh
python -m pip install dist/bloodcraft_sdk-<version>-py3-none-<platform>.whl
```

A wheel install needs no checkout, no build directory and no C toolchain.
`default_library_path()` resolves in this order:

1. `$BLOODCRAFT_LIBRARY`, when set - an explicit decision always wins;
2. the wheel's own `bloodcraft_sdk/lib/libmcbot.<ext>`, which is why an installed
   wheel needs nothing else;
3. `build/ffi-thin/libmcbot.<ext>` above the package, for a checkout.

Because the bundled copy is checked before the checkout, a machine that has
both a wheel and a checkout never runs the checkout's library by accident. The
wheel also carries `mcbot.h` and `mcbot_shm.h` under `bloodcraft_sdk/include/`, so
the ABI the SDK mirrors travels with it.

Runtime dependencies are `numpy`, `torch` and `gymnasium`. Importing
`bloodcraft_sdk` for the ABI constants still needs only the standard library: the
numpy/torch/gymnasium pieces are re-exported lazily.

## Public API

Low-level channel (no numpy/torch required):

- `bloodcraft_sdk.abi` - all `MCBOT_SHM_*` constants, word indexes, field offsets,
  selectors, result codes and fixed-point scales.
- `bloodcraft_sdk.load_library(path=None)` / `ShmLibrary` - ctypes binding of every
  `mcbot_shm_*` entry point. Resolution order: explicit path,
  `$BLOODCRAFT_LIBRARY`, then `build/ffi-thin/libmcbot.{dylib,so}` above the checkout.
- `bloodcraft_sdk.ShmChannel` - one mapped channel:
  - `ShmChannel.create(token, obs_slots, act_slots)` (the creator: obs producer,
    act consumer, control writer);
  - `ShmChannel.attach(token, timeout_ms=20000)` (the peer: obs consumer, act
    producer). Retries `NO_SEGMENT` and `NOT_PUBLISHED` until the creator
    publishes the header; every other code is raised immediately as
    `ShmError`;
  - `reserve(ring, timeout_ms=...)`, `put_word`, `commit`, `abort`;
  - `ready`, `consume_address`, `consume_word`, `release`;
  - `wait_ready`, `wait_space`, `heartbeat`, `control_snapshot`,
    `record_control`.

Zero-copy views (`bloodcraft_sdk.zerocopy`):

- `observation_view(address)` - `numpy.frombuffer` over a ctypes array that
  wraps the shared-memory address: a zero-copy `uint64` view of the 152-word
  frame.
- `observation_tensor(address, dtype="int64")` - `torch.from_numpy` over that
  view: zero-copy, `tensor.data_ptr()` is the mapped slot address. (u64 has no
  zero-copy torch storage, so the int64 overlay is the default.)
- `action_view(address)`, `action_tensor(address)` - the same for the 16-word
  action frame.

Frame decoding and encoding:

- `ObservationView(words)` - zero-copy sub-views (`goal_embedding`,
  `entity_view`, `cluster_view`), typed scalar properties and `features()`,
  the owned float32 vector of shape `(131,)` the gymnasium space is declared
  over (own scalars, own flag bits, dimension, goal embedding, counts, 8
  entities x 6, 8 clusters x 6; goal embedding entries past `goal_dims` and
  rows past `entity_count`/`cluster_count` are masked to zero).
- `Action` - the `McActionFrame` dataclass; `to_words()`/`from_words()`,
  `safe_default(seq=, tick_ms=)`, `from_space_action(sample, seq=, tick_ms=)`.

gymnasium:

- `BloodCraftEnv(token, mode="live" | "train", ...)` - policy peer as an
  `gymnasium.Env`:
  - observation space: `Box(-inf, inf, (131,), float32)`;
  - action space: `Dict(move Box(2), look Box(2), buttons MultiBinary(8),
    action_code Discrete(10), hotbar_slot Discrete(9))`;
  - `live`: answers the core clock at 20 Hz; keeps only the newest waiting
    observation (older ones are drained and counted in `info["dropped"]`), and
    spins on the non-blocking ready poll by default so the action round trip
    stays under the 1 ms budget (`live_spin=False` switches to short C wait
    slices);
  - `train`: super-realtime and deterministic; consumes every frame in strict
    `seq` order with no wall-clock dropping (a sequence gap raises
    `ShmProtocolError`), no pacing. The policy spins on the non-blocking ready
    poll for at most `TRAIN_SPIN_BUDGET_S` (2 ms) before falling back to
    bounded C wait slices, so back-to-back ticks avoid the C wait poll-backoff
    sleep (`live_spin=False` uses bounded waits only);
  - terminal/truncation: `terminated` when `OWN_DEAD` is set in the newest
    observation, `truncated` when `max_steps` is reached. Reward is the health
    delta in units plus a +0.01 survival bonus, or -1.0 on death.
  - helpers: `control_snapshot()`, `last_action`, `last_raw_words()`,
    `last_frame_tensor()`.
- `BloodCraftVectorEnv(env_fns)` - synchronous `gymnasium.vector.VectorEnv` over
  one `BloodCraftEnv` per factory (one token per env, at least one). Follows the
  gymnasium 1.x contract: `observation_space`/`action_space` are the batched
  spaces (`(num_envs, 131)` and the batched `Dict`), `info` is a dictionary
  of batched arrays with a boolean `_<key>` mask per key (not the pre-0.25
  list of dicts), autoreset is `AutoresetMode.NEXT_STEP` (recorded in
  `metadata["autoreset_mode"]`: the terminating/truncating step reports its
  final observation and flag, and the *next* step resets that sub-env with
  reward 0 and both flags False), `close()` closes every sub-env, and a
  failed constructor closes the sub-envs it already built before re-raising.

## Modes and the core counterpart

Both env modes expect a core on the other side of the channel that publishes
observations and consumes actions exactly like `mc_core.core_tick` (heartbeat,
obs publish, bounded wait for the matching action sequence in the act ring,
safe default on deadline, control block counters). The built `bloodcraft` binary
today only exposes the fixed `--shm-roundtrip` stress loop; it has no general
live/training channel driver. For that reason the tests and the benchmark
drive against `tests/sdk/core_peer.py`, an independent reference core
process that performs the same C ABI call sequence and deterministic
observations.

Honest limitation: `core_peer.py` is a simulated counterpart. It fills the
whole deterministic observation frame itself (own state, entities, clusters,
goal embedding), while the real Blood `mc_core.write_observation` currently
writes only the meta fields - `seq`, `tick_ms`, `entity_count`,
`cluster_count`, `goal_dims`, `goal_hash` and the reserved words - and leaves
the gameplay fields to the caller's `frame_put()` calls between
`frame_reserve()` and `frame_commit()`. Passing these tests therefore shows
the SDK works against the ABI contract, not that the current Blood core
populates gameplay fields on its own.

## Tests and benchmark

```sh
make sdk-check    # header + libmcbot layout contract (no shared memory)
make sdk-test     # full suite: needs an interpreter with numpy/torch/gymnasium and shm_open
make sdk-bench    # 20 Hz round-trip latency: p95 must stay under 1 ms
```

Override `SDK_PYTHON` (default `$(PYTHON)`) to point at the interpreter that
has the runtime dependencies. `make sdk-test` sets `BLOODCRAFT_REQUIRE_SHM=1` so a
refusing sandbox fails instead of skipping. The benchmark can also be run
directly:

```sh
SDK_PYTHON/bin/python tests/sdk/bench_latency.py --ticks 200 --hz 20 --threshold-us 1000
```

It prints one JSON line with p50/p95/p99/max round-trip latency in
microseconds (measured from the core's observation commit returning to the
core seeing the matching action frame) and exits non-zero if p95 >= 1 ms.

The C header ABI contract test also runs directly:

```sh
PYTHONPATH=sdk/python/src python3 -m unittest discover -s sdk/python/tests -t sdk/python/tests
```

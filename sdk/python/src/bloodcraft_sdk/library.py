"""ctypes bindings for ffi-thin's libmcbot shared-memory entry points.

Every counter, head/tail advance, acquire and release happens inside the C
library through these symbols; Python never reads or writes an atomic counter
itself. The bindings mirror ffi-thin/include/mcbot_shm.h one function at a
time, with fixed argument types so no call site guesses an arity.
"""

from __future__ import annotations

import ctypes
import os
import pathlib
import sys

from . import abi


class ShmError(RuntimeError):
    """A channel call was refused; the code is one of the MCBOT_SHM_* codes."""

    def __init__(self, what: str, code: int):
        super().__init__(f"{what} failed with {abi.code_name(code)} ({code})")
        self.what = what
        self.code = code


class ShmTimeoutError(TimeoutError):
    """A bounded wait expired before the ring or the peer produced anything."""


def library_name() -> str:
    """The file name ffi-thin's shared library has on this platform."""
    if sys.platform == "darwin":
        suffix = ".dylib"
    elif sys.platform.startswith("win"):
        suffix = ".dll"
    else:
        suffix = ".so"
    return "libmcbot" + suffix


def bundled_library_path() -> pathlib.Path | None:
    """The library a wheel installs inside the package, if this is one.

    `make package` puts libmcbot under `bloodcraft_sdk/lib/`, so an installed wheel
    needs no environment variable, no build directory and no C toolchain to
    reach the ABI.
    """
    candidate = pathlib.Path(__file__).resolve().parent / "lib" / library_name()
    return candidate if candidate.is_file() else None


def default_library_path() -> pathlib.Path:
    """Locate libmcbot: $BLOODCRAFT_LIBRARY, then the wheel, then build/ffi-thin.

    Every answer is absolute. A relative `$BLOODCRAFT_LIBRARY` is resolved here
    rather than left to the loader: `ctypes.CDLL` treats a string without a
    slash as a library name and searches the system paths, so the file this
    function checks and the file that would be loaded could differ.
    """
    override = os.environ.get("BLOODCRAFT_LIBRARY")
    if override:
        return pathlib.Path(override).expanduser().resolve()
    bundled = bundled_library_path()
    if bundled is not None:
        return bundled
    name = library_name()
    current = pathlib.Path(__file__).resolve()
    for candidate in [current.parent, *current.parents]:
        library = candidate / "build" / "ffi-thin" / name
        if library.is_file():
            return library
    raise FileNotFoundError(
        "libmcbot shared library not found; install the bloodcraft_sdk wheel, "
        "run 'make ffi-thin-dylib' in a checkout, or set BLOODCRAFT_LIBRARY"
    )


class ShmLibrary:
    """Every mcbot_shm_* entry point, bound on one loaded library."""

    def __init__(self, path: pathlib.Path | str | None = None):
        # resolve() so the file that is checked with is_file() is the file that
        # ctypes loads: a bare name would go through the loader's search path,
        # where a different libmcbot of the same name could answer instead.
        self.path = (
            pathlib.Path(path).expanduser().resolve()
            if path is not None
            else default_library_path().resolve()
        )
        if not self.path.is_file():
            raise ShmError("load " + str(self.path), abi.IO)
        self.lib = ctypes.CDLL(str(self.path))
        self._bind()

    def _bind(self) -> None:
        u64 = ctypes.c_uint64
        i64 = ctypes.c_int64
        u32 = ctypes.c_uint32
        i32 = ctypes.c_int32
        sigs = {
            # introspection
            "mcbot_shm_magic": (u32, []),
            "mcbot_shm_channel_abi_version": (u32, []),
            "mcbot_shm_header_bytes": (u64, []),
            "mcbot_shm_channel_size": (u64, []),
            "mcbot_shm_observation_size": (u64, []),
            "mcbot_shm_action_size": (u64, []),
            "mcbot_shm_observation_words": (u64, []),
            "mcbot_shm_action_words": (u64, []),
            "mcbot_shm_control_words": (u64, []),
            "mcbot_shm_max_object_bytes": (u64, []),
            "mcbot_shm_offset": (i64, [i32]),
            "mcbot_shm_observation_offset": (i64, [u32]),
            "mcbot_shm_action_offset": (i64, [u32]),
            "mcbot_shm_control_offset": (i64, [u32]),
            # lifecycle
            "mcbot_shm_process_token": (u64, [u32]),
            "mcbot_shm_monotonic_ms": (u64, []),
            "mcbot_shm_create": (u64, [u64, u64, u64]),
            "mcbot_shm_open": (u64, [u64]),
            "mcbot_shm_destroy": (i32, [i64]),
            "mcbot_shm_unlink": (i32, [u64]),
            "mcbot_shm_last_error": (i32, []),
            "mcbot_shm_status": (i32, [i64]),
            "mcbot_shm_live_channels": (u64, []),
            "mcbot_shm_capacity": (u64, [i64, i32]),
            "mcbot_shm_base_address": (u64, [i64]),
            # rings
            "mcbot_shm_produce_reserve": (i32, [i64, i32]),
            "mcbot_shm_produce_address": (u64, [i64, i32]),
            "mcbot_shm_produce_put": (i32, [i64, i32, u32, u64]),
            "mcbot_shm_produce_commit": (i32, [i64, i32]),
            "mcbot_shm_produce_abort": (i32, [i64, i32]),
            "mcbot_shm_consume_ready": (i32, [i64, i32]),
            "mcbot_shm_consume_address": (u64, [i64, i32]),
            "mcbot_shm_consume_get": (u64, [i64, i32, u32]),
            "mcbot_shm_consume_release": (i32, [i64, i32]),
            "mcbot_shm_wait": (i32, [i64, i32, i32, u64]),
            # control block
            "mcbot_shm_heartbeat": (i32, [i64, u64]),
            "mcbot_shm_control_begin": (i32, [i64]),
            "mcbot_shm_control_put": (i32, [i64, u32, u64]),
            "mcbot_shm_control_commit": (i32, [i64]),
            "mcbot_shm_control_get": (u64, [i64, u32]),
            "mcbot_shm_control_snapshot": (i32, [i64, ctypes.POINTER(u64)]),
        }
        for name, (restype, argtypes) in sigs.items():
            fn = getattr(self.lib, name)
            fn.restype = restype
            fn.argtypes = argtypes

    # -- introspection --------------------------------------------------------

    def magic(self) -> int:
        return self.lib.mcbot_shm_magic()

    def abi_version(self) -> int:
        return self.lib.mcbot_shm_channel_abi_version()

    def header_bytes(self) -> int:
        return self.lib.mcbot_shm_header_bytes()

    def channel_size(self) -> int:
        return self.lib.mcbot_shm_channel_size()

    def observation_size(self) -> int:
        return self.lib.mcbot_shm_observation_size()

    def action_size(self) -> int:
        return self.lib.mcbot_shm_action_size()

    def observation_words(self) -> int:
        return self.lib.mcbot_shm_observation_words()

    def action_words(self) -> int:
        return self.lib.mcbot_shm_action_words()

    def control_words(self) -> int:
        return self.lib.mcbot_shm_control_words()

    def max_object_bytes(self) -> int:
        return self.lib.mcbot_shm_max_object_bytes()

    def monotonic_ms(self) -> int:
        return self.lib.mcbot_shm_monotonic_ms()

    def live_channels(self) -> int:
        return self.lib.mcbot_shm_live_channels()

    def _selector(self, mapping: dict, field: str | int) -> int:
        if isinstance(field, int):
            return field
        if field not in mapping:
            raise KeyError(f"unknown field {field!r}")
        return mapping[field]

    def observation_offset(self, field: str | int) -> int:
        if isinstance(field, str) and field not in abi.OBS_FIELD_SELECTORS:
            raise KeyError(f"unknown observation field {field!r}")
        selector = abi.OBS_FIELD_SELECTORS[field] if isinstance(field, str) else field
        return self.lib.mcbot_shm_observation_offset(selector)

    def action_offset(self, field: str | int) -> int:
        if isinstance(field, str) and field not in abi.ACT_FIELD_SELECTORS:
            raise KeyError(f"unknown action field {field!r}")
        selector = abi.ACT_FIELD_SELECTORS[field] if isinstance(field, str) else field
        return self.lib.mcbot_shm_action_offset(selector)

    def channel_offset(self, field: str | int) -> int:
        if isinstance(field, str):
            if field not in abi.CHANNEL_FIELDS:
                raise KeyError(f"unknown channel field {field!r}")
            selector = abi.CHANNEL_FIELDS[field][0]
        else:
            selector = field
        return self.lib.mcbot_shm_offset(selector)

    def control_offset(self, field: str | int) -> int:
        if isinstance(field, str):
            if field not in abi.CONTROL_FIELDS:
                raise KeyError(f"unknown control field {field!r}")
            selector = abi.CONTROL_FIELDS[field]
        else:
            selector = field
        return self.lib.mcbot_shm_control_offset(selector)

    # -- lifecycle ------------------------------------------------------------

    def process_token(self, salt: int = 0) -> int:
        return self.lib.mcbot_shm_process_token(salt & 0xFFFFFFFF)

    def create(self, token: int, obs_slots: int, act_slots: int) -> int:
        return self.lib.mcbot_shm_create(token, obs_slots, act_slots)

    def open(self, token: int) -> int:
        return self.lib.mcbot_shm_open(token)

    def destroy(self, channel: int) -> int:
        return self.lib.mcbot_shm_destroy(channel)

    def unlink(self, token: int) -> int:
        return self.lib.mcbot_shm_unlink(token)

    def last_error(self) -> int:
        return self.lib.mcbot_shm_last_error()

    # -- channel facts --------------------------------------------------------

    def status(self, channel: int) -> int:
        return self.lib.mcbot_shm_status(channel)

    def capacity(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_capacity(channel, ring)

    def base_address(self, channel: int) -> int:
        return self.lib.mcbot_shm_base_address(channel)

    # -- rings ----------------------------------------------------------------

    def produce_reserve(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_reserve(channel, ring)

    def produce_address(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_address(channel, ring)

    def produce_put(self, channel: int, ring: int, word: int, value: int) -> int:
        return self.lib.mcbot_shm_produce_put(channel, ring, word, value & abi.UINT64_MASK)

    def produce_commit(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_commit(channel, ring)

    def produce_abort(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_produce_abort(channel, ring)

    def consume_ready(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_consume_ready(channel, ring)

    def consume_address(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_consume_address(channel, ring)

    def consume_get(self, channel: int, ring: int, word: int) -> int:
        return self.lib.mcbot_shm_consume_get(channel, ring, word)

    def consume_release(self, channel: int, ring: int) -> int:
        return self.lib.mcbot_shm_consume_release(channel, ring)

    def wait(self, channel: int, ring: int, what: int, timeout_ms: int) -> int:
        return self.lib.mcbot_shm_wait(channel, ring, what, max(0, int(timeout_ms)))

    # -- control block --------------------------------------------------------

    def heartbeat(self, channel: int, tick: int) -> int:
        return self.lib.mcbot_shm_heartbeat(channel, tick)

    def control_begin(self, channel: int) -> int:
        return self.lib.mcbot_shm_control_begin(channel)

    def control_put(self, channel: int, field: str | int, value: int) -> int:
        selector = self._selector(abi.CONTROL_FIELDS, field)
        return self.lib.mcbot_shm_control_put(channel, selector, value & abi.UINT64_MASK)

    def control_commit(self, channel: int) -> int:
        return self.lib.mcbot_shm_control_commit(channel)

    def control_get(self, channel: int, field: str | int) -> int:
        selector = self._selector(abi.CONTROL_FIELDS, field)
        return self.lib.mcbot_shm_control_get(channel, selector)

    def control_snapshot(self, channel: int) -> tuple[int, dict[str, int]]:
        """One sequence-locked read of the whole control block."""
        out = (ctypes.c_uint64 * abi.CONTROL_WORDS)()
        code = self.lib.mcbot_shm_control_snapshot(channel, out)
        snapshot = {
            name: int(out[index])
            for name, index in abi.CONTROL_FIELDS.items()
        }
        return code, snapshot


def load_library(path: pathlib.Path | str | None = None) -> ShmLibrary:
    """Load ffi-thin's channel library with every entry point bound."""
    return ShmLibrary(path)

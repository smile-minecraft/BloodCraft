"""bloodcraft-sdk: the Python view of BloodCraft's ffi-thin ABI.

The headers are the single source of truth: this package mirrors the ABI
revision in mcbot.h and the shared-memory ABI revision in mcbot_shm.h so a
mismatch is a failing test rather than a runtime surprise. The shared-memory
SDK (ctypes binding, channel wrapper, zero-copy numpy/torch views and the
gymnasium environments) lives in the submodules and is re-exported lazily, so
importing bloodcraft_sdk for the headers and constants never pulls in numpy, torch
or gymnasium and stays importable with the standard library alone.
"""

from __future__ import annotations

import pathlib
import re

ABI_HEADER_NAME = "mcbot.h"
SHM_ABI_HEADER_NAME = "mcbot_shm.h"

# Mirrors of #define MCBOT_ABI_VERSION / #define MCBOT_SHM_ABI_VERSION.
ABI_VERSION = 1
SHM_ABI_VERSION = 1

# Mirror of #define MCBOT_SHM_MAX_SLOTS.
SHM_MAX_SLOTS = 1048576

MACRO_PATTERN = r"^\s*#\s*define\s+{name}\s+(\d+)\s*$"


def find_checkout(start: pathlib.Path | None = None) -> pathlib.Path:
    """Walks up until the directory that owns ffi-thin/ is found."""
    current = (start or pathlib.Path(__file__)).resolve()
    for candidate in [current, *current.parents]:
        if (candidate / "ffi-thin" / "include" / ABI_HEADER_NAME).is_file():
            return candidate
    raise FileNotFoundError("could not locate the checkout: no ffi-thin/include/mcbot.h above this file")


def read_macro(header: pathlib.Path, name: str) -> int:
    """Reads one integer #define out of a header."""
    pattern = re.compile(MACRO_PATTERN.format(name=re.escape(name)), re.MULTILINE)
    match = pattern.search(header.read_text(encoding="utf-8"))
    if match is None:
        raise KeyError(f"{header} does not define {name}")
    return int(match.group(1))


#: Heavy symbols resolved on first access so the stdlib-only import stays intact.
_LAZY_EXPORTS = {
    "token_from_name": ("bloodcraft_sdk.abi", "token_from_name"),
    "ShmLibrary": ("bloodcraft_sdk.library", "ShmLibrary"),
    "ShmError": ("bloodcraft_sdk.library", "ShmError"),
    "ShmTimeoutError": ("bloodcraft_sdk.library", "ShmTimeoutError"),
    "load_library": ("bloodcraft_sdk.library", "load_library"),
    "default_library_path": ("bloodcraft_sdk.library", "default_library_path"),
    "ShmChannel": ("bloodcraft_sdk.channel", "ShmChannel"),
    "ObservationView": ("bloodcraft_sdk.observation", "ObservationView"),
    "FEATURE_DIM": ("bloodcraft_sdk.observation", "FEATURE_DIM"),
    "Action": ("bloodcraft_sdk.action", "Action"),
    "BloodCraftEnv": ("bloodcraft_sdk.env", "BloodCraftEnv"),
    "BloodCraftVectorEnv": ("bloodcraft_sdk.env", "BloodCraftVectorEnv"),
    "make_action_space": ("bloodcraft_sdk.env", "make_action_space"),
    "make_observation_space": ("bloodcraft_sdk.env", "make_observation_space"),
    "default_action": ("bloodcraft_sdk.env", "default_action"),
    "LIVE": ("bloodcraft_sdk.env", "LIVE"),
    "TRAIN": ("bloodcraft_sdk.env", "TRAIN"),
}

__all__ = [
    "ABI_HEADER_NAME",
    "ABI_VERSION",
    "SHM_ABI_HEADER_NAME",
    "SHM_ABI_VERSION",
    "SHM_MAX_SLOTS",
    "find_checkout",
    "read_macro",
    *_LAZY_EXPORTS.keys(),
]


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    module = __import__(module_name, fromlist=[attribute])
    value = getattr(module, attribute)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_LAZY_EXPORTS))

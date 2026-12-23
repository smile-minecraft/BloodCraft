"""mcbot-sdk: the Python view of BloodCraft's ffi-thin ABI.

Phase 0 keeps this module deliberately empty of behaviour. It mirrors the two
values the native side owns - the ABI revision in `mcbot.h` and the shared
memory ABI revision in `mcbot_shm.h` - so a mismatch is a failing test rather
than a runtime surprise.

The headers are the single source of truth; `sdk/python/tests/test_abi_contract.py`
reads them out of the checkout and compares.
"""

from __future__ import annotations

import pathlib
import re

__all__ = [
    "ABI_HEADER_NAME",
    "ABI_VERSION",
    "SHM_ABI_HEADER_NAME",
    "SHM_ABI_VERSION",
    "SHM_MAX_SLOTS",
    "find_checkout",
    "read_macro",
]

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

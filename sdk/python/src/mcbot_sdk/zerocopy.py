"""Zero-copy views over shared-memory frames.

mcbot_shm_consume_address() and mcbot_shm_produce_address() hand out the
address of the slot inside the mapped segment. This module turns that address
into a numpy array with numpy.frombuffer over a ctypes array that wraps the
address (no intermediate bytes, no copy) and into a torch tensor with
torch.from_numpy (shares the same storage). The address the numpy array
reports and the address torch reports are the shared-memory address returned by
the C library; tests/phase3-sdk/test_zero_copy.py asserts exactly that.

numpy and torch are imported inside the functions so the layout-only modules
stay importable with the standard library alone.
"""

from __future__ import annotations

import ctypes

from . import abi

#: ctypes array types keyed by word count, built once instead of per view.
_WORD_ARRAY_TYPES: dict[int, type] = {}


def _word_array_type(words: int):
    array_type = _WORD_ARRAY_TYPES.get(words)
    if array_type is None:
        array_type = ctypes.c_uint64 * words
        _WORD_ARRAY_TYPES[words] = array_type
    return array_type


def _words_buffer(address: int, words: int):
    if address <= 0:
        raise ValueError(f"shared-memory address must be positive, got {address:#x}")
    return _word_array_type(words).from_address(address)


def map_words(address: int, words: int, dtype: str = "uint64"):
    """A zero-copy numpy view of words u64 words starting at address."""
    import numpy as np

    buffer = _words_buffer(address, words)
    array = np.frombuffer(buffer, dtype=np.dtype(dtype))
    if not array.flags.writeable:
        # The mapping is MAP_SHARED and the ctypes buffer is writable; guard
        # against numpy conservatively clearing the flag on some builds.
        try:
            array.setflags(write=True)
        except ValueError as problem:  # pragma: no cover - defensive
            raise RuntimeError(f"shared-memory view at {address:#x} is not writable") from problem
    return array


def observation_view(address: int):
    """Zero-copy uint64 view of the 152-word McObservationFrame at address."""
    return map_words(address, abi.OBS_WORDS, "uint64")


def action_view(address: int):
    """Zero-copy uint64 view of the 16-word McActionFrame at address."""
    return map_words(address, abi.ACT_WORDS, "uint64")


def _tensor_from_address(address: int, words: int, dtype: str):
    import numpy as np
    import torch

    np_dtype = np.dtype(dtype)
    if np_dtype == np.dtype("uint64"):
        raise ValueError("torch has no zero-copy uint64 tensor storage; use 'int64' or 'float32'")
    array = map_words(address, words, dtype)
    tensor = torch.from_numpy(array)
    if tensor.data_ptr() != address:  # pragma: no cover - would mean a copy happened
        raise RuntimeError(
            f"torch.from_numpy copied the frame: data_ptr={tensor.data_ptr():#x}, mapping={address:#x}"
        )
    return tensor


def observation_tensor(address: int, dtype: str = "int64"):
    """Zero-copy torch tensor over the McObservationFrame at address.

    The default int64 view reinterprets the u64 words without conversion, so
    tensor.data_ptr() equals the shared-memory address of the slot.
    """
    return _tensor_from_address(address, abi.OBS_WORDS, dtype)


def action_tensor(address: int, dtype: str = "int64"):
    """Zero-copy torch tensor over the McActionFrame at address."""
    return _tensor_from_address(address, abi.ACT_WORDS, dtype)


def observation_int64_view(address: int):
    """Zero-copy int64 numpy view over the observation frame at address."""
    return map_words(address, abi.OBS_WORDS, "int64")


def action_int64_view(address: int):
    """Zero-copy int64 numpy view over the action frame at address."""
    return map_words(address, abi.ACT_WORDS, "int64")

"""Zero-copy proof: numpy views and torch tensors point into mapped ring slots.

The creator and the peer are two handles on the same segment, each with its
own mmap: the slot each side sees is at a different virtual address, so the
proof is not address equality between the two. It is:

* the pointer a view reports (numpy __array_interface__ data / torch
data_ptr()) equals the slot address the producer or consumer handle was handed
  for that frame;
* that slot address is the ring payload offset from the ABI plus
  (slot index % capacity) * frame bytes, computed from the header counters the
  C side advanced, inside that handle's own mapping bounds;
* a write through one mapping is visible through the other mapping's view
  with no copy call in between (the two mappings alias the same pages).
"""

from __future__ import annotations

import ctypes
import os
import pathlib
import subprocess
import sys
import time
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import numpy as np
import torch

import support
from bloodcraft_sdk import abi
from bloodcraft_sdk.action import Action
from bloodcraft_sdk.channel import ShmChannel
from bloodcraft_sdk.library import ShmError, load_library
from bloodcraft_sdk.observation import ObservationView
from bloodcraft_sdk import zerocopy


def array_address(array) -> int:
    return int(array.__array_interface__["data"][0])


@support.requires_shm
class ZeroCopyObservationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def setUp(self) -> None:
        self.token = support.fresh_token(self.library)
        self.creator = ShmChannel.create(self.token, 4, 4, library=self.library)
        self.peer = ShmChannel.attach(self.token, timeout_ms=5000, library=self.library)

    def tearDown(self) -> None:
        self.peer.close()
        self.creator.close()

    @staticmethod
    def _slot_address(channel, ring: int, index: int, frame_bytes: int) -> int:
        """The slot address the ABI promises for absolute index on this handle."""
        if ring == abi.RING_OBS:
            payload = channel.base_address + channel.obs_offset
            slots = channel.obs_slots
        else:
            payload = channel.base_address + channel.act_offset
            slots = channel.act_slots
        return payload + (index % slots) * frame_bytes

    def test_observation_numpy_and_torch_share_the_mapped_address(self) -> None:
        head_before = self.creator.header_field("obs_head")
        tail_before = self.peer.header_field("obs_tail")
        address = self.creator.reserve(abi.RING_OBS)
        self.assertEqual(
            address,
            self._slot_address(self.creator, abi.RING_OBS, head_before, abi.OBSERVATION_BYTES),
            "producer slot is the head slot inside the creator's own mapping",
        )
        self.assertTrue(self.creator.contains_address(address), "produced slot outside mapping")
        self.assertEqual(address % 8, 0, "u64 slot must be 8-byte aligned")
        self.assertGreaterEqual(address, self.creator.base_address + self.creator.obs_offset)
        self.assertLessEqual(
            address + abi.OBSERVATION_BYTES, self.creator.base_address + self.creator.act_offset
        )

        words = np.zeros(abi.OBS_WORDS, dtype=np.uint64)
        words[abi.OBS_WORD_SEQ] = 17
        words[abi.OBS_WORD_TICK_MS] = 123456
        words[abi.OBS_WORD_HEALTH_MILLI] = (-5000) & abi.UINT64_MASK
        for index in range(abi.OBS_WORDS):
            if index not in (
                abi.OBS_WORD_SEQ,
                abi.OBS_WORD_TICK_MS,
                abi.OBS_WORD_HEALTH_MILLI,
            ):
                words[index] = np.uint64((index * 7919 + 13) & abi.UINT64_MASK)

        write_view = zerocopy.observation_view(address)
        self.assertEqual(write_view.dtype, np.dtype(np.uint64))
        self.assertEqual(write_view.shape, (abi.OBS_WORDS,))
        self.assertEqual(write_view.nbytes, abi.OBSERVATION_BYTES)
        self.assertEqual(array_address(write_view), address)
        self.assertTrue(write_view.flags.writeable)

        write_view[:] = words  # zero-copy write through the creator's mapping
        self.assertTrue(np.array_equal(write_view, words))
        self.creator.commit(abi.RING_OBS)
        self.assertEqual(self.creator.header_field("obs_head"), head_before + 1)

        self.assertTrue(self.peer.ready(abi.RING_OBS))
        self.assertEqual(self.peer.header_field("obs_tail"), tail_before)
        consumed = self.peer.consume_address(abi.RING_OBS)
        self.assertEqual(
            consumed,
            self._slot_address(self.peer, abi.RING_OBS, tail_before, abi.OBSERVATION_BYTES),
            "consumer slot is the tail slot inside the peer's own mapping",
        )
        self.assertTrue(self.peer.contains_address(consumed))
        self.assertNotEqual(consumed, address, "each handle maps the segment separately")

        read_view = zerocopy.observation_view(consumed)
        self.assertEqual(array_address(read_view), consumed)
        self.assertTrue(np.array_equal(read_view, words))

        tensor = zerocopy.observation_tensor(consumed)
        self.assertIsInstance(tensor, torch.Tensor)
        self.assertEqual(tensor.dtype, torch.int64)
        self.assertEqual(tuple(tensor.shape), (abi.OBS_WORDS,))
        self.assertEqual(tensor.data_ptr(), consumed, "torch tensor must not copy the frame")
        self.assertEqual(tensor.data_ptr(), array_address(read_view))
        self.assertTrue(self.peer.contains_address(tensor.data_ptr()))
        self.assertEqual(tensor.data_ptr() % 8, 0)

        # Writing through the peer's torch tensor (the peer's mapping) lands
        # directly in the creator's mapping at the matching slot offset.
        health_byte = abi.OBS_WORD_HEALTH_MILLI * 8
        tensor[abi.OBS_WORD_HEALTH_MILLI] = -12345
        direct = ctypes.c_int64.from_address(consumed + health_byte).value
        self.assertEqual(direct, -12345)
        self.assertEqual(int(read_view[abi.OBS_WORD_HEALTH_MILLI]), (-12345) & abi.UINT64_MASK)
        creator_side = ctypes.c_int64.from_address(address + health_byte).value
        self.assertEqual(creator_side, -12345)
        self.assertEqual(
            int(zerocopy.observation_view(address)[abi.OBS_WORD_HEALTH_MILLI]),
            (-12345) & abi.UINT64_MASK,
        )

        # ... and the other direction: a plain store in the creator's mapping
        # shows up through the peer's tensor without a copy call.
        zerocopy.observation_view(address)[abi.OBS_WORD_POS_X] = 987654
        self.assertEqual(int(tensor[abi.OBS_WORD_POS_X]), 987654)

        # Structured views stay inside the same mapped frame, at the word
        # offsets the header pins.
        view = ObservationView(read_view)
        self.assertEqual(array_address(view.words), consumed)
        self.assertEqual(array_address(view.goal_embedding), consumed + abi.OBS_WORD_GOAL_EMBEDDING * 8)
        self.assertEqual(array_address(view.entity_view), consumed + abi.OBS_WORD_ENTITIES * 8)
        self.assertEqual(array_address(view.cluster_view), consumed + abi.OBS_WORD_CLUSTERS * 8)
        view_tensor = view.tensor()
        self.assertEqual(view_tensor.data_ptr(), consumed)

        self.peer.release(abi.RING_OBS)
        self.assertEqual(self.peer.header_field("obs_tail"), tail_before + 1)

    def test_action_frame_numpy_and_torch_share_the_mapped_address(self) -> None:
        head_before = self.peer.header_field("act_head")
        tail_before = self.creator.header_field("act_tail")
        address = self.peer.reserve(abi.RING_ACT)
        self.assertEqual(
            address,
            self._slot_address(self.peer, abi.RING_ACT, head_before, abi.ACTION_BYTES),
            "producer slot is the head slot inside the peer's own mapping",
        )
        self.assertTrue(self.peer.contains_address(address))
        self.assertEqual(address % 8, 0)

        action = Action(
            seq=17,
            tick_ms=654321,
            move_forward_milli=1000,
            move_strafe_milli=-750,
            look_yaw_milli=90000,
            look_pitch_milli=-45000,
            buttons=abi.BUTTON_JUMP | abi.BUTTON_SPRINT,
            action_code=abi.ACTION_WALK,
            hotbar_slot=3,
        )
        write_view = zerocopy.action_view(address)
        self.assertEqual(write_view.dtype, np.dtype(np.uint64))
        self.assertEqual(write_view.shape, (abi.ACT_WORDS,))
        self.assertEqual(write_view.nbytes, abi.ACTION_BYTES)
        self.assertEqual(array_address(write_view), address)
        self.assertTrue(write_view.flags.writeable)
        write_view[:] = action.to_words()
        self.assertTrue(np.array_equal(write_view, action.to_words()))
        self.peer.commit(abi.RING_ACT)
        self.assertEqual(self.peer.header_field("act_head"), head_before + 1)

        self.assertTrue(self.creator.ready(abi.RING_ACT))
        self.assertEqual(self.creator.header_field("act_tail"), tail_before)
        self.assertEqual(self.creator.consume_word(abi.RING_ACT, abi.ACT_WORD_SEQ), action.seq)
        consumed = self.creator.consume_address(abi.RING_ACT)
        self.assertEqual(
            consumed,
            self._slot_address(self.creator, abi.RING_ACT, tail_before, abi.ACTION_BYTES),
            "consumer slot is the tail slot inside the creator's own mapping",
        )
        self.assertTrue(self.creator.contains_address(consumed))
        self.assertNotEqual(consumed, address, "each handle maps the segment separately")

        read_view = zerocopy.action_view(consumed)
        self.assertEqual(array_address(read_view), consumed)
        decoded = Action.from_words(read_view)
        self.assertEqual(decoded, action)

        tensor = zerocopy.action_tensor(consumed)
        self.assertEqual(tensor.dtype, torch.int64)
        self.assertEqual(tuple(tensor.shape), (abi.ACT_WORDS,))
        self.assertEqual(tensor.data_ptr(), consumed)
        self.assertEqual(tensor.data_ptr(), array_address(read_view))
        self.assertTrue(self.creator.contains_address(tensor.data_ptr()))

        # Peer mapping -> creator mapping: the creator's tensor write lands at
        # the peer's slot address, and the reverse store shows up here.
        hotbar_byte = abi.ACT_WORD_HOTBAR_SLOT * 8
        tensor[abi.ACT_WORD_HOTBAR_SLOT] = 7
        self.assertEqual(int(read_view[abi.ACT_WORD_HOTBAR_SLOT]), 7)
        self.assertEqual(
            ctypes.c_uint64.from_address(address + hotbar_byte).value, 7
        )
        write_view[abi.ACT_WORD_TARGET_ENTITY] = 424242
        self.assertEqual(int(read_view[abi.ACT_WORD_TARGET_ENTITY]), 424242)
        self.assertEqual(int(tensor[abi.ACT_WORD_TARGET_ENTITY]), 424242)

        self.creator.release(abi.RING_ACT)
        self.assertEqual(self.creator.header_field("act_tail"), tail_before + 1)

    def test_uint64_cannot_be_silently_copied_into_torch(self) -> None:
        address = self.creator.reserve(abi.RING_OBS)
        try:
            with self.assertRaises(ValueError):
                zerocopy.observation_tensor(address, dtype="uint64")
            with self.assertRaises(ValueError):
                ObservationView(zerocopy.observation_view(address)).tensor(dtype="uint64")
        finally:
            self.creator.abort(abi.RING_OBS)


@support.requires_shm
class AttachRetryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def test_attach_retries_no_segment_until_the_creator_appears(self) -> None:
        token = support.fresh_token(self.library)
        # The creator is a separate process: mcbot_shm_last_error() and the
        # handle table are process-global in ffi-thin, so a creator thread in
        # this process would race with attach's open() over the last error.
        creator_code = (
            "import sys, time\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from bloodcraft_sdk.library import load_library\n"
            "token = int(sys.argv[2], 0)\n"
            "library = load_library(sys.argv[3])\n"
            "time.sleep(float(sys.argv[4]))\n"
            "handle = library.create(token, 4, 4)\n"
            "if handle == 0:\n"
            "    raise SystemExit('create failed with code %d' % library.last_error())\n"
            "print('created', flush=True)\n"
            "sys.stdin.readline()\n"
            "library.destroy(handle)\n"
        )
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                creator_code,
                str(support.SDK_SRC),
                str(token),
                str(self.library.path),
                "0.1",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
        attached = None
        try:
            started = time.monotonic()
            attached = ShmChannel.attach(
                token, timeout_ms=5000, poll_s=0.002, library=self.library
            )
            waited = time.monotonic() - started
            self.assertGreaterEqual(waited, 0.08, "creator already existed before attach")
            self.assertEqual(attached.obs_slots, 4)
            self.assertEqual(attached.act_slots, 4)
            self.assertEqual(attached.role, "peer")
            self.assertEqual(attached.header_field("owner_pid"), process.pid)
            self.assertGreaterEqual(attached.segment_bytes, abi.HEADER_BYTES)
            attached.close()
            attached = None
            stdout, stderr = process.communicate(input="close\n", timeout=30)
        finally:
            if attached is not None:
                attached.close()
            if process.poll() is None:
                process.kill()
                process.communicate()
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout.strip(), "created")

    def test_attach_gives_up_with_no_segment_after_the_timeout(self) -> None:
        token = support.fresh_token(self.library)
        with self.assertRaises(ShmError) as caught:
            ShmChannel.attach(token, timeout_ms=50, poll_s=0.005, library=self.library)
        self.assertEqual(caught.exception.code, abi.NO_SEGMENT)


if __name__ == "__main__":
    unittest.main()

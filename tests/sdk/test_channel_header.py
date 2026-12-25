"""Header field reads use the width each McShmChannel member declares.

obs_slots and act_slots are two u32 members sharing one 64-bit word at
offset 8 of the header (and abi_version/header_bytes are two u16 members at
offset 4). A 64-bit load of a 32- or 16-bit member would pull the
neighbouring bytes into the high half - obs_slots=4, act_slots=5 used to
read 0x500000004 - so this test creates a channel whose slot counts differ
and checks every header field against its C width.
"""

from __future__ import annotations

import os
import pathlib
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import support
from bloodcraft_sdk import abi
from bloodcraft_sdk.channel import ShmChannel
from bloodcraft_sdk.library import load_library


def align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) // alignment * alignment


@support.requires_shm
class ChannelHeaderWidthTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def test_header_fields_are_read_with_their_declared_width(self) -> None:
        token = support.fresh_token(self.library)
        obs_slots, act_slots = 4, 5
        creator = ShmChannel.create(token, obs_slots, act_slots, library=self.library)
        peer = ShmChannel.attach(token, timeout_ms=5000, library=self.library)
        try:
            obs_offset = align_up(abi.HEADER_BYTES, 64)
            act_offset = align_up(obs_offset + obs_slots * abi.OBSERVATION_BYTES, 64)
            segment_bytes = act_offset + act_slots * abi.ACTION_BYTES

            for channel in (creator, peer):
                with self.subTest(role=channel.role):
                    self.assertEqual(channel.header_field("magic"), abi.MAGIC)
                    self.assertEqual(channel.header_field("abi_version"), abi.ABI_VERSION)
                    self.assertEqual(channel.header_field("header_bytes"), abi.HEADER_BYTES)
                    self.assertEqual(channel.header_field("obs_slots"), obs_slots)
                    self.assertEqual(channel.header_field("act_slots"), act_slots)
                    self.assertEqual(channel.header_field("segment_bytes"), segment_bytes)
                    self.assertEqual(channel.header_field("obs_offset"), obs_offset)
                    self.assertEqual(channel.header_field("act_offset"), act_offset)
                    self.assertEqual(channel.header_field("flags"), 0)
                    self.assertEqual(channel.header_field("owner_pid"), os.getpid())
                    self.assertEqual(channel.header_field("reserved1"), 0)
                    self.assertEqual(channel.header_field("reserved2"), 0)
                    self.assertEqual(channel.header_field("obs_head"), 0)
                    self.assertEqual(channel.header_field("obs_tail"), 0)
                    self.assertEqual(channel.header_field("act_head"), 0)
                    self.assertEqual(channel.header_field("act_tail"), 0)
                    self.assertEqual(channel.header_field("control_seq"), 0)
                    self.assertEqual(channel.header_field("heartbeat"), 0)

            # A 64-bit read of the two adjacent u32 members would have joined
            # them into one value; check that both differ from that word.
            joined = obs_slots | (act_slots << 32)
            self.assertNotEqual(creator.header_field("obs_slots"), joined)
            self.assertNotEqual(creator.header_field("act_slots"), joined)
            # The 16-bit pair at offset 4 must not be read as one 64-bit word.
            self.assertNotEqual(creator.header_field("abi_version"), abi.ABI_VERSION | (abi.HEADER_BYTES << 16))

            self.assertEqual(set(abi.CHANNEL_FIELD_BYTES), set(abi.CHANNEL_FIELDS))
            self.assertLessEqual(set(abi.CHANNEL_FIELD_BYTES.values()), {2, 4, 8})
            with self.assertRaises(KeyError):
                creator.header_field("no_such_field")
        finally:
            peer.close()
            creator.close()


if __name__ == "__main__":
    unittest.main()
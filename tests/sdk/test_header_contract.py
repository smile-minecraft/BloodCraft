"""Compare every SDK layout constant with ffi-thin/include/mcbot_shm.h and libmcbot.

The header is parsed directly; no constant is duplicated outside bloodcraft_sdk.abi
or repeated by hand here. The library introspection test then asks the built
libmcbot the same numbers through its public entry points, so the compiled C
layout and the Python mirror agree.
"""

from __future__ import annotations

import os
import pathlib
import re
import sys
import unittest

_HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
sys.path.insert(0, str(_HERE.parents[1] / "sdk" / "python" / "src"))

import support
from bloodcraft_sdk import abi
from bloodcraft_sdk.library import load_library

HEADER = support.ROOT / "ffi-thin" / "include" / "mcbot_shm.h"
MACRO_LINE = re.compile(r"^\s*#\s*define\s+(MCBOT_SHM_[A-Z0-9_]+)\s+(.+?)\s*$")


def _strip_comments(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", " ", text)


def _eval_macro(expression: str) -> int:
    expression = expression.strip()
    shift = re.fullmatch(
        r"\(\s*([0-9a-fA-FxXuUlL]+)\s*<<\s*([0-9uUlL]+)\s*\)", expression
    )
    if shift:
        base = re.sub(r"[uUlL]+$", "", shift.group(1))
        amount = re.sub(r"[uUlL]+$", "", shift.group(2))
        return int(base, 0) << int(amount, 0)
    if expression.startswith("(") and expression.endswith(")"):
        expression = expression[1:-1].strip()
    expression = re.sub(r"(?<=[0-9a-fA-F])[uUlL]+$", "", expression)
    return int(expression, 0)


def parse_header_macros() -> dict[str, int]:
    macros: dict[str, int] = {}
    for line in HEADER.read_text(encoding="utf-8").splitlines():
        line = _strip_comments(line).strip()
        match = MACRO_LINE.match(line)
        if match is None:
            continue
        macros[match.group(1)] = _eval_macro(match.group(2))
    return macros


class HeaderMirrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.macros = parse_header_macros()
        cls.assert_text = re.sub(r"\s+", " ", _strip_comments(HEADER.read_text(encoding="utf-8")))

    def assertMacro(self, name: str, value: int) -> None:
        self.assertIn(name, self.macros, f"{name} missing from mcbot_shm.h")
        self.assertEqual(self.macros[name], value, f"{name} drifted from mcbot_shm.h")

    def test_geometry_and_scales_match_the_header(self) -> None:
        pairs = {
            "MCBOT_SHM_MAGIC": abi.MAGIC,
            "MCBOT_SHM_ABI_VERSION": abi.ABI_VERSION,
            "MCBOT_SHM_HEADER_BYTES": abi.HEADER_BYTES,
            "MCBOT_SHM_MAX_SLOTS": abi.MAX_SLOTS,
            "MCBOT_SHM_MAX_SEGMENT_BYTES": abi.MAX_SEGMENT_BYTES,
            "MCBOT_SHM_RING_OBS": abi.RING_OBS,
            "MCBOT_SHM_RING_ACT": abi.RING_ACT,
            "MCBOT_SHM_WAIT_READY": abi.WAIT_READY,
            "MCBOT_SHM_WAIT_SPACE": abi.WAIT_SPACE,
            "MCBOT_SHM_UNITS_PER_BLOCK": abi.UNITS_PER_BLOCK,
            "MCBOT_SHM_UNITS_PER_DEGREE": abi.UNITS_PER_DEGREE,
            "MCBOT_SHM_UNITS_PER_UNIT": abi.UNITS_PER_UNIT,
            "MCBOT_SHM_OBS_ENTITIES": abi.OBS_ENTITIES,
            "MCBOT_SHM_OBS_CLUSTERS": abi.OBS_CLUSTERS,
            "MCBOT_SHM_OBS_EMBEDDING_DIMS": abi.OBS_EMBEDDING_DIMS,
            "MCBOT_SHM_OBS_RESERVED_WORDS": abi.OBS_RESERVED_WORDS,
            "MCBOT_SHM_OBS_ENTITY_WORDS": abi.OBS_ENTITY_WORDS,
            "MCBOT_SHM_OBS_CLUSTER_WORDS": abi.OBS_CLUSTER_WORDS,
            "MCBOT_SHM_OBS_WORDS": abi.OBS_WORDS,
            "MCBOT_SHM_ACT_RESERVED_WORDS": abi.ACT_RESERVED_WORDS,
            "MCBOT_SHM_ACT_WORDS": abi.ACT_WORDS,
            "MCBOT_SHM_CONTROL_WORDS": abi.CONTROL_WORDS,
        }
        for macro, value in pairs.items():
            with self.subTest(macro=macro):
                self.assertMacro(macro, value)

    def test_frame_sizes_follow_from_the_header_constants(self) -> None:
        self.assertEqual(abi.OBSERVATION_BYTES, abi.OBS_WORDS * 8)
        self.assertEqual(abi.ACTION_BYTES, abi.ACT_WORDS * 8)
        self.assertEqual(
            abi.OBS_WORDS,
            abi.OBS_WORD_RESERVED + abi.OBS_RESERVED_WORDS,
        )
        self.assertEqual(
            abi.ACT_WORDS,
            abi.ACT_WORD_RESERVED + abi.ACT_RESERVED_WORDS,
        )
        self.assertIn(
            "sizeof(struct mcbot_shm_observation) == 8u * MCBOT_SHM_OBS_WORDS", self.assert_text
        )
        self.assertIn(
            "sizeof(struct mcbot_shm_action) == 8u * MCBOT_SHM_ACT_WORDS", self.assert_text
        )
        self.assertIn(
            "sizeof(struct mcbot_shm_entity) == 8u * MCBOT_SHM_OBS_ENTITY_WORDS", self.assert_text
        )
        self.assertIn(
            "sizeof(struct mcbot_shm_cluster) == 8u * MCBOT_SHM_OBS_CLUSTER_WORDS", self.assert_text
        )

    def test_word_index_tables_match_the_header(self) -> None:
        for name, index in abi.OBS_FIELDS.items():
            macro = "MCBOT_SHM_OBS_WORD_" + name.upper()
            with self.subTest(macro=macro):
                self.assertMacro(macro, index)
                self.assertEqual(abi.OBS_FIELD_OFFSETS[name], index * 8)
        for name, index in abi.ACT_FIELDS.items():
            macro = "MCBOT_SHM_ACT_WORD_" + name.upper()
            with self.subTest(macro=macro):
                self.assertMacro(macro, index)
                self.assertEqual(abi.ACT_FIELD_OFFSETS[name], index * 8)

    def test_result_codes_match_the_header(self) -> None:
        for name, value in abi.CODES.items():
            macro = "MCBOT_SHM_" + name
            if macro not in self.macros:
                continue
            with self.subTest(macro=macro):
                self.assertMacro(macro, value)
        for name in abi.CODES:
            self.assertIn("MCBOT_SHM_" + name, self.macros)

    def test_semantic_bit_tables_match_the_header(self) -> None:
        tables = {
            "MCBOT_SHM_": {
                "OWN_ON_GROUND": abi.OWN_ON_GROUND,
                "OWN_IN_WATER": abi.OWN_IN_WATER,
                "OWN_IN_LAVA": abi.OWN_IN_LAVA,
                "OWN_SNEAKING": abi.OWN_SNEAKING,
                "OWN_SPRINTING": abi.OWN_SPRINTING,
                "OWN_DEAD": abi.OWN_DEAD,
                "ENTITY_HOSTILE": abi.ENTITY_HOSTILE,
                "ENTITY_VISIBLE": abi.ENTITY_VISIBLE,
                "ENTITY_PLAYER": abi.ENTITY_PLAYER,
                "BUTTON_JUMP": abi.BUTTON_JUMP,
                "BUTTON_SNEAK": abi.BUTTON_SNEAK,
                "BUTTON_SPRINT": abi.BUTTON_SPRINT,
                "BUTTON_ATTACK": abi.BUTTON_ATTACK,
                "BUTTON_USE": abi.BUTTON_USE,
                "BUTTON_INVENTORY": abi.BUTTON_INVENTORY,
                "BUTTON_DROP": abi.BUTTON_DROP,
                "BUTTON_SWAP": abi.BUTTON_SWAP,
                "ACTION_NONE": abi.ACTION_NONE,
                "ACTION_WALK": abi.ACTION_WALK,
                "ACTION_JUMP": abi.ACTION_JUMP,
                "ACTION_BREAK": abi.ACTION_BREAK,
                "ACTION_PLACE": abi.ACTION_PLACE,
                "ACTION_ATTACK": abi.ACTION_ATTACK,
                "ACTION_USE": abi.ACTION_USE,
                "ACTION_LOOK": abi.ACTION_LOOK,
                "ACTION_SWIM": abi.ACTION_SWIM,
                "ACTION_RESPAWN": abi.ACTION_RESPAWN,
                "ACTION_FLAG_NONE": abi.ACTION_FLAG_NONE,
                "ACTION_FLAG_SAFE_DEFAULT": abi.ACTION_FLAG_SAFE_DEFAULT,
            }
        }
        for prefix, entries in tables.items():
            for suffix, value in entries.items():
                macro = prefix + suffix
                with self.subTest(macro=macro):
                    self.assertMacro(macro, value)

    def test_control_and_field_selectors_match_the_header(self) -> None:
        for name, selector in abi.CONTROL_FIELDS.items():
            macro = "MCBOT_SHM_CONTROL_" + name.upper()
            with self.subTest(macro=macro):
                self.assertMacro(macro, selector)
        for name, (selector, offset) in abi.CHANNEL_FIELDS.items():
            macro = "MCBOT_SHM_FIELD_" + name.upper()
            with self.subTest(macro=macro):
                self.assertMacro(macro, selector)
                self.assertGreaterEqual(offset, 0)
        for name, selector in abi.OBS_FIELD_SELECTORS.items():
            macro = "MCBOT_SHM_OBS_FIELD_" + name.upper()
            with self.subTest(macro=macro):
                self.assertMacro(macro, selector)
        for name, selector in abi.ACT_FIELD_SELECTORS.items():
            macro = "MCBOT_SHM_ACT_FIELD_" + name.upper()
            with self.subTest(macro=macro):
                self.assertMacro(macro, selector)

    def test_static_asserts_pin_the_layout_offsets(self) -> None:
        text = self.assert_text
        channel_offsets = {
            name: int(offset)
            for name, offset in re.findall(
                r"offsetof\(struct mcbot_shm_channel, (\w+)\) == (\d+)u", text
            )
        }
        self.assertEqual(channel_offsets.get("control"), abi.CONTROL_OFFSET)
        for name, (selector, offset) in abi.CHANNEL_FIELDS.items():
            if selector >= 16:
                continue  # control fields are covered by the control block asserts
            with self.subTest(field=name):
                self.assertEqual(channel_offsets.get(name), offset)
        control_offsets = {
            name: int(offset)
            for name, offset in re.findall(
                r"offsetof\(struct mcbot_shm_control, (\w+)\) == (\d+)u", text
            )
        }
        for name, selector in abi.CONTROL_FIELDS.items():
            with self.subTest(control_field=name):
                self.assertEqual(control_offsets.get(name), selector * 8)
                channel_name = name if name in abi.CHANNEL_FIELDS else "control_" + name
                self.assertEqual(
                    abi.CHANNEL_FIELDS[channel_name][1], abi.CONTROL_OFFSET + selector * 8
                )

        observed_words = {
            field: word
            for field, word in re.findall(
                r"offsetof\(struct mcbot_shm_observation, (\w+)\) == 8u \* MCBOT_SHM_OBS_WORD_(\w+)",
                text,
            )
        }
        for name, index in abi.OBS_FIELDS.items():
            with self.subTest(observation_field=name):
                self.assertEqual(observed_words.get(name), name.upper())
                self.assertEqual(abi.OBS_WORD_RESERVED if name == "reserved" else index, index)

        observed_actions = {
            field: word
            for field, word in re.findall(
                r"offsetof\(struct mcbot_shm_action, (\w+)\) == 8u \* MCBOT_SHM_ACT_WORD_(\w+)",
                text,
            )
        }
        for name, index in abi.ACT_FIELDS.items():
            with self.subTest(action_field=name):
                self.assertEqual(observed_actions.get(name), name.upper())

    def test_channel_field_widths_match_the_header(self) -> None:
        member = re.compile(
            r"(?:_Atomic\s+)?(?:(u?int(8|16|32|64)_t)|(struct\s+\w+))\s+(\w+)\s*;"
        )

        def widths(struct_name: str) -> dict[str, int]:
            match = re.search(r"struct " + struct_name + r" \{([^}]*)\}", self.assert_text)
            self.assertIsNotNone(match, f"struct {struct_name} not found in mcbot_shm.h")
            found: dict[str, int] = {}
            for _int_type, bits, struct_type, name in member.findall(match.group(1)):
                # A counter or the control block is a u64 value word on its own.
                found[name] = 8 if struct_type else int(bits) // 8
            return found

        channel = widths("mcbot_shm_channel")
        control = widths("mcbot_shm_control")
        expected: dict[str, int] = {}
        for name in abi.CHANNEL_FIELDS:
            if name == "control_seq":
                expected[name] = control["seq"]
            elif name in control:
                expected[name] = control[name]
            else:
                self.assertIn(name, channel, f"{name} has no member in mcbot_shm_channel")
                expected[name] = channel[name]
        self.assertEqual(expected, abi.CHANNEL_FIELD_BYTES)


class LibraryIntrospectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.library = load_library()
        except FileNotFoundError as error:
            raise AssertionError(f"libmcbot is not built; run make ffi-thin-dylib ({error})")

    def test_scalar_introspection_matches_the_header(self) -> None:
        self.assertEqual(self.library.magic(), abi.MAGIC)
        self.assertEqual(self.library.abi_version(), abi.ABI_VERSION)
        self.assertEqual(self.library.header_bytes(), abi.HEADER_BYTES)
        self.assertEqual(self.library.channel_size(), abi.HEADER_BYTES)
        self.assertEqual(self.library.observation_size(), abi.OBSERVATION_BYTES)
        self.assertEqual(self.library.action_size(), abi.ACTION_BYTES)
        self.assertEqual(self.library.observation_words(), abi.OBS_WORDS)
        self.assertEqual(self.library.action_words(), abi.ACT_WORDS)
        self.assertEqual(self.library.control_words(), abi.CONTROL_WORDS)
        page = os.sysconf("SC_PAGESIZE")
        expected_limit = ((abi.MAX_SEGMENT_BYTES + page - 1) // page) * page
        self.assertEqual(self.library.max_object_bytes(), expected_limit)

    def test_observation_and_action_selectors_match_the_fields(self) -> None:
        for name in abi.OBS_FIELDS:
            with self.subTest(field=name):
                self.assertEqual(
                    self.library.observation_offset(name), abi.OBS_FIELD_OFFSETS[name]
                )
        self.assertEqual(
            self.library.observation_offset("entity_stride"), abi.OBS_ENTITY_WORDS * 8
        )
        self.assertEqual(
            self.library.observation_offset("cluster_stride"), abi.OBS_CLUSTER_WORDS * 8
        )
        for name, offset in abi.ACT_FIELD_OFFSETS.items():
            with self.subTest(field=name):
                self.assertEqual(self.library.action_offset(name), offset)

    def test_channel_and_control_selectors_match_the_offsets(self) -> None:
        for name, (selector, offset) in abi.CHANNEL_FIELDS.items():
            with self.subTest(field=name):
                self.assertEqual(self.library.channel_offset(name), offset)
                self.assertEqual(self.library.channel_offset(selector), offset)
        for name, selector in abi.CONTROL_FIELDS.items():
            with self.subTest(control_field=name):
                expected = abi.CONTROL_OFFSET + selector * 8
                self.assertEqual(self.library.control_offset(name), expected)
                self.assertEqual(self.library.control_offset(selector), expected)


if __name__ == "__main__":
    unittest.main()

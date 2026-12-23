#!/usr/bin/env python3
"""Layout and vocabulary contract between the header, ffi-thin and Python.

Run by 'make shm-contract' (unittest discovery). Nothing here opens shared
memory: every case compares the numbers Python mirrors with the numbers
compiled into libmcbot, or the numbers the header states in its _Static_assert
lines with the ones Python believes, so a sandbox that refuses shm_open still
runs the whole file.
"""

from __future__ import annotations

import ctypes
import os
import pathlib
import re
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import peer  # noqa: E402
import shm_client as shm  # noqa: E402

HEADER_TEXT = shm.HEADER_PATH.read_text()
CORE_TEXT = shm.CORE_PATH.read_text()

DEFINE_RE = re.compile(r"^#define\s+MCBOT_SHM_([A-Z0-9_]+)\s+(.+?)\s*$", re.M)
ASSERT_RE = re.compile(r"_Static_assert\((.*?),\s*\"([^\"]*)\"\);", re.S)
BLOOD_CONST_RE = re.compile(r"^pub const ([A-Z0-9_]+):\s*(u32|u64|i32)\s*=\s*(.+?)\s*$", re.M)


def strip_comment(text: str) -> str:
    return text.split("/*")[0].strip()


def parse_int(text: str):
    """An integer literal as the header writes them: 8u, 0x4D434232u, (-1), (1u << 0)."""
    body = strip_comment(text).strip()
    shifted = re.fullmatch(r"\(?\s*(\d+)u?\s*<<\s*(\d+)u?\s*\)?", body)
    if shifted:
        return int(shifted.group(1)) << int(shifted.group(2))
    if body.startswith("(-") and body.endswith(")"):
        return -int(body[2:-1])
    body = body.strip("()")
    # Blood writes u32/u64/i32 suffixes and C writes u/U/UL; both come off here.
    body = re.sub(r"(?:u|i)(?:8|16|32|64)$", "", body).rstrip("uUlL")
    if body.lower().startswith("0x"):
        return int(body, 16)
    return int(body, 10)


def parse_defines() -> dict:
    defines = {}
    for name, value in DEFINE_RE.findall(HEADER_TEXT):
        try:
            defines[name] = parse_int(value)
        except ValueError:
            defines[name] = value
    return defines


DEFINES = parse_defines()


def eval_expr(expr: str, defines: dict) -> int:
    """Evaluate a constant expression built from integer literals and defines."""
    text = re.sub(r"(\d|\))\s*[uUlL]+\b", r"\1", expr)
    text = text.replace("u", "")
    text = re.sub(
        r"\bMCBOT_SHM_([A-Z0-9_]+)\b",
        lambda found: str(defines[found.group(1)]),
        text,
    )
    return int(eval(text, {"__builtins__": {}}, {}))


def parse_asserts(defines: dict) -> dict:
    """{expression: message} for every _Static_assert in the header."""
    found = {}
    for expression, message in ASSERT_RE.findall(HEADER_TEXT):
        normalized = " ".join(expression.split())
        found[normalized] = message
    return found


ASSERTS = parse_asserts(DEFINES)


class HeaderConstants(unittest.TestCase):
    def test_layout_defines_match_python(self):
        expected = {
            "MAGIC": shm.SHM_MAGIC,
            "ABI_VERSION": shm.SHM_ABI_VERSION,
            "HEADER_BYTES": shm.SHM_HEADER_BYTES,
            "MAX_SLOTS": shm.SHM_MAX_SLOTS,
            "MAX_SEGMENT_BYTES": shm.SHM_MAX_SEGMENT_BYTES,
            "RING_OBS": shm.RING_OBS,
            "RING_ACT": shm.RING_ACT,
            "WAIT_READY": shm.WAIT_READY,
            "WAIT_SPACE": shm.WAIT_SPACE,
            "OBS_WORDS": shm.OBS_WORDS,
            "ACT_WORDS": shm.ACT_WORDS,
            "OBS_ENTITIES": shm.OBS_ENTITIES,
            "OBS_CLUSTERS": shm.OBS_CLUSTERS,
            "OBS_EMBEDDING_DIMS": shm.OBS_EMBEDDING_DIMS,
            "OBS_ENTITY_WORDS": shm.OBS_ENTITY_WORDS,
            "OBS_CLUSTER_WORDS": shm.OBS_CLUSTER_WORDS,
            "OBS_RESERVED_WORDS": shm.OBS_RESERVED_WORDS,
            "ACT_RESERVED_WORDS": shm.ACT_RESERVED_WORDS,
            "CONTROL_WORDS": shm.CONTROL_WORDS,
            "ACTION_FLAG_SAFE_DEFAULT": shm.ACTION_FLAG_SAFE_DEFAULT,
            "BUTTON_JUMP": shm.BUTTON_JUMP,
            "BUTTON_SWAP": shm.BUTTON_SWAP,
            "ACTION_RESPAWN": shm.ACTION_RESPAWN,
            "OWN_DEAD": shm.OWN_DEAD,
            "ENTITY_PLAYER": shm.ENTITY_PLAYER,
        }
        for name, value in expected.items():
            self.assertIn(name, DEFINES, f"header lost MCBOT_SHM_{name}")
            self.assertEqual(DEFINES[name], value, f"MCBOT_SHM_{name} drifted")

    def test_result_codes_match_python(self):
        for name, value in shm.CODES.items():
            self.assertIn(name, DEFINES, f"header lost MCBOT_SHM_{name}")
            self.assertEqual(DEFINES[name], value, f"MCBOT_SHM_{name} drifted")

    def test_observation_word_defines_match_python(self):
        for field, index in shm.OBS_FIELDS.items():
            define = "OBS_WORD_" + field.upper()
            self.assertIn(define, DEFINES, f"header lost {define}")
            self.assertEqual(DEFINES[define], index, f"{define} drifted")

    def test_action_word_defines_match_python(self):
        for field, index in shm.ACT_FIELDS.items():
            define = "ACT_WORD_" + field.upper()
            self.assertIn(define, DEFINES, f"header lost {define}")
            self.assertEqual(DEFINES[define], index, f"{define} drifted")

    def test_control_field_defines_match_python(self):
        for field, index in shm.CONTROL_FIELDS.items():
            define = "CONTROL_" + field.upper()
            self.assertIn(define, DEFINES, f"header lost {define}")
            self.assertEqual(DEFINES[define], index, f"{define} drifted")

    def test_field_selectors_match_python(self):
        for field, selector in shm.OBS_FIELD_SELECTORS.items():
            self.assertEqual(DEFINES.get("OBS_FIELD_" + field.upper()), selector, f"OBS_FIELD_{field}")
        for field, selector in shm.ACT_FIELD_SELECTORS.items():
            self.assertEqual(DEFINES.get("ACT_FIELD_" + field.upper()), selector, f"ACT_FIELD_{field}")
        for field, (selector, _offset) in shm.CHANNEL_FIELDS.items():
            self.assertIn("FIELD_" + field.upper(), DEFINES, f"FIELD_{field}")
            # control_* words share the FIELD_CONTROL_* selectors in the header.
            self.assertEqual(DEFINES["FIELD_" + field.upper()], selector, f"FIELD_{field}")

    def test_mirrored_ctypes_structs_match_word_counts(self):
        self.assertEqual(ctypes.sizeof(shm.Observation), shm.OBS_WORDS * 8)
        self.assertEqual(ctypes.sizeof(shm.Action), shm.ACT_WORDS * 8)
        self.assertEqual(ctypes.sizeof(shm.Entity), shm.OBS_ENTITY_WORDS * 8)
        self.assertEqual(ctypes.sizeof(shm.Cluster), shm.OBS_CLUSTER_WORDS * 8)
        for field, index in shm.OBS_FIELDS.items():
            self.assertEqual(getattr(shm.Observation, field).offset, index * 8, f"observation.{field}")
        for field, index in shm.ACT_FIELDS.items():
            self.assertEqual(getattr(shm.Action, field).offset, index * 8, f"action.{field}")


class StaticAsserts(unittest.TestCase):
    def test_channel_offsets(self):
        seen = {}
        for expression in ASSERTS:
            found = re.fullmatch(r"offsetof\(struct mcbot_shm_channel, ([a-z_0-9]+)\) == (\d+)u?", expression)
            if found:
                seen[found.group(1)] = int(found.group(2))
        self.assertTrue(seen, "no channel offset assertions found in the header")
        for field, (_selector, offset) in shm.CHANNEL_FIELDS.items():
            if field in seen:
                self.assertEqual(seen[field], offset, f"header asserts channel.{field} at {seen[field]}")
        self.assertEqual(seen["control"], 320)
        for field, index in shm.CONTROL_FIELDS.items():
            if field == "seq":
                continue
            self.assertEqual(seen[field], 320 + 8 * index, f"header asserts control.{field}") if field in seen else None
        control_asserts = {}
        for expression in ASSERTS:
            found = re.fullmatch(r"offsetof\(struct mcbot_shm_control, ([a-z_0-9]+)\) == (\d+)u?", expression)
            if found:
                control_asserts[found.group(1)] = int(found.group(2))
        for field, index in shm.CONTROL_FIELDS.items():
            self.assertEqual(control_asserts[field], 8 * index, f"header asserts control.{field}")

    def test_frame_offsets(self):
        seen = {}
        for expression in ASSERTS:
            for struct, table in (("mcbot_shm_observation", shm.OBS_FIELDS), ("mcbot_shm_action", shm.ACT_FIELDS)):
                found = re.fullmatch(
                    r"offsetof\(struct " + struct + r", ([a-z_0-9]+)\) == (.+)", expression
                )
                if found:
                    field = found.group(1)
                    seen[(struct, field)] = eval_expr(found.group(2), DEFINES)
        for field, index in shm.OBS_FIELDS.items():
            self.assertIn(("mcbot_shm_observation", field), seen, f"no assertion for observation.{field}")
            self.assertEqual(seen[("mcbot_shm_observation", field)], 8 * index, f"observation.{field}")
        for field, index in shm.ACT_FIELDS.items():
            self.assertIn(("mcbot_shm_action", field), seen, f"no assertion for action.{field}")
            self.assertEqual(seen[("mcbot_shm_action", field)], 8 * index, f"action.{field}")

    def test_sizes_asserted(self):
        sizes = {}
        for expression in ASSERTS:
            found = re.fullmatch(r"sizeof\(struct ([a-z_0-9]+)\) == (.+)", expression)
            if found:
                sizes[found.group(1)] = eval_expr(found.group(2), DEFINES)
        self.assertEqual(sizes["mcbot_shm_channel"], shm.SHM_HEADER_BYTES)
        self.assertEqual(sizes["mcbot_shm_observation"], shm.OBS_WORDS * 8)
        self.assertEqual(sizes["mcbot_shm_action"], shm.ACT_WORDS * 8)
        self.assertEqual(sizes["mcbot_shm_entity"], shm.OBS_ENTITY_WORDS * 8)
        self.assertEqual(sizes["mcbot_shm_cluster"], shm.OBS_CLUSTER_WORDS * 8)
        self.assertEqual(sizes["mcbot_shm_control"], 64)

    def test_lock_free_asserted(self):
        joined = " | ".join(ASSERTS)
        self.assertIn("ATOMIC_LLONG_LOCK_FREE == 2", joined)
        self.assertIn("ATOMIC_LONG_LOCK_FREE == 2", joined)


class BloodVocabulary(unittest.TestCase):
    def setUp(self):
        self.consts = {}
        for name, _type, value in BLOOD_CONST_RE.findall(CORE_TEXT):
            self.consts[name] = parse_int(value)

    def test_result_codes(self):
        for name, value in shm.CODES.items():
            self.assertEqual(self.consts.get("SHM_" + name), value, f"mc_core.SHM_{name}")

    def test_word_indexes(self):
        for field, index in shm.OBS_FIELDS.items():
            self.assertEqual(self.consts.get("OBS_WORD_" + field.upper()), index, f"OBS_WORD_{field}")
        for field, index in shm.ACT_FIELDS.items():
            self.assertEqual(self.consts.get("ACT_WORD_" + field.upper()), index, f"ACT_WORD_{field}")
        for field, index in shm.CONTROL_FIELDS.items():
            self.assertEqual(self.consts.get("CONTROL_" + field.upper()), index, f"CONTROL_{field}")

    def test_frame_shape(self):
        expected = {
            "OBS_WORDS": shm.OBS_WORDS,
            "OBS_ENTITIES": shm.OBS_ENTITIES,
            "OBS_CLUSTERS": shm.OBS_CLUSTERS,
            "OBS_EMBEDDING_DIMS": shm.OBS_EMBEDDING_DIMS,
            "OBS_ENTITY_WORDS": shm.OBS_ENTITY_WORDS,
            "OBS_CLUSTER_WORDS": shm.OBS_CLUSTER_WORDS,
            "OBS_RESERVED_WORDS": shm.OBS_RESERVED_WORDS,
            "ACT_WORDS": shm.ACT_WORDS,
            "ECHO_XOR": shm.ECHO_XOR,
            "RING_OBS": shm.RING_OBS,
            "RING_ACT": shm.RING_ACT,
            "WAIT_READY": shm.WAIT_READY,
            "WAIT_SPACE": shm.WAIT_SPACE,
            "ACTION_LOOK": shm.ACTION_LOOK,
            "ACTION_FLAG_SAFE_DEFAULT": shm.ACTION_FLAG_SAFE_DEFAULT,
            "BUTTON_SWAP": shm.BUTTON_SWAP,
        }
        for name, value in expected.items():
            self.assertEqual(self.consts.get(name), value, f"mc_core.{name}")

    def test_mix_word_constants_present(self):
        body = CORE_TEXT.split("pub fn mix_word", 1)[1].split("\n}\n", 1)[0]
        for literal in ("0x9E3779B9", "0x85EBCA6B", "0x100000001", "<< 16"):
            self.assertIn(literal, body, f"mc_core.mix_word no longer contains {literal}")


class LibraryIntrospection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shm.default_library().exists():
            raise unittest.SkipTest("libmcbot is not built; run 'make ffi-thin-dylib'")
        cls.library = shm.load_library()

    def test_identity(self):
        self.assertEqual(self.library.magic(), shm.SHM_MAGIC)
        self.assertEqual(self.library.abi_version(), shm.SHM_ABI_VERSION)
        self.assertEqual(self.library.header_bytes(), shm.SHM_HEADER_BYTES)
        self.assertEqual(self.library.channel_size(), shm.SHM_HEADER_BYTES)
        self.assertEqual(self.library.control_words(), shm.CONTROL_WORDS)

    def test_max_object_bytes_is_the_geometry_cap_rounded_to_a_page(self):
        # macOS reports a shm object rounded to whole pages, so the accepted
        # object size is the geometry cap rounded up to one page and no more.
        page = os.sysconf("SC_PAGESIZE")
        limit = self.library.max_object_bytes()
        self.assertGreaterEqual(limit, shm.SHM_MAX_SEGMENT_BYTES)
        self.assertLess(limit, shm.SHM_MAX_SEGMENT_BYTES + page)
        self.assertEqual(limit % page, 0)

    def test_frame_sizes(self):
        self.assertEqual(self.library.observation_size(), ctypes.sizeof(shm.Observation))
        self.assertEqual(self.library.action_size(), ctypes.sizeof(shm.Action))
        self.assertEqual(self.library.observation_words(), shm.OBS_WORDS)
        self.assertEqual(self.library.action_words(), shm.ACT_WORDS)
        self.assertEqual(self.library.observation_size(), shm.OBS_WORDS * 8)
        self.assertEqual(self.library.action_size(), shm.ACT_WORDS * 8)

    def test_observation_offsets(self):
        for field, selector in shm.OBS_FIELD_SELECTORS.items():
            offset = self.library.lib.mcbot_shm_observation_offset(selector)
            if field in ("entity_stride", "cluster_stride"):
                expected = shm.OBS_ENTITY_WORDS * 8 if field == "entity_stride" else shm.OBS_CLUSTER_WORDS * 8
                self.assertEqual(offset, expected, f"observation_offset({field})")
            else:
                self.assertEqual(offset, shm.OBS_FIELDS[field] * 8, f"observation_offset({field})")

    def test_action_offsets(self):
        for field, selector in shm.ACT_FIELD_SELECTORS.items():
            offset = self.library.lib.mcbot_shm_action_offset(selector)
            self.assertEqual(offset, shm.ACT_FIELDS[field] * 8, f"action_offset({field})")

    def test_channel_offsets(self):
        for field, (selector, offset) in shm.CHANNEL_FIELDS.items():
            self.assertEqual(self.library.lib.mcbot_shm_offset(selector), offset, f"channel offset {field}")

    def test_control_offsets(self):
        for field in shm.CONTROL_FIELDS:
            if field == "seq":
                continue
            expected = self.library.channel_offset("control_seq") + 8 * shm.CONTROL_FIELDS[field]
            self.assertEqual(self.library.control_offset(field), expected, f"control.{field}")
            self.assertEqual(expected, 320 + 8 * shm.CONTROL_FIELDS[field], f"control.{field} placement")

    def test_out_of_range_selectors_refused(self):
        self.assertEqual(self.library.lib.mcbot_shm_offset(9999), -1)
        self.assertEqual(self.library.lib.mcbot_shm_observation_offset(9999), -1)
        self.assertEqual(self.library.lib.mcbot_shm_action_offset(9999), -1)
        self.assertEqual(self.library.lib.mcbot_shm_control_offset(9999), -1)


class PeerAttach(unittest.TestCase):
    """The peer's attach window: both transient codes are retried, nothing else.

    A creator publishes a name before it publishes the header, so open() can
    answer NO_SEGMENT (no name yet) or NOT_PUBLISHED (name there, magic not
    yet). The peer waits both out until its timeout; any other refusal (bad
    magic, bad version, bad size) is final and must not be retried.
    """

    class Library:
        def __init__(self, answers):
            self.answers = list(answers)
            self.calls = 0
            self.code = shm.OK

        def open(self, token):
            self.calls += 1
            answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
            handle, self.code = answer
            return handle

        def last_error(self):
            return self.code

    def test_retries_not_published_until_the_segment_answers(self):
        library = self.Library([(0, shm.NOT_PUBLISHED), (0, shm.NO_SEGMENT), (7, shm.OK)])
        self.assertEqual(peer.attach(library, 1, 500), 7)
        self.assertEqual(library.calls, 3)

    def test_retries_no_segment_until_the_segment_appears(self):
        library = self.Library([(0, shm.NO_SEGMENT), (5, shm.OK)])
        self.assertEqual(peer.attach(library, 1, 500), 5)
        self.assertEqual(library.calls, 2)

    def test_a_refusal_is_not_retried(self):
        library = self.Library([(0, shm.BAD_MAGIC), (5, shm.OK)])
        with self.assertRaises(shm.ShmError) as caught:
            peer.attach(library, 1, 500)
        self.assertEqual(caught.exception.code, shm.BAD_MAGIC)
        self.assertEqual(library.calls, 1)

    def test_gives_up_at_the_timeout_with_the_last_code(self):
        library = self.Library([(0, shm.NOT_PUBLISHED)])
        with self.assertRaises(shm.ShmError) as caught:
            peer.attach(library, 1, 2)
        self.assertEqual(caught.exception.code, shm.NOT_PUBLISHED)
        self.assertGreater(library.calls, 1)

    def test_the_retry_set_is_exactly_the_attach_window(self):
        self.assertEqual(set(peer.ATTACH_RETRY_CODES), {shm.NO_SEGMENT, shm.NOT_PUBLISHED})


if __name__ == "__main__":
    unittest.main()

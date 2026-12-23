"""Unit tests for the frame generator (stdlib unittest only)."""

from __future__ import annotations

import contextlib
import io
import json
import pathlib
import tempfile
import unittest

from codegen import SpecError, generate, generate_from_path, load_spec, render
from codegen.__main__ import main

SPEC = {
    "abi": 3,
    "frames": [
        {"name": "hello", "id": 7, "summary": "greets", "fields": [{"name": "abi", "type": "u32"}]},
        {"name": "bye", "id": 9, "fields": [{"name": "reason", "type": "u16"}]},
    ],
}

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


class LoadSpecTests(unittest.TestCase):
    def test_reads_frames_in_spec_order(self) -> None:
        spec = load_spec(json.dumps(SPEC))
        self.assertEqual(spec.abi, 3)
        self.assertEqual([frame.name for frame in spec.frames], ["hello", "bye"])
        self.assertEqual(spec.frames[0].fields[0].name, "abi")

    def test_rejects_duplicate_ids(self) -> None:
        broken = {"abi": 1, "frames": [{"name": "a", "id": 1}, {"name": "b", "id": 1}]}
        with self.assertRaises(SpecError):
            load_spec(json.dumps(broken))

    def test_rejects_duplicate_names(self) -> None:
        broken = {"abi": 1, "frames": [{"name": "a", "id": 1}, {"name": "a", "id": 2}]}
        with self.assertRaises(SpecError):
            load_spec(json.dumps(broken))

    def test_rejects_unknown_field_type(self) -> None:
        broken = {
            "abi": 1,
            "frames": [{"name": "a", "id": 1, "fields": [{"name": "x", "type": "f128"}]}],
        }
        with self.assertRaises(SpecError):
            load_spec(json.dumps(broken))

    def test_rejects_wrong_abi(self) -> None:
        with self.assertRaises(SpecError):
            load_spec(json.dumps({"abi": 0, "frames": [{"name": "a", "id": 1}]}))

    def test_rejects_unicode_name(self) -> None:
        broken = {"abi": 1, "frames": [{"name": "héllo", "id": 1}]}
        with self.assertRaises(SpecError):
            load_spec(json.dumps(broken))


class RenderTests(unittest.TestCase):
    def test_emits_one_const_per_frame(self) -> None:
        text = generate(load_spec(json.dumps(SPEC)))
        self.assertIn("pub const FRAME_HELLO_ID: u16 = 7u16", text)
        self.assertIn("pub const FRAME_BYE_ID: u16 = 9u16", text)
        self.assertIn("pub const FRAME_COUNT: u32 = 2u32", text)
        self.assertIn("pub const FRAME_ABI: u32 = 3u32", text)
        self.assertIn("namespace mc_proto", text)

    def test_offsets_follow_field_width(self) -> None:
        wide = {
            "abi": 1,
            "frames": [
                {
                    "name": "action",
                    "id": 1,
                    "fields": [
                        {"name": "tick", "type": "u64"},
                        {"name": "verb", "type": "u32"},
                        {"name": "operand", "type": "u64"},
                    ],
                }
            ],
        }
        text = generate(load_spec(json.dumps(wide)))
        self.assertIn("FRAME_ACTION_TICK_OFFSET: u32 = 0u32", text)
        self.assertIn("FRAME_ACTION_VERB_OFFSET: u32 = 8u32", text)
        self.assertIn("FRAME_ACTION_OPERAND_OFFSET: u32 = 12u32", text)

    def test_output_is_deterministic(self) -> None:
        self.assertEqual(generate(load_spec(json.dumps(SPEC))), generate(load_spec(json.dumps(SPEC))))

    def test_digest_tracks_spec_content(self) -> None:
        spec = load_spec(json.dumps(SPEC))
        self.assertNotEqual(render(spec, "a" * 64), render(spec, "b" * 64))


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._dir.name)
        self.spec_path = self.root / "frames.json"
        self.spec_path.write_text(json.dumps(SPEC), encoding="utf-8")
        self.out_path = self.root / "generated.blood"

    def tearDown(self) -> None:
        self._dir.cleanup()

    def invoke(self, *argv: str) -> int:
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return main(list(argv))

    def check_args(self) -> list[str]:
        return ["--spec", str(self.spec_path), "--out", str(self.out_path), "--check"]

    def test_writes_then_checks(self) -> None:
        self.assertEqual(self.invoke("--spec", str(self.spec_path), "--out", str(self.out_path)), 0)
        self.assertTrue(self.out_path.exists())
        self.assertEqual(self.invoke(*self.check_args()), 0)

    def test_check_fails_on_stale_output(self) -> None:
        self.out_path.write_text("// stale\n", encoding="utf-8")
        self.assertEqual(self.invoke(*self.check_args()), 1)

    def test_check_fails_on_missing_output(self) -> None:
        self.assertEqual(self.invoke(*self.check_args()), 2)

    def test_bad_spec_exits_two(self) -> None:
        self.spec_path.write_text("{not json", encoding="utf-8")
        self.assertEqual(self.invoke("--spec", str(self.spec_path), "--out", str(self.out_path)), 2)

    def test_committed_generated_file_is_current(self) -> None:
        committed = REPO_ROOT / "packages" / "mc_proto" / "src" / "generated.blood"
        self.assertTrue(committed.exists(), "packages/mc_proto/src/generated.blood is missing")
        expected = generate_from_path(REPO_ROOT / "tools" / "codegen" / "spec" / "frames.json")
        self.assertEqual(committed.read_text(encoding="utf-8"), expected)


if __name__ == "__main__":
    unittest.main()

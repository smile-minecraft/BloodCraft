"""Contract between the Blood observation snapshot and the SDK frame decoder.

packages/mc_core/src/shm/observation.blood mirrors McObservationFrame word by
word. The SDK decodes those words through bloodcraft_sdk.abi: observation fields
at OBS_FIELDS, entity rows at ENTITY_WORD_FIELDS and cluster rows at
CLUSTER_WORD_FIELDS. Parsing the Blood source keeps this gate runnable with
the standard library alone, so a field reorder or type drift on either side
fails here before a live frame reaches the SDK.
"""

from __future__ import annotations

import pathlib
import re
import sys
import unittest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "sdk" / "python" / "src"))

from bloodcraft_sdk import abi

SNAPSHOT_SOURCE = _ROOT / "packages" / "mc_core" / "src" / "shm" / "observation.blood"

FIELD_LINE = re.compile(r"^pub\s+(\w+)\s*:\s*(.+?)\s*$")


def _source_without_comments() -> str:
    text = SNAPSHOT_SOURCE.read_text(encoding="utf-8")
    return re.sub(r"//[^\n]*", "", text)


def parse_struct_fields(name: str) -> list[tuple[str, str]]:
    text = _source_without_comments()
    pattern = re.compile(r"^pub struct " + re.escape(name) + r" \{([^}]*)\}", re.M | re.S)
    match = pattern.search(text)
    if match is None:
        raise AssertionError(f"pub struct {name} missing from {SNAPSHOT_SOURCE}")
    fields: list[tuple[str, str]] = []
    for raw in match.group(1).splitlines():
        line = raw.strip()
        if not line:
            continue
        field = FIELD_LINE.fullmatch(line)
        if field is None:
            raise AssertionError(f"unparsed field line in {name}: {line!r}")
        fields.append((field.group(1), field.group(2).strip()))
    return fields


class ObservationSnapshotLayoutTests(unittest.TestCase):
    def test_snapshot_fields_follow_sdk_observation_word_order(self) -> None:
        fields = parse_struct_fields("ObservationSnapshot")
        names = [name for name, _ in fields]
        expected = [
            name
            for name in abi.OBS_FIELDS
            if name not in ("seq", "tick_ms", "reserved")
        ]
        self.assertEqual(
            names,
            expected,
            "snapshot fields must follow the SDK word order; seq, tick_ms and "
            "reserved are stamped by the frame writer",
        )

    def test_snapshot_field_types_match_the_sdk_layout(self) -> None:
        fields = dict(parse_struct_fields("ObservationSnapshot"))
        expected: dict[str, str] = {}
        for name in (
            "pos_x",
            "pos_y",
            "pos_z",
            "yaw_milli",
            "pitch_milli",
            "vel_x",
            "vel_y",
            "vel_z",
            "health_milli",
            "hunger_milli",
        ):
            expected[name] = "i64"
        for name in (
            "own_flags",
            "dimension",
            "entity_count",
            "cluster_count",
            "goal_dims",
            "goal_hash",
        ):
            expected[name] = "u64"
        expected["goal_embedding"] = f"[i64; {abi.OBS_EMBEDDING_DIMS}]"
        expected["entities"] = f"[EntitySnapshot; {abi.OBS_ENTITIES}]"
        expected["clusters"] = f"[ClusterSnapshot; {abi.OBS_CLUSTERS}]"
        self.assertEqual(fields, expected)

    def test_entity_rows_match_sdk_word_fields(self) -> None:
        fields = parse_struct_fields("EntitySnapshot")
        self.assertEqual([name for name, _ in fields], list(abi.ENTITY_WORD_FIELDS))
        self.assertEqual(
            dict(fields),
            {
                "id": "u64",
                "kind": "i64",
                "flags": "u64",
                "pos_x": "i64",
                "pos_y": "i64",
                "pos_z": "i64",
                "distance_milli": "i64",
                "health_milli": "i64",
            },
        )
        self.assertEqual(len(fields), abi.OBS_ENTITY_WORDS)

    def test_cluster_rows_match_sdk_word_fields(self) -> None:
        fields = parse_struct_fields("ClusterSnapshot")
        self.assertEqual([name for name, _ in fields], list(abi.CLUSTER_WORD_FIELDS))
        self.assertEqual(
            dict(fields),
            {
                "center_x": "i64",
                "center_y": "i64",
                "center_z": "i64",
                "weight": "u64",
                "kind": "u64",
                "score_milli": "i64",
            },
        )
        self.assertEqual(len(fields), abi.OBS_CLUSTER_WORDS)


if __name__ == "__main__":
    unittest.main()

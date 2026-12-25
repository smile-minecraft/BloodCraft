"""Unit tests for the snapshot generator (stdlib unittest only)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import pathlib
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from codegen.__main__ import main
from codegen.snapshot import (
    SNAPSHOT_FILES,
    _parse_recipes,
    SnapshotError,
    generate_snapshot,
    load_snapshot,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
SNAPSHOT = REPO_ROOT / "tools" / "codegen" / "spec" / "26.1"
GENERATED = REPO_ROOT / "packages" / "mc_proto" / "src" / "generated"
EXPECTED_FILES = {
    "blocks.blood",
    "entities.blood",
    "items.blood",
    "particles.blood",
    "protocol.blood",
    "recipes.blood",
}


def _unescape(text: str) -> str:
    return text.replace("\\n", "\n").replace('\\"', '"').replace("\\\\", "\\")


def _literal(text: str, name: str) -> str:
    match = re.search(rf'^pub const {name}: str = "(.*)"$', text, flags=re.MULTILINE)
    if match is None:
        raise AssertionError(f"{name} string literal is missing")
    return _unescape(match.group(1))


def _invoke(*argv: str) -> int:
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return main(list(argv))


class DeterminismTests(unittest.TestCase):
    def test_repeated_generation_is_byte_identical(self) -> None:
        first = generate_snapshot(SNAPSHOT)
        second = generate_snapshot(SNAPSHOT)
        self.assertEqual(sorted(first.files), sorted(second.files))
        self.assertEqual(sorted(first.files), sorted(EXPECTED_FILES))
        for name in sorted(first.files):
            self.assertEqual(first.files[name].encode("utf-8"), second.files[name].encode("utf-8"), name)

    def test_cli_writes_identical_bytes_in_two_directories(self) -> None:
        with tempfile.TemporaryDirectory() as one, tempfile.TemporaryDirectory() as two:
            first = pathlib.Path(one)
            second = pathlib.Path(two)
            self.assertEqual(_invoke("--snapshot", str(SNAPSHOT), "--generated", str(first)), 0)
            self.assertEqual(_invoke("--snapshot", str(SNAPSHOT), "--generated", str(second)), 0)
            self.assertEqual(sorted(p.name for p in first.glob("*.blood")), sorted(EXPECTED_FILES))
            for name in sorted(EXPECTED_FILES):
                self.assertEqual((first / name).read_bytes(), (second / name).read_bytes(), name)

    def test_committed_generated_files_are_current(self) -> None:
        outputs = generate_snapshot(SNAPSHOT)
        self.assertEqual(sorted(p.name for p in GENERATED.glob("*.blood")), sorted(EXPECTED_FILES))
        for name, rendered in outputs.files.items():
            committed = GENERATED / name
            self.assertTrue(committed.exists(), f"missing {committed}")
            self.assertEqual(committed.read_text(encoding="utf-8"), rendered, name)


class CheckModeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._dir = tempfile.TemporaryDirectory()
        self.generated = pathlib.Path(self._dir.name) / "generated"
        self.assertEqual(_invoke("--snapshot", str(SNAPSHOT), "--generated", str(self.generated)), 0)

    def tearDown(self) -> None:
        self._dir.cleanup()

    def check(self) -> int:
        return _invoke("--snapshot", str(SNAPSHOT), "--generated", str(self.generated), "--check")

    def test_check_accepts_fresh_output(self) -> None:
        self.assertEqual(self.check(), 0)

    def test_check_fails_on_stale_output(self) -> None:
        path = self.generated / "blocks.blood"
        path.write_text(path.read_text(encoding="utf-8") + "// drift\n", encoding="utf-8")
        self.assertEqual(self.check(), 1)

    def test_check_fails_on_stale_protocol_output(self) -> None:
        path = self.generated / "protocol.blood"
        text = path.read_text(encoding="utf-8")
        path.write_text(text.replace("1u16", "2u16", 1), encoding="utf-8")
        self.assertEqual(self.check(), 1)

    def test_check_fails_on_missing_output(self) -> None:
        (self.generated / "entities.blood").unlink()
        self.assertEqual(self.check(), 2)

    def test_check_fails_on_extra_generated_file(self) -> None:
        (self.generated / "rogue.blood").write_text("namespace mc_proto\n", encoding="utf-8")
        self.assertEqual(self.check(), 1)


class SnapshotIntegrityTests(unittest.TestCase):
    def _copy_snapshot(self, target: pathlib.Path) -> pathlib.Path:
        destination = target / "26.1"
        shutil.copytree(SNAPSHOT, destination)
        return destination

    def test_detects_modified_data_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = self._copy_snapshot(pathlib.Path(tmp))
            blocks = copy / "blocks.json"
            blocks.write_text(blocks.read_text(encoding="utf-8") + " ", encoding="utf-8")
            with self.assertRaisesRegex(SnapshotError, "does not match SHA256SUMS"):
                load_snapshot(copy)

    def test_detects_missing_snapshot_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = self._copy_snapshot(pathlib.Path(tmp))
            (copy / "particles.json").unlink()
            with self.assertRaises(SnapshotError):
                load_snapshot(copy)

    def test_detects_wrong_protocol_version_even_with_matching_sums(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            copy = self._copy_snapshot(pathlib.Path(tmp))
            version_path = copy / "version.json"
            version = json.loads(version_path.read_text(encoding="utf-8"))
            version["version"] = 774
            version_path.write_text(json.dumps(version, indent=2) + "\n", encoding="utf-8")
            digest = hashlib.sha256(version_path.read_bytes()).hexdigest()
            sums_path = copy / "SHA256SUMS"
            lines = []
            for line in sums_path.read_text(encoding="utf-8").splitlines():
                if line.endswith("  version.json"):
                    lines.append(f"{digest}  version.json")
                else:
                    lines.append(line)
            sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaisesRegex(SnapshotError, "not the pinned 775"):
                load_snapshot(copy)

    def test_snapshot_directory_holds_only_pinned_files(self) -> None:
        entries = sorted(path.name for path in SNAPSHOT.iterdir())
        expected = sorted([*SNAPSHOT_FILES, "SHA256SUMS", "SOURCE", "NOTICE.md"])
        self.assertEqual(entries, expected)

    def test_notice_carries_source_commit_and_license(self) -> None:
        notice = (SNAPSHOT / "NOTICE.md").read_text(encoding="utf-8")
        self.assertIn("PrismarineJS/minecraft-data", notice)
        self.assertIn("0472b895985a7be903a86dfd8ce814c1edb8d8d2", notice)
        self.assertIn("MIT License", notice)
        self.assertIn("Mojang", notice)

    def test_repository_has_no_game_archives_or_mojang_assets(self) -> None:
        forbidden = {".jar", ".class", ".mca", ".mcr", ".nbt", ".mcfunction", ".mcmeta", ".ogg"}
        skipped = {".git", ".blood", ".tmp", "build", "native", "node_modules"}
        offenders: list[str] = []
        for path in REPO_ROOT.rglob("*"):
            relative = path.relative_to(REPO_ROOT)
            if any(part in skipped for part in relative.parts):
                continue
            if path.is_file() and path.suffix.lower() in forbidden:
                offenders.append(str(relative))
        self.assertEqual(offenders, [])


class KnownValueTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.outputs = generate_snapshot(SNAPSHOT)
        cls.protocol = json.loads((SNAPSHOT / "protocol.json").read_text(encoding="utf-8"))
        cls.blocks = json.loads((SNAPSHOT / "blocks.json").read_text(encoding="utf-8"))
        cls.entities = json.loads((SNAPSHOT / "entities.json").read_text(encoding="utf-8"))
        cls.particles = json.loads((SNAPSHOT / "particles.json").read_text(encoding="utf-8"))

    def _snapshot_packet_id(self, state: str, direction: str, name: str) -> int:
        types = self.protocol[state][direction]["types"]
        fields = types["packet"][1]
        mappings = fields[0]["type"][1]["mappings"]
        for key, value in mappings.items():
            if value == name:
                return int(key, 16) if key.lower().startswith("0x") else int(key)
        raise AssertionError(f"{state}/{direction} has no packet {name}")

    def test_packet_ids_match_the_protocol_snapshot(self) -> None:
        text = self.outputs.files["protocol.blood"]
        expected = {
            "PACKET_STATUS_TO_CLIENT_SERVER_INFO_ID": ("status", "toClient", "server_info"),
            "PACKET_LOGIN_TO_SERVER_LOGIN_START_ID": ("login", "toServer", "login_start"),
            "PACKET_LOGIN_TO_CLIENT_SUCCESS_ID": ("login", "toClient", "success"),
            "PACKET_CONFIGURATION_TO_CLIENT_DISCONNECT_ID": (
                "configuration",
                "toClient",
                "disconnect",
            ),
            "PACKET_PLAY_TO_CLIENT_SPAWN_ENTITY_ID": ("play", "toClient", "spawn_entity"),
            "PACKET_PLAY_TO_CLIENT_KEEP_ALIVE_ID": ("play", "toClient", "keep_alive"),
            "PACKET_PLAY_TO_SERVER_TELEPORT_CONFIRM_ID": ("play", "toServer", "teleport_confirm"),
        }
        for const, (state, direction, name) in expected.items():
            packet_id = self._snapshot_packet_id(state, direction, name)
            self.assertIn(f"pub const {const}: u16 = {packet_id}u16", text)

    def test_packet_table_rows_match_the_snapshot(self) -> None:
        text = self.outputs.files["protocol.blood"]
        blob = _literal(text, "PROTOCOL_STRINGS")
        packets = self.outputs.protocol.packets
        self.assertEqual(len(packets), 257)
        keep_alive = next(
            packet
            for packet in packets
            if packet.state == "play" and packet.direction == "toClient" and packet.id == 44
        )
        self.assertEqual(keep_alive.name, "keep_alive")
        self.assertEqual(blob[keep_alive.name_off : keep_alive.name_off + keep_alive.name_len], "keep_alive")
        row = (
            "    PacketEntry { state: 4u8, direction: 0u8, id: 44u16, "
            f"name_off: {keep_alive.name_off}u32, name_len: {keep_alive.name_len}u16, "
            f"node: {keep_alive.node}u32 }},"
        )
        self.assertIn(row, text)

    def test_packet_schema_for_keep_alive(self) -> None:
        model = self.outputs.protocol
        packet = next(
            entry
            for entry in model.packets
            if entry.state == "play" and entry.direction == "toClient" and entry.name == "keep_alive"
        )
        root = model.nodes[packet.node]
        self.assertEqual(root.kind, 2)
        self.assertEqual(root.b, 1)
        field = model.fields[root.a]
        self.assertEqual(
            model.strings[field.name_off : field.name_off + field.name_len].decode("ascii"),
            "keepAliveId",
        )
        field_type = model.nodes[field.node]
        self.assertEqual(field_type.kind, 0)
        self.assertEqual(model.primitives[field_type.prim], "i64")

    def test_block_state_ranges_match_the_snapshot(self) -> None:
        text = self.outputs.files["blocks.blood"]
        self.assertIn("pub const BLOCK_COUNT: u32 = 1168u32", text)
        self.assertIn("pub const BLOCK_STATE_COUNT: u32 = 29873u32", text)
        self.assertIn("pub const MAX_BLOCK_STATE_ID: u16 = 29872u16", text)
        blob = _literal(text, "BLOCK_NAMES")
        for name, block_id, minimum, maximum, default in [
            ("air", 0, 0, 0, 0),
            ("stone", 1, 1, 1, 1),
            ("water", 35, 86, 101, 86),
            ("oak_log", 49, 136, 138, 137),
        ]:
            raw = next(block for block in self.blocks if block["name"] == name)
            self.assertEqual(
                (raw["id"], raw["minStateId"], raw["maxStateId"], raw["defaultState"]),
                (block_id, minimum, maximum, default),
            )
            pattern = re.compile(
                r"^    BlockStateRange \{ block: "
                + str(block_id)
                + r"u16, name_off: (\d+)u32, name_len: (\d+)u16, min_state: "
                + str(minimum)
                + r"u16, max_state: "
                + str(maximum)
                + r"u16, default_state: "
                + str(default)
                + r"u16 \},$",
                flags=re.MULTILINE,
            )
            match = pattern.search(text)
            self.assertIsNotNone(match, name)
            assert match is not None
            offset = int(match.group(1))
            length = int(match.group(2))
            self.assertEqual(blob[offset : offset + length], name)

    def test_entity_and_particle_tables_match_the_snapshot(self) -> None:
        entities_text = self.outputs.files["entities.blood"]
        entity_blob = _literal(entities_text, "ENTITY_NAMES")
        self.assertIn("pub const ENTITY_TYPE_COUNT: u32 = 157u32", entities_text)
        for entity_id, name in [(0, "acacia_boat"), (32, "creeper"), (100, "pig")]:
            raw = next(item for item in self.entities if item["id"] == entity_id)
            self.assertEqual(raw["name"], name)
            match = re.search(
                rf"^    EntityType \{{ id: {entity_id}u16, internal_id: (\d+)u16, "
                r"name_off: (\d+)u32, name_len: (\d+)u16 \},$",
                entities_text,
                flags=re.MULTILINE,
            )
            self.assertIsNotNone(match, name)
            assert match is not None
            self.assertEqual(int(match.group(1)), raw["internalId"])
            offset = int(match.group(2))
            length = int(match.group(3))
            self.assertEqual(entity_blob[offset : offset + length], name)

        particles_text = self.outputs.files["particles.blood"]
        particle_blob = _literal(particles_text, "PARTICLE_NAMES")
        self.assertIn("pub const PARTICLE_TYPE_COUNT: u32 = 117u32", particles_text)
        for particle_id, name in [(0, "angry_villager"), (23, "explosion"), (32, "flame"), (45, "heart")]:
            raw = next(item for item in self.particles if item["id"] == particle_id)
            self.assertEqual(raw["name"], name)
            match = re.search(
                rf"^    ParticleType \{{ id: {particle_id}u16, name_off: (\d+)u32, "
                r"name_len: (\d+)u16 \},$",
                particles_text,
                flags=re.MULTILINE,
            )
            self.assertIsNotNone(match, name)
            assert match is not None
            offset = int(match.group(1))
            length = int(match.group(2))
            self.assertEqual(particle_blob[offset : offset + length], name)

    def test_entity_bodies_match_the_snapshot(self) -> None:
        text = self.outputs.files["entities.blood"]
        rows = re.findall(r"^    EntityBody \{ class: (\d+)u8, width: ([\d.]+)f64, height: ([\d.]+)f64 \},$", text, re.M)
        self.assertEqual(len(rows), 157)
        animal = re.search(r"ENTITY_CLASS_ANIMAL: u8 = (\d+)u8", text)
        assert animal is not None
        self.assertEqual(rows[100], (animal.group(1), "0.9", "0.9"))
        animals = {item["id"] for item in self.entities if item["type"] == "animal"}
        self.assertEqual({index for index, row in enumerate(rows) if row[0] == animal.group(1)}, animals)

    def test_items_and_recipes_match_the_snapshot(self) -> None:
        items = json.loads((SNAPSHOT / "items.json").read_text(encoding="utf-8"))
        recipes = json.loads((SNAPSHOT / "recipes.json").read_text(encoding="utf-8"))
        text = self.outputs.files["items.blood"]
        names = _literal(text, "ITEM_NAMES").rstrip("\n").split("\n")
        self.assertEqual(names, [item["name"] for item in sorted(items, key=lambda item: item["id"])])
        sizes = [int(n) for n in re.findall(r"(\d+)u8,", text.split("ITEM_STACK_SIZES", 1)[1])]
        self.assertEqual(sizes[names.index("wooden_pickaxe")], 1)
        self.assertEqual(len(sizes), len(names))

        table = self.outputs.files["recipes.blood"]
        rows = [
            tuple(int(n) for n in row)
            for row in re.findall(
                r"CraftingRecipe \{ result: (\d+)u16, count: (\d+)u8, width: (\d+)u8, "
                r"height: (\d+)u8, cell_off: (\d+)u32, cell_len: (\d+)u8 \}",
                table,
            )
        ]
        cells = [int(n) for n in re.findall(r"(\d+)u16,", table.split("CRAFTING_CELLS", 1)[1])]
        self.assertEqual(len(rows), sum(len(group) for group in recipes.values()))
        for result, count, width, height, offset, length in rows:
            shape = cells[offset : offset + length]
            if width:
                self.assertEqual(width * height, length)
                wanted = {
                    "inShape": [[c or None for c in shape[y * width : (y + 1) * width]] for y in range(height)],
                    "result": {"id": result, "count": count},
                }
            else:
                wanted = {"ingredients": shape, "result": {"id": result, "count": count}}
            self.assertIn(wanted, recipes[str(result)])

    def test_a_recipe_naming_an_unknown_item_is_refused(self) -> None:
        for recipe in (
            {"ingredients": [2], "result": {"id": 1, "count": 1}},
            {"inShape": [[1], [1, 1]], "result": {"id": 1, "count": 1}},
            {"ingredients": [1], "result": {"id": 1, "count": 0}},
            {"result": {"id": 1, "count": 1}},
        ):
            with self.subTest(recipe=recipe), self.assertRaises(SnapshotError):
                _parse_recipes({"1": [recipe]}, 2)

    def test_version_constants_match_the_snapshot(self) -> None:
        version = json.loads((SNAPSHOT / "version.json").read_text(encoding="utf-8"))
        text = self.outputs.files["protocol.blood"]
        self.assertIn(f"pub const PROTOCOL_VERSION: u32 = {version['version']}u32", text)
        self.assertIn(f'pub const PROTOCOL_MINECRAFT_VERSION: str = "{version["minecraftVersion"]}"', text)
        self.assertIn(f"pub const PACKET_COUNT: u32 = 257u32", text)
        self.assertIn("pub const PACKET_COUNT_PLAY_TO_CLIENT: u32 = 141u32", text)
        self.assertIn("pub const PACKET_COUNT_PLAY_TO_SERVER: u32 = 69u32", text)

    def test_generated_headers_point_at_the_pinned_snapshot(self) -> None:
        source = (SNAPSHOT / "SOURCE").read_text(encoding="utf-8")
        commit = next(line.split(":", 1)[1].strip() for line in source.splitlines() if line.startswith("commit:"))
        digest = hashlib.sha256((SNAPSHOT / "SHA256SUMS").read_bytes()).hexdigest()
        for name, text in self.outputs.files.items():
            self.assertIn("// GENERATED FILE - DO NOT EDIT.", text, name)
            self.assertIn(f"// commit: {commit}", text, name)
            self.assertIn(f"// snapshot sha256 (SHA256SUMS): {digest}", text, name)
            self.assertTrue(text.endswith("\n"), name)


if __name__ == "__main__":
    unittest.main()

"""Snapshot codegen for the pinned minecraft-data source.

Reads the pinned snapshot in tools/codegen/spec/26.1 (PrismarineJS/minecraft-data,
MIT) and renders Blood tables:

  protocol.blood   packet ids per connection state and direction, plus the
                   packet field schema as an indexed type graph
  blocks.blood     one compact state-id range per block
  entities.blood   entity type ids, classes and bounding boxes
  items.blood      item ids, names and stack sizes
  particles.blood  particle type ids
  recipes.blood    crafting-grid recipes as item ids

The snapshot is verified against its SHA256SUMS before anything is rendered, so
a modified or incomplete data file fails instead of producing different output.
Everything here is Python standard library only and output order never depends
on dict insertion order, so two runs on the same snapshot are byte identical.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from dataclasses import dataclass
from typing import cast

SNAPSHOT_FILES = (
    "blocks.json",
    "entities.json",
    "items.json",
    "particles.json",
    "protocol.json",
    "recipes.json",
    "version.json",
)
EXPECTED_PROTOCOL_VERSION = 775
EXPECTED_MINECRAFT_VERSION = "26.1"

STATES = ("handshaking", "status", "login", "configuration", "play")
DIRECTIONS = ("toClient", "toServer")
DIRECTION_CONSTS = ("TO_CLIENT", "TO_SERVER")

# Global definitions whose value is "native" or absent are implemented by the
# codec instead of being composed from other types. Construct names describe a
# node shape and are never valid bare type references; the rest are scalars.
CONSTRUCT_NAMES = frozenset(
    {
        "array",
        "bitfield",
        "bitflags",
        "buffer",
        "container",
        "entityMetadataLoop",
        "mapper",
        "native",
        "option",
        "pstring",
        "registryEntryHolder",
        "registryEntryHolderSet",
        "switch",
        "topBitSetTerminatedArray",
    }
)

NAME_PATTERN = re.compile(r"^[a-z0-9_]+$")
SHA_LINE = re.compile(r"^([0-9a-f]{64})  ([A-Za-z0-9_.-]+)$")
SOURCE_LINE = re.compile(r"^([a-z]+):\s*(.+)$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")

NO_NODE = 0xFFFFFFFF

KIND_PRIMITIVE = 0
KIND_NAMED = 1
KIND_CONTAINER = 2
KIND_ARRAY = 3
KIND_SWITCH = 4
KIND_MAPPER = 5
KIND_BITFIELD = 6
KIND_BITFLAGS = 7
KIND_OPTION = 8
KIND_BUFFER = 9
KIND_PSTRING = 10
KIND_REGISTRY_HOLDER = 11
KIND_REGISTRY_HOLDER_SET = 12
KIND_ENTITY_METADATA_LOOP = 13
KIND_TOP_BIT_SET_TERMINATED_ARRAY = 14

KIND_CONSTS = (
    ("TYPE_KIND_PRIMITIVE", KIND_PRIMITIVE),
    ("TYPE_KIND_NAMED", KIND_NAMED),
    ("TYPE_KIND_CONTAINER", KIND_CONTAINER),
    ("TYPE_KIND_ARRAY", KIND_ARRAY),
    ("TYPE_KIND_SWITCH", KIND_SWITCH),
    ("TYPE_KIND_MAPPER", KIND_MAPPER),
    ("TYPE_KIND_BITFIELD", KIND_BITFIELD),
    ("TYPE_KIND_BITFLAGS", KIND_BITFLAGS),
    ("TYPE_KIND_OPTION", KIND_OPTION),
    ("TYPE_KIND_BUFFER", KIND_BUFFER),
    ("TYPE_KIND_PSTRING", KIND_PSTRING),
    ("TYPE_KIND_REGISTRY_HOLDER", KIND_REGISTRY_HOLDER),
    ("TYPE_KIND_REGISTRY_HOLDER_SET", KIND_REGISTRY_HOLDER_SET),
    ("TYPE_KIND_ENTITY_METADATA_LOOP", KIND_ENTITY_METADATA_LOOP),
    ("TYPE_KIND_TOP_BIT_SET_TERMINATED_ARRAY", KIND_TOP_BIT_SET_TERMINATED_ARRAY),
)

# TypeNode.flags meanings, one bit per kind.
FLAG_ARRAY_COUNT_NAME = 1
FLAG_BUFFER_COUNT_FIXED = 1
FLAG_FIELD_ANON = 1


# minecraft-data's entity `type`, numbered by position in the generated table.
ENTITY_CLASSES = (
    "other",
    "player",
    "projectile",
    "living",
    "mob",
    "hostile",
    "animal",
    "passive",
    "ambient",
    "water_creature",
)


class SnapshotError(Exception):
    """The snapshot is missing, corrupt, or does not match the pinned version."""


@dataclass(frozen=True)
class BlockEntry:
    block_id: int
    name: str
    min_state: int
    max_state: int
    default_state: int


@dataclass(frozen=True)
class EntityEntry:
    id: int
    internal_id: int
    name: str
    kind: str
    width: float
    height: float


@dataclass(frozen=True)
class ItemEntry:
    id: int
    name: str
    stack_size: int


@dataclass(frozen=True)
class RecipeEntry:
    """One crafting-grid recipe. `width` is 0 for a shapeless recipe; an empty
    cell of a shaped one is item 0 (air)."""

    result: int
    count: int
    width: int
    height: int
    cells: tuple[int, ...]


@dataclass(frozen=True)
class ParticleEntry:
    id: int
    name: str


@dataclass(frozen=True)
class Snapshot:
    directory: pathlib.Path
    commit: str
    source_url: str
    path: str
    digest: str
    protocol_version: int
    minecraft_version: str
    blocks: tuple[BlockEntry, ...]
    entities: tuple[EntityEntry, ...]
    items: tuple[ItemEntry, ...]
    recipes: tuple[RecipeEntry, ...]
    particles: tuple[ParticleEntry, ...]
    protocol: dict


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise SnapshotError(message)


def _int(value: object, where: str) -> int:
    _require(type(value) is int, f"{where}: expected an integer")
    return cast(int, value)


def _ascii(value: object, where: str) -> str:
    _require(isinstance(value, str) and value != "", f"{where}: expected a non-empty string")
    assert isinstance(value, str)
    for char in value:
        code = ord(char)
        _require(32 <= code < 127 and char != "\\", f"{where}: {value!r} is not printable ASCII without backslashes")
    return value


def _load_json(directory: pathlib.Path, name: str) -> object:
    path = directory / name
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise SnapshotError(f"cannot read {path}: {error}") from error
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise SnapshotError(f"{path} is not valid JSON: {error}") from error


def _verify_files(directory: pathlib.Path) -> tuple[str, str, str, str]:
    sums_path = directory / "SHA256SUMS"
    try:
        sums_text = sums_path.read_text(encoding="utf-8")
    except OSError as error:
        raise SnapshotError(f"cannot read {sums_path}: {error}") from error
    expected: dict[str, str] = {}
    for line in sums_text.splitlines():
        if not line.strip():
            continue
        match = SHA_LINE.match(line)
        if match is None:
            raise SnapshotError(f"{sums_path}: malformed line {line!r}")
        digest, name = match.groups()
        if name in expected:
            raise SnapshotError(f"{sums_path}: duplicate entry {name}")
        expected[name] = digest
    _require(
        set(expected) == set(SNAPSHOT_FILES),
        f"{sums_path}: expected checksums for {sorted(SNAPSHOT_FILES)}, found {sorted(expected)}",
    )
    for name in SNAPSHOT_FILES:
        path = directory / name
        try:
            data = path.read_bytes()
        except OSError as error:
            raise SnapshotError(f"cannot read {path}: {error}") from error
        actual = hashlib.sha256(data).hexdigest()
        _require(actual == expected[name], f"{path}: sha256 {actual} does not match SHA256SUMS")

    source_path = directory / "SOURCE"
    try:
        source_text = source_path.read_text(encoding="utf-8")
    except OSError as error:
        raise SnapshotError(f"cannot read {source_path}: {error}") from error
    fields: dict[str, str] = {}
    for line in source_text.splitlines():
        if not line.strip():
            continue
        match = SOURCE_LINE.match(line)
        if match is None:
            raise SnapshotError(f"{source_path}: malformed line {line!r}")
        fields[match.group(1)] = match.group(2).strip()
    _require(
        set(fields) == {"source", "commit", "path"},
        f"{source_path}: expected source, commit and path lines",
    )
    _require(HEX40.match(fields["commit"]) is not None, f"{source_path}: commit is not a 40 hex digit sha")
    _require(fields["source"].startswith("https://"), f"{source_path}: source must be an https URL")
    _require(fields["path"] == "data/pc/26.1", f"{source_path}: unexpected path {fields['path']!r}")
    digest = hashlib.sha256(sums_text.encode("utf-8")).hexdigest()
    return fields["source"], fields["commit"], fields["path"], digest


def _name(value: object, where: str) -> str:
    text = _ascii(value, where)
    _require(NAME_PATTERN.match(text) is not None, f"{where}: {text!r} is not a lowercase identifier")
    return text


def _parse_version(raw: object) -> tuple[int, str]:
    _require(isinstance(raw, dict), "version.json: expected an object")
    assert isinstance(raw, dict)
    version = _int(raw.get("version"), "version.json.version")
    minecraft = _ascii(raw.get("minecraftVersion"), "version.json.minecraftVersion")
    _require(raw.get("releaseType") == "release", "version.json: releaseType must be release")
    _require(raw.get("majorVersion") == minecraft, "version.json: majorVersion must match minecraftVersion")
    _require(
        version == EXPECTED_PROTOCOL_VERSION,
        f"version.json: protocol {version} is not the pinned {EXPECTED_PROTOCOL_VERSION}",
    )
    _require(
        minecraft == EXPECTED_MINECRAFT_VERSION,
        f"version.json: Minecraft {minecraft} is not the pinned {EXPECTED_MINECRAFT_VERSION}",
    )
    return version, minecraft


def _parse_blocks(raw: object) -> tuple[BlockEntry, ...]:
    _require(isinstance(raw, list) and raw, "blocks.json: expected a non-empty list")
    assert isinstance(raw, list)
    entries: list[BlockEntry] = []
    seen_ids: set[int] = set()
    seen_names: set[str] = set()
    for index, item in enumerate(raw):
        where = f"blocks.json[{index}]"
        _require(isinstance(item, dict), f"{where}: expected an object")
        assert isinstance(item, dict)
        block_id = _int(item.get("id"), where + ".id")
        name = _name(item.get("name"), where + ".name")
        min_state = _int(item.get("minStateId"), where + ".minStateId")
        max_state = _int(item.get("maxStateId"), where + ".maxStateId")
        default_state = _int(item.get("defaultState"), where + ".defaultState")
        _require(0 <= block_id <= 0xFFFF, f"{where}: id {block_id} does not fit a u16")
        _require(0 <= min_state <= max_state <= 0xFFFF, f"{where}: invalid state range {min_state}..{max_state}")
        _require(min_state <= default_state <= max_state, f"{where}: defaultState outside its range")
        _require(block_id not in seen_ids, f"{where}: duplicate block id {block_id}")
        _require(name not in seen_names, f"{where}: duplicate block name {name}")
        seen_ids.add(block_id)
        seen_names.add(name)
        entries.append(BlockEntry(block_id, name, min_state, max_state, default_state))
    entries.sort(key=lambda entry: entry.block_id)
    _require(
        [entry.block_id for entry in entries] == list(range(len(entries))),
        "blocks.json: block ids must be contiguous from 0",
    )
    next_state = 0
    for entry in entries:
        _require(
            entry.min_state == next_state,
            f"blocks.json: block {entry.name} starts at state {entry.min_state}, expected {next_state}",
        )
        next_state = entry.max_state + 1
    return tuple(entries)


def _parse_entities(raw: object) -> tuple[EntityEntry, ...]:
    _require(isinstance(raw, list) and raw, "entities.json: expected a non-empty list")
    assert isinstance(raw, list)
    entries: list[EntityEntry] = []
    seen_ids: set[int] = set()
    seen_internal: set[int] = set()
    seen_names: set[str] = set()
    for index, item in enumerate(raw):
        where = f"entities.json[{index}]"
        _require(isinstance(item, dict), f"{where}: expected an object")
        assert isinstance(item, dict)
        entity_id = _int(item.get("id"), where + ".id")
        internal_id = _int(item.get("internalId"), where + ".internalId")
        name = _name(item.get("name"), where + ".name")
        _require(0 <= entity_id <= 0xFFFF, f"{where}: id {entity_id} does not fit a u16")
        _require(0 <= internal_id <= 0xFFFF, f"{where}: internalId {internal_id} does not fit a u16")
        _require(entity_id not in seen_ids, f"{where}: duplicate id {entity_id}")
        _require(internal_id not in seen_internal, f"{where}: duplicate internalId {internal_id}")
        _require(name not in seen_names, f"{where}: duplicate name {name}")
        seen_ids.add(entity_id)
        seen_internal.add(internal_id)
        seen_names.add(name)
        kind = _name(item.get("type"), where + ".type")
        _require(kind in ENTITY_CLASSES, f"{where}: unknown entity type {kind!r}")
        width = _extent(item.get("width"), where + ".width")
        height = _extent(item.get("height"), where + ".height")
        entries.append(EntityEntry(entity_id, internal_id, name, kind, width, height))
    entries.sort(key=lambda entry: entry.id)
    _require(
        [entry.id for entry in entries] == list(range(len(entries))),
        "entities.json: entity ids must be contiguous from 0",
    )
    return tuple(entries)


def _extent(value: object, where: str) -> float:
    _require(type(value) in (int, float), f"{where}: expected a number")
    extent = float(cast(float, value))
    _require(0.0 <= extent <= 64.0, f"{where}: {extent} is not a plausible size")
    return extent


def _parse_items(raw: object) -> tuple[ItemEntry, ...]:
    _require(isinstance(raw, list) and raw, "items.json: expected a non-empty list")
    assert isinstance(raw, list)
    entries: list[ItemEntry] = []
    seen_names: set[str] = set()
    for index, item in enumerate(raw):
        where = f"items.json[{index}]"
        _require(isinstance(item, dict), f"{where}: expected an object")
        assert isinstance(item, dict)
        item_id = _int(item.get("id"), where + ".id")
        name = _name(item.get("name"), where + ".name")
        stack_size = _int(item.get("stackSize"), where + ".stackSize")
        _require(1 <= stack_size <= 99, f"{where}: stackSize {stack_size} is not 1..99")
        _require(name not in seen_names, f"{where}: duplicate name {name}")
        seen_names.add(name)
        entries.append(ItemEntry(item_id, name, stack_size))
    entries.sort(key=lambda entry: entry.id)
    _require(
        [entry.id for entry in entries] == list(range(len(entries))),
        "items.json: item ids must be contiguous from 0",
    )
    _require(entries[0].name == "air" and len(entries) <= 0xFFFF, "items.json: item 0 must be air")
    return tuple(entries)


def _parse_recipes(raw: object, item_count: int) -> tuple[RecipeEntry, ...]:
    _require(isinstance(raw, dict) and raw, "recipes.json: expected a non-empty object")
    assert isinstance(raw, dict)

    def item_id(value: object, where: str) -> int:
        found = _int(value, where)
        _require(0 < found < item_count, f"{where}: item {found} does not exist")
        return found

    entries: list[RecipeEntry] = []
    for key in raw:
        _require(isinstance(key, str) and key.isdigit(), f"recipes.json: bad key {key!r}")
    for key in sorted(raw, key=int):
        _require(isinstance(raw[key], list) and raw[key], f"recipes.json[{key}]: expected recipes")
        for index, recipe in enumerate(raw[key]):
            where = f"recipes.json[{key}][{index}]"
            _require(isinstance(recipe, dict), f"{where}: expected an object")
            result = recipe.get("result")
            _require(isinstance(result, dict), f"{where}.result: expected an object")
            product = item_id(result.get("id"), where + ".result.id")
            _require(product == int(key), f"{where}: result {product} is filed under {key}")
            count = _int(result.get("count"), where + ".result.count")
            _require(1 <= count <= 99, f"{where}: result count {count} is not 1..99")
            _require(("inShape" in recipe) != ("ingredients" in recipe), f"{where}: shaped or shapeless")
            if "inShape" in recipe:
                rows = recipe["inShape"]
                _require(isinstance(rows, list) and 1 <= len(rows) <= 3, f"{where}: bad shape")
                _require(all(isinstance(row, list) for row in rows), f"{where}: bad shape")
                width, height = len(rows[0]), len(rows)
                _require(1 <= width <= 3 and all(len(row) == width for row in rows), f"{where}: bad shape")
                cells = tuple(0 if c is None else item_id(c, where) for row in rows for c in row)
            else:
                width, height = 0, 0
                listed = recipe["ingredients"]
                _require(isinstance(listed, list) and 1 <= len(listed) <= 9, f"{where}: bad ingredients")
                cells = tuple(item_id(c, where) for c in listed)
            _require(any(cells), f"{where}: the recipe needs nothing")
            entries.append(RecipeEntry(product, count, width, height, cells))
    return tuple(entries)


def _parse_particles(raw: object) -> tuple[ParticleEntry, ...]:
    _require(isinstance(raw, list) and raw, "particles.json: expected a non-empty list")
    assert isinstance(raw, list)
    entries: list[ParticleEntry] = []
    seen_ids: set[int] = set()
    seen_names: set[str] = set()
    for index, item in enumerate(raw):
        where = f"particles.json[{index}]"
        _require(isinstance(item, dict), f"{where}: expected an object")
        assert isinstance(item, dict)
        particle_id = _int(item.get("id"), where + ".id")
        name = _name(item.get("name"), where + ".name")
        _require(0 <= particle_id <= 0xFFFF, f"{where}: id {particle_id} does not fit a u16")
        _require(particle_id not in seen_ids, f"{where}: duplicate id {particle_id}")
        _require(name not in seen_names, f"{where}: duplicate name {name}")
        seen_ids.add(particle_id)
        seen_names.add(name)
        entries.append(ParticleEntry(particle_id, name))
    entries.sort(key=lambda entry: entry.id)
    _require(
        [entry.id for entry in entries] == list(range(len(entries))),
        "particles.json: particle ids must be contiguous from 0",
    )
    return tuple(entries)


def load_snapshot(directory: pathlib.Path) -> Snapshot:
    directory = pathlib.Path(directory)
    _require(directory.is_dir(), f"snapshot directory {directory} does not exist")
    source_url, commit, path, digest = _verify_files(directory)
    protocol_version, minecraft_version = _parse_version(_load_json(directory, "version.json"))
    blocks = _parse_blocks(_load_json(directory, "blocks.json"))
    entities = _parse_entities(_load_json(directory, "entities.json"))
    items = _parse_items(_load_json(directory, "items.json"))
    recipes = _parse_recipes(_load_json(directory, "recipes.json"), len(items))
    particles = _parse_particles(_load_json(directory, "particles.json"))
    protocol_raw = _load_json(directory, "protocol.json")
    _require(isinstance(protocol_raw, dict), "protocol.json: expected an object")
    protocol = cast(dict, protocol_raw)
    return Snapshot(
        directory=directory,
        commit=commit,
        source_url=source_url,
        path=path,
        digest=digest,
        protocol_version=protocol_version,
        minecraft_version=minecraft_version,
        blocks=blocks,
        entities=entities,
        items=items,
        recipes=recipes,
        particles=particles,
        protocol=protocol,
    )


class _Strings:
    """One string blob; offsets are byte offsets into the rendered literal."""

    def __init__(self) -> None:
        self._data = bytearray()
        self._offsets: dict[str, tuple[int, int]] = {}

    def add(self, value: str) -> tuple[int, int]:
        known = self._offsets.get(value)
        if known is not None:
            return known
        encoded = value.encode("ascii")
        offset = len(self._data)
        self._data.extend(encoded)
        self._data.append(0x0A)
        entry = (offset, len(encoded))
        self._offsets[value] = entry
        return entry

    def literal(self) -> str:
        text = self._data.decode("ascii")
        return (
            text.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
        )


@dataclass
class _DraftType:
    kind: int
    prim: int = 0
    flags: int = 0
    name: tuple[int, int] = (0, 0)
    aux: tuple[int, int] = (0, 0)
    a: int = 0
    b: int = 0
    c: int = 0


class _TypePool:
    def __init__(self, primitives: tuple[str, ...]) -> None:
        self.primitives = primitives
        self.prim_codes = {name: index for index, name in enumerate(primitives)}
        self.strings = _Strings()
        self.nodes: list[_DraftType] = []
        self.fields: list[tuple[tuple[int, int], int, int]] = []
        self.branches: list[tuple[tuple[int, int], int]] = []
        self.mappings: list[tuple[tuple[int, int], tuple[int, int]]] = []
        self.bitfields: list[tuple[tuple[int, int], int, int]] = []
        self.flags: list[tuple[int, int]] = []
        self._ids: dict[object, int] = {}

    def intern(self, node: tuple) -> int:
        key = node
        known = self._ids.get(key)
        if known is not None:
            return known
        kind = node[0]
        if kind == "prim":
            name = node[1]
            _require(name in self.prim_codes, f"unknown primitive {name}")
            record = _DraftType(KIND_PRIMITIVE, prim=self.prim_codes[name])
        elif kind == "named":
            record = _DraftType(KIND_NAMED, a=node[1])
        elif kind == "container":
            fields = node[1]
            start = len(self.fields)
            for field_name, anon, field_node in fields:
                child = self.intern(field_node)
                self.fields.append((self.strings.add(field_name or ""), 1 if anon else 0, child))
            record = _DraftType(KIND_CONTAINER, a=start, b=len(fields))
        elif kind == "array":
            count_node, count_name, element = node[1], node[2], node[3]
            element_id = self.intern(element)
            if count_name is not None:
                record = _DraftType(
                    KIND_ARRAY,
                    flags=FLAG_ARRAY_COUNT_NAME,
                    name=self.strings.add(count_name),
                    a=0,
                    b=element_id,
                )
            else:
                assert count_node is not None
                count_id = self.intern(count_node)
                record = _DraftType(KIND_ARRAY, a=count_id, b=element_id)
        elif kind == "switch":
            compare_to, default, branches = node[1], node[2], node[3]
            start = len(self.branches)
            for branch_key, branch_node in branches:
                child = self.intern(branch_node)
                self.branches.append((self.strings.add(branch_key), child))
            default_id = self.intern(default) if default is not None else NO_NODE
            record = _DraftType(
                KIND_SWITCH,
                name=self.strings.add(compare_to),
                a=start,
                b=len(branches),
                c=default_id,
            )
        elif kind == "mapper":
            inner, mappings = node[1], node[2]
            inner_id = self.intern(inner)
            start = len(self.mappings)
            for key_text, value_text in mappings:
                self.mappings.append((self.strings.add(key_text), self.strings.add(value_text)))
            record = _DraftType(KIND_MAPPER, a=inner_id, b=start, c=len(mappings))
        elif kind == "bitfield":
            start = len(self.bitfields)
            for member_name, size, signed in node[1]:
                self.bitfields.append((self.strings.add(member_name), size, 1 if signed else 0))
            record = _DraftType(KIND_BITFIELD, a=start, b=len(node[1]))
        elif kind == "bitflags":
            inner, flags = node[1], node[2]
            inner_id = self.intern(inner)
            start = len(self.flags)
            for flag_name in flags:
                self.flags.append(self.strings.add(flag_name))
            record = _DraftType(KIND_BITFLAGS, a=inner_id, b=start, c=len(flags))
        elif kind == "option":
            inner_id = self.intern(node[1])
            record = _DraftType(KIND_OPTION, a=inner_id)
        elif kind == "buffer":
            count_node, count_fixed = node[1], node[2]
            if count_node is not None:
                count_id = self.intern(count_node)
                record = _DraftType(KIND_BUFFER, a=count_id)
            else:
                assert count_fixed is not None
                record = _DraftType(KIND_BUFFER, flags=FLAG_BUFFER_COUNT_FIXED, b=count_fixed)
        elif kind == "pstring":
            count_id = self.intern(node[1])
            record = _DraftType(KIND_PSTRING, a=count_id)
        elif kind == "registry_holder":
            base_name, otherwise_name, otherwise = node[1], node[2], node[3]
            otherwise_id = self.intern(otherwise)
            record = _DraftType(
                KIND_REGISTRY_HOLDER,
                name=self.strings.add(base_name),
                aux=self.strings.add(otherwise_name),
                a=otherwise_id,
            )
        elif kind == "registry_holder_set":
            base_name, base, otherwise_name, otherwise = node[1], node[2], node[3], node[4]
            base_id = self.intern(base)
            otherwise_id = self.intern(otherwise)
            record = _DraftType(
                KIND_REGISTRY_HOLDER_SET,
                name=self.strings.add(base_name),
                aux=self.strings.add(otherwise_name),
                a=base_id,
                b=otherwise_id,
            )
        elif kind == "entity_metadata_loop":
            end_val, element = node[1], node[2]
            element_id = self.intern(element)
            record = _DraftType(KIND_ENTITY_METADATA_LOOP, a=end_val, b=element_id)
        elif kind == "top_bit_set_terminated_array":
            element_id = self.intern(node[1])
            record = _DraftType(KIND_TOP_BIT_SET_TERMINATED_ARRAY, a=element_id)
        else:
            raise SnapshotError(f"internal error: unknown node kind {kind}")
        node_id = len(self.nodes)
        self.nodes.append(record)
        self._ids[key] = node_id
        return node_id


def _sorted_mapping_keys(mappings: dict) -> list[str]:
    keys = [_ascii(key, "mapper.mappings key") for key in mappings]
    _require(len(set(keys)) == len(keys), "mapper: duplicate mapping keys")

    def order(key: str) -> tuple[int, int, str]:
        try:
            return (0, int(key, 0), key)
        except ValueError:
            return (1, 0, key)

    return sorted(keys, key=order)


class _ProtocolModel:
    def __init__(self, protocol: dict) -> None:
        self.protocol = protocol
        _require(isinstance(protocol.get("types"), dict), "protocol.json.types must be an object")
        self.global_defs: dict = protocol["types"]
        self._collect()

    def _collect(self) -> None:
        global_defs = self.global_defs
        native_names: list[str] = []
        self.global_named_raw: dict[str, object] = {}
        for name in sorted(global_defs):
            value = global_defs[name]
            _require(isinstance(name, str) and name != "", "protocol.json.types: invalid key")
            if value == "native" or value is None:
                native_names.append(name)
            else:
                self.global_named_raw[name] = value
        self.primitives = tuple(sorted(set(native_names) - CONSTRUCT_NAMES))
        unexpected = sorted((set(native_names) - CONSTRUCT_NAMES) - set(self.primitives))
        _require(not unexpected, f"protocol.json.types: unclassified native types {unexpected}")
        _require(
            len(self.primitives) > 0 and all(name not in CONSTRUCT_NAMES for name in self.primitives),
            "protocol.json.types: empty primitive set",
        )

        # First pass: locate every local helper type and every packet entry.
        self.local_helpers: dict[tuple[str, str], dict[str, object]] = {}
        self.packet_drafts: list[tuple[str, str, int, str, str]] = []  # state, dir, id, name, type name
        self.packet_type_raw: dict[tuple[str, str], dict[str, object]] = {}
        for state in STATES:
            state_raw = self.protocol.get(state)
            _require(isinstance(state_raw, dict), f"protocol.json.{state} must be an object")
            for direction in DIRECTIONS:
                dir_raw = state_raw.get(direction)
                _require(isinstance(dir_raw, dict), f"protocol.json.{state}.{direction} must be an object")
                types = dir_raw.get("types")
                _require(isinstance(types, dict), f"protocol.json.{state}.{direction}.types must be an object")
                _require("packet" in types, f"protocol.json.{state}.{direction}: missing dispatch packet")
                mapping, switches = self._parse_dispatch(types["packet"], f"{state}.{direction}.packet")
                _require(
                    set(mapping.values()) == set(switches),
                    f"protocol.json.{state}.{direction}: dispatch mapper and switch disagree",
                )
                payloads: set[str] = set()
                for packet_name, type_name in switches.items():
                    _require(isinstance(type_name, str) and type_name, f"dispatch switch {packet_name} bad type")
                    if type_name in types:
                        payloads.add(type_name)
                    else:
                        _require(
                            type_name in self.global_named_raw or type_name in self.primitives,
                            f"protocol.json.{state}.{direction}: packet {packet_name} type {type_name} is undefined",
                        )
                helpers: dict[str, object] = {}
                for type_name, type_raw in types.items():
                    if type_name == "packet" or type_name in payloads:
                        continue
                    helpers[type_name] = type_raw
                self.local_helpers[(state, direction)] = helpers
                self.packet_type_raw[(state, direction)] = types
                inverse = {name: key for key, name in mapping.items()}
                for packet_name in sorted(inverse, key=lambda n: inverse[n]):
                    packet_id_text = inverse[packet_name]
                    # packet_id_text is the original mapper key string; parse later.
                    self.packet_drafts.append(
                        (state, direction, packet_id_text, packet_name, switches[packet_name])
                    )

    def _parse_dispatch(self, raw: object, where: str) -> tuple[dict[str, str], dict[str, str]]:
        _require(
            isinstance(raw, list) and len(raw) == 2 and raw[0] == "container" and isinstance(raw[1], list),
            f"{where}: expected a container",
        )
        assert isinstance(raw, list) and isinstance(raw[1], list)
        fields = raw[1]
        _require(len(fields) == 2 and all(isinstance(field, dict) for field in fields), f"{where}: expected two fields")
        name_field, params_field = fields
        _require(name_field.get("name") == "name", f"{where}: field 0 must be name")
        _require(params_field.get("name") == "params", f"{where}: field 1 must be params")
        mapper_raw = name_field.get("type")
        _require(
            isinstance(mapper_raw, list) and len(mapper_raw) == 2 and mapper_raw[0] == "mapper",
            f"{where}: name field must be a mapper",
        )
        mapper_arg = mapper_raw[1]
        _require(isinstance(mapper_arg, dict), f"{where}: mapper argument must be an object")
        _require(mapper_arg.get("type") == "varint", f"{where}: dispatch mapper must use varint")
        mappings_raw = mapper_arg.get("mappings")
        _require(isinstance(mappings_raw, dict), f"{where}: mapper mappings must be an object")
        mapping: dict[str, str] = {}
        seen_names: set[str] = set()
        seen_keys: set[str] = set()
        for key, value in mappings_raw.items():
            key_text = _ascii(key, where + ".mappings key")
            _require(key_text not in seen_keys, f"{where}: duplicate mapper key {key_text}")
            packet_name = _ascii(value, where + ".mappings value")
            _require(packet_name not in seen_names, f"{where}: duplicate packet name {packet_name}")
            seen_keys.add(key_text)
            seen_names.add(packet_name)
            mapping[key_text] = packet_name
        switch_raw = params_field.get("type")
        _require(
            isinstance(switch_raw, list) and len(switch_raw) == 2 and switch_raw[0] == "switch",
            f"{where}: params field must be a switch",
        )
        switch_arg = switch_raw[1]
        _require(isinstance(switch_arg, dict), f"{where}: switch argument must be an object")
        _require(switch_arg.get("compareTo") == "name", f"{where}: switch must compare on name")
        fields_raw = switch_arg.get("fields")
        _require(isinstance(fields_raw, dict), f"{where}: switch fields must be an object")
        switches: dict[str, str] = {}
        for key, value in fields_raw.items():
            key_text = _ascii(key, where + ".fields key")
            _require(key_text not in switches, f"{where}: duplicate switch key {key_text}")
            switches[key_text] = _ascii(value, where + ".fields value")
        return mapping, switches

    def _scope(self, scope: tuple[str, str] | None, where: str) -> tuple[str, str] | None:
        if scope is None:
            return None
        _require(scope[0] in STATES and scope[1] in DIRECTIONS, f"{where}: invalid scope {scope}")
        return scope

    def _resolve_name(self, name: str, scope: tuple[str, str] | None, where: str) -> tuple:
        if scope is not None:
            index = self.local_named_index.get((scope[0], scope[1], name))
            if index is not None:
                return ("named", index)
        index = self.global_named_index.get(name)
        if index is not None:
            return ("named", index)
        if name in self.primitives:
            return ("prim", name)
        if name in CONSTRUCT_NAMES:
            raise SnapshotError(f"{where}: construct {name!r} cannot be used as a type reference")
        raise SnapshotError(f"{where}: unknown type {name!r}")

    def _normalize(self, raw: object, scope: tuple[str, str] | None, where: str) -> tuple:
        if isinstance(raw, str):
            return self._resolve_name(_ascii(raw, where), scope, where)
        _require(isinstance(raw, list) and len(raw) == 2 and isinstance(raw[0], str), f"{where}: malformed type")
        assert isinstance(raw, list)
        op: str = raw[0]
        arg = raw[1]
        if op == "container":
            _require(isinstance(arg, list), f"{where}: container fields must be a list")
            assert isinstance(arg, list)
            fields: list[tuple[str | None, bool, tuple]] = []
            for index, field in enumerate(arg):
                field_where = f"{where}.fields[{index}]"
                _require(isinstance(field, dict), f"{field_where}: expected an object")
                assert isinstance(field, dict)
                _require(
                    set(field) <= {"name", "type", "anon"},
                    f"{field_where}: unexpected keys {sorted(set(field) - {'name', 'type', 'anon'})}",
                )
                _require("type" in field, f"{field_where}: missing type")
                anon = field.get("anon", False)
                _require(type(anon) is bool, f"{field_where}: anon must be a boolean")
                if "name" in field:
                    field_name: str | None = _ascii(field["name"], field_where + ".name")
                else:
                    _require(anon, f"{field_where}: missing name without anon")
                    field_name = None
                fields.append((field_name, anon, self._normalize(field["type"], scope, field_where + ".type")))
            return ("container", tuple(fields))
        if op == "array":
            _require(isinstance(arg, dict), f"{where}: array argument must be an object")
            assert isinstance(arg, dict)
            keys = set(arg)
            _require(
                keys in ({"countType", "type"}, {"count", "type"}),
                f"{where}: array keys {sorted(keys)} are not supported",
            )
            count_node = self._normalize(arg["countType"], scope, where + ".countType") if "countType" in arg else None
            count_name = _ascii(arg["count"], where + ".count") if "count" in arg else None
            element = self._normalize(arg["type"], scope, where + ".type")
            return ("array", count_node, count_name, element)
        if op == "switch":
            _require(isinstance(arg, dict), f"{where}: switch argument must be an object")
            assert isinstance(arg, dict)
            _require(
                set(arg) <= {"compareTo", "fields", "default"} and "compareTo" in arg and "fields" in arg,
                f"{where}: supported switch keys are compareTo, fields and default",
            )
            compare_to = _ascii(arg["compareTo"], where + ".compareTo")
            fields_raw = arg["fields"]
            _require(isinstance(fields_raw, dict), f"{where}: switch fields must be an object")
            branch_keys = _sorted_keys(fields_raw, where + ".fields")
            branches = tuple(
                (key, self._normalize(fields_raw[key], scope, f"{where}.fields[{key}]"))
                for key in branch_keys
            )
            default_node = (
                self._normalize(arg["default"], scope, where + ".default") if "default" in arg else None
            )
            return ("switch", compare_to, default_node, branches)
        if op == "mapper":
            _require(isinstance(arg, dict), f"{where}: mapper argument must be an object")
            assert isinstance(arg, dict)
            _require(set(arg) == {"type", "mappings"}, f"{where}: mapper keys must be type and mappings")
            inner = self._normalize(arg["type"], scope, where + ".type")
            mappings_raw = arg["mappings"]
            _require(isinstance(mappings_raw, dict), f"{where}: mapper mappings must be an object")
            mapping_keys = _sorted_keys(mappings_raw, where + ".mappings")
            mappings = tuple(
                (_ascii(key, where + ".mappings key"), _ascii(mappings_raw[key], where + ".mappings value"))
                for key in mapping_keys
            )
            return ("mapper", inner, mappings)
        if op == "bitfield":
            _require(isinstance(arg, list), f"{where}: bitfield members must be a list")
            assert isinstance(arg, list)
            members: list[tuple[str, int, bool]] = []
            total = 0
            for index, member in enumerate(arg):
                member_where = f"{where}[{index}]"
                _require(isinstance(member, dict), f"{member_where}: expected an object")
                assert isinstance(member, dict)
                _require(set(member) == {"name", "size", "signed"}, f"{member_where}: bitfield member keys")
                member_name = _ascii(member["name"], member_where + ".name")
                size = _int(member["size"], member_where + ".size")
                signed = member["signed"]
                _require(type(signed) is bool, f"{member_where}: signed must be a boolean")
                _require(1 <= size <= 64, f"{member_where}: size {size} out of range")
                total += size
                members.append((member_name, size, signed))
            _require(total <= 64, f"{where}: bitfield totals {total} bits")
            return ("bitfield", tuple(members))
        if op == "bitflags":
            _require(isinstance(arg, dict), f"{where}: bitflags argument must be an object")
            assert isinstance(arg, dict)
            _require(set(arg) == {"type", "flags"}, f"{where}: bitflags keys must be type and flags")
            inner = self._normalize(arg["type"], scope, where + ".type")
            flags_raw = arg["flags"]
            _require(isinstance(flags_raw, list), f"{where}: bitflags flags must be a list")
            assert isinstance(flags_raw, list)
            flags = tuple(_ascii(flag, where + ".flags") for flag in flags_raw)
            _require(len(set(flags)) == len(flags), f"{where}: duplicate bitflags")
            return ("bitflags", inner, flags)
        if op == "option":
            return ("option", self._normalize(arg, scope, where + ".option"))
        if op == "buffer":
            _require(isinstance(arg, dict), f"{where}: buffer argument must be an object")
            assert isinstance(arg, dict)
            _require(
                set(arg) in ({"countType"}, {"count"}),
                f"{where}: buffer keys {sorted(set(arg))} are not supported",
            )
            if "countType" in arg:
                return ("buffer", self._normalize(arg["countType"], scope, where + ".countType"), None)
            count = _int(arg["count"], where + ".count")
            _require(0 <= count <= 0xFFFFFFFF, f"{where}: buffer count out of range")
            return ("buffer", None, count)
        if op == "pstring":
            _require(isinstance(arg, dict), f"{where}: pstring argument must be an object")
            assert isinstance(arg, dict)
            _require(set(arg) == {"countType"}, f"{where}: pstring keys must be countType")
            return ("pstring", self._normalize(arg["countType"], scope, where + ".countType"))
        if op == "registryEntryHolder":
            _require(isinstance(arg, dict), f"{where}: registryEntryHolder argument must be an object")
            assert isinstance(arg, dict)
            _require(set(arg) == {"baseName", "otherwise"}, f"{where}: registryEntryHolder keys")
            base_name = _ascii(arg["baseName"], where + ".baseName")
            otherwise = arg["otherwise"]
            _require(isinstance(otherwise, dict), f"{where}: otherwise must be an object")
            assert isinstance(otherwise, dict)
            _require(set(otherwise) == {"name", "type"}, f"{where}: otherwise keys")
            otherwise_name = _ascii(otherwise["name"], where + ".otherwise.name")
            otherwise_node = self._normalize(otherwise["type"], scope, where + ".otherwise.type")
            return ("registry_holder", base_name, otherwise_name, otherwise_node)
        if op == "registryEntryHolderSet":
            _require(isinstance(arg, dict), f"{where}: registryEntryHolderSet argument must be an object")
            assert isinstance(arg, dict)
            _require(set(arg) == {"base", "otherwise"}, f"{where}: registryEntryHolderSet keys")
            base = arg["base"]
            otherwise = arg["otherwise"]
            _require(isinstance(base, dict) and isinstance(otherwise, dict), f"{where}: base/otherwise objects")
            assert isinstance(base, dict) and isinstance(otherwise, dict)
            _require(set(base) == {"name", "type"} and set(otherwise) == {"name", "type"}, f"{where}: field keys")
            base_name = _ascii(base["name"], where + ".base.name")
            otherwise_name = _ascii(otherwise["name"], where + ".otherwise.name")
            base_node = self._normalize(base["type"], scope, where + ".base.type")
            otherwise_node = self._normalize(otherwise["type"], scope, where + ".otherwise.type")
            return ("registry_holder_set", base_name, base_node, otherwise_name, otherwise_node)
        if op == "entityMetadataLoop":
            _require(isinstance(arg, dict), f"{where}: entityMetadataLoop argument must be an object")
            assert isinstance(arg, dict)
            _require(set(arg) == {"endVal", "type"}, f"{where}: entityMetadataLoop keys")
            end_val = _int(arg["endVal"], where + ".endVal")
            _require(0 <= end_val <= 0xFFFFFFFF, f"{where}: endVal out of range")
            return ("entity_metadata_loop", end_val, self._normalize(arg["type"], scope, where + ".type"))
        if op == "topBitSetTerminatedArray":
            _require(isinstance(arg, dict), f"{where}: topBitSetTerminatedArray argument must be an object")
            assert isinstance(arg, dict)
            _require(set(arg) == {"type"}, f"{where}: topBitSetTerminatedArray keys")
            return ("top_bit_set_terminated_array", self._normalize(arg["type"], scope, where + ".type"))
        raise SnapshotError(f"{where}: unknown type constructor {op!r}")


def _sorted_keys(mapping: dict, where: str) -> list[str]:
    keys = [_ascii(key, where + " key") for key in mapping]
    _require(len(set(keys)) == len(keys), f"{where}: duplicate keys")

    def order(key: str) -> tuple[int, int, str]:
        try:
            return (0, int(key, 0), key)
        except ValueError:
            return (1, 0, key)

    return sorted(keys, key=order)



@dataclass(frozen=True)
class TypeNode:
    kind: int
    prim: int
    flags: int
    name_off: int
    name_len: int
    aux_off: int
    aux_len: int
    a: int
    b: int
    c: int


@dataclass(frozen=True)
class TypeField:
    name_off: int
    name_len: int
    flags: int
    node: int


@dataclass(frozen=True)
class TypeBranch:
    key_off: int
    key_len: int
    node: int


@dataclass(frozen=True)
class TypeMapping:
    key_off: int
    key_len: int
    value_off: int
    value_len: int


@dataclass(frozen=True)
class BitfieldMember:
    name_off: int
    name_len: int
    size: int
    signed: int


@dataclass(frozen=True)
class FlagName:
    name_off: int
    name_len: int


@dataclass(frozen=True)
class NamedType:
    name: str
    name_off: int
    name_len: int
    node: int


@dataclass(frozen=True)
class Packet:
    state: str
    state_code: int
    direction: str
    direction_code: int
    id: int
    name: str
    name_off: int
    name_len: int
    node: int


@dataclass(frozen=True)
class ProtocolModel:
    protocol_version: int
    minecraft_version: str
    commit: str
    source_url: str
    path: str
    digest: str
    primitives: tuple[str, ...]
    named_types: tuple[NamedType, ...]
    packets: tuple[Packet, ...]
    nodes: tuple[TypeNode, ...]
    fields: tuple[TypeField, ...]
    branches: tuple[TypeBranch, ...]
    mappings: tuple[TypeMapping, ...]
    bitfields: tuple[BitfieldMember, ...]
    flags: tuple[FlagName, ...]
    string_offsets: dict[str, tuple[int, int]]
    strings: bytes


def _screaming_snake(name: str) -> str:
    parts: list[str] = []
    current = ""
    for index, char in enumerate(name):
        if char.isupper() and current and (not name[index - 1].isupper() or (index + 1 < len(name) and name[index + 1].islower())):
            parts.append(current)
            current = char
        else:
            current += char
    if current:
        parts.append(current)
    return "_".join(part.upper() for part in parts)


def _const_ident(name: str, where: str) -> str:
    result = re.sub(r"[^A-Za-z0-9]+", "_", name).strip("_").upper()
    _require(result != "" and not result[0].isdigit(), f"{where}: cannot build a constant name from {name!r}")
    return result


def build_protocol_model(snapshot: Snapshot) -> ProtocolModel:
    graph = _ProtocolModel(snapshot.protocol)
    global_names = sorted(graph.global_named_raw)
    global_named_index = {name: index for index, name in enumerate(global_names)}
    named_drafts: list[tuple[str, object, tuple[str, str] | None]] = [
        (name, graph.global_named_raw[name], None) for name in global_names
    ]

    local_counts: dict[str, int] = {}
    for state in STATES:
        for direction in DIRECTIONS:
            for name in graph.local_helpers[(state, direction)]:
                _ascii(name, f"protocol.json.{state}.{direction}.types key")
                local_counts[name] = local_counts.get(name, 0) + 1
    reserved = set(global_names)
    local_named_index: dict[tuple[str, str, str], int] = {}
    local_display: set[str] = set()
    for state in STATES:
        for direction in DIRECTIONS:
            helpers = graph.local_helpers[(state, direction)]
            for name in sorted(helpers):
                if name in reserved or local_counts[name] > 1:
                    display = f"{state}.{direction}.{name}"
                else:
                    display = name
                _require(display not in reserved and display not in local_display, f"named type {display} collides")
                local_display.add(display)
                index = len(named_drafts)
                local_named_index[(state, direction, name)] = index
                named_drafts.append((display, helpers[name], (state, direction)))
    graph.global_named_index = global_named_index
    graph.local_named_index = local_named_index

    named_nodes: list[tuple[str, object, tuple[str, str] | None, tuple]] = []
    for display, raw, scope in named_drafts:
        where = f"named type {display}"
        named_nodes.append((display, raw, scope, graph._normalize(raw, scope, where)))

    drafts: list[tuple[int, int, int, str, str, tuple]] = []
    seen_packet_keys: set[tuple[str, str, int]] = set()
    for state, direction, id_text, packet_name, type_name in graph.packet_drafts:
        scope = (state, direction)
        state_code = STATES.index(state)
        direction_code = DIRECTIONS.index(direction)
        try:
            packet_id = int(id_text, 0)
        except ValueError as error:
            raise SnapshotError(f"{state}.{direction}: invalid packet id {id_text!r}") from error
        _require(0 <= packet_id <= 0xFFFF, f"{state}.{direction}: packet id {packet_id} out of range")
        _require(packet_name == _name(packet_name, f"{state}.{direction}: packet name"), f"invalid packet name")
        key = (state, direction, packet_id)
        _require(key not in seen_packet_keys, f"{state}.{direction}: duplicate packet id {packet_id}")
        seen_packet_keys.add(key)
        types = graph.packet_type_raw[scope]
        if type_name in types and type_name not in graph.local_helpers[scope]:
            node = graph._normalize(types[type_name], scope, f"{state}.{direction}.{type_name}")
        elif type_name in graph.local_helpers[scope]:
            node = ("named", local_named_index[(state, direction, type_name)])
        elif type_name in global_named_index:
            node = ("named", global_named_index[type_name])
        elif type_name in graph.primitives:
            node = ("prim", type_name)
        else:
            raise SnapshotError(f"{state}.{direction}: packet {packet_name} type {type_name!r} is undefined")
        drafts.append((state_code, direction_code, packet_id, state, direction, packet_name, node))
    drafts.sort(key=lambda item: (item[0], item[1], item[2]))

    pool = _TypePool(graph.primitives)
    named_entries: list[tuple[str, int]] = []
    for display, _raw, _scope, node in named_nodes:
        named_entries.append((display, pool.intern(node)))
    packet_entries: list[tuple[int, int, int, str, str, int]] = []
    for state_code, direction_code, packet_id, state, direction, packet_name, node in drafts:
        node_id = pool.intern(node)
        packet_entries.append((state_code, direction_code, packet_id, state, direction, packet_name, node_id))

    strings = pool.strings
    named_types: list[NamedType] = []
    for display, node_id in named_entries:
        off, length = strings.add(display)
        named_types.append(NamedType(display, off, length, node_id))
    packets: list[Packet] = []
    for state_code, direction_code, packet_id, state, direction, packet_name, node_id in packet_entries:
        off, length = strings.add(packet_name)
        packets.append(
            Packet(state, state_code, direction, direction_code, packet_id, packet_name, off, length, node_id)
        )

    nodes = tuple(
        TypeNode(
            kind=record.kind,
            prim=record.prim,
            flags=record.flags,
            name_off=record.name[0],
            name_len=record.name[1],
            aux_off=record.aux[0],
            aux_len=record.aux[1],
            a=record.a,
            b=record.b,
            c=record.c,
        )
        for record in pool.nodes
    )
    fields = tuple(TypeField(off, length, flags, node) for (off, length), flags, node in pool.fields)
    branches = tuple(TypeBranch(off, length, node) for (off, length), node in pool.branches)
    mappings = tuple(
        TypeMapping(key_off, key_len, value_off, value_len)
        for (key_off, key_len), (value_off, value_len) in pool.mappings
    )
    bitfields = tuple(BitfieldMember(off, length, size, signed) for (off, length), size, signed in pool.bitfields)
    flags = tuple(FlagName(off, length) for off, length in pool.flags)
    _require(
        len(nodes) < NO_NODE and len(fields) < 0xFFFFFFFF and len(branches) < 0xFFFFFFFF,
        "protocol schema is too large for 32 bit indices",
    )
    return ProtocolModel(
        protocol_version=snapshot.protocol_version,
        minecraft_version=snapshot.minecraft_version,
        commit=snapshot.commit,
        source_url=snapshot.source_url,
        path=snapshot.path,
        digest=snapshot.digest,
        primitives=graph.primitives,
        named_types=tuple(named_types),
        packets=tuple(packets),
        nodes=nodes,
        fields=fields,
        branches=branches,
        mappings=mappings,
        bitfields=bitfields,
        flags=flags,
        string_offsets=dict(strings._offsets),
        strings=bytes(strings._data),
    )


def _escape_literal(data: bytes) -> str:
    text = data.decode("ascii")
    out: list[str] = []
    for char in text:
        if char == "\\":
            out.append("\\\\")
        elif char == '"':
            out.append('\\"')
        elif char == "\n":
            out.append("\\n")
        elif 32 <= ord(char) < 127:
            out.append(char)
        else:
            raise SnapshotError(f"unexpected character {ord(char)} in generated string blob")
    return "".join(out)


def _header(snapshot: Snapshot) -> list[str]:
    return [
        "// GENERATED FILE - DO NOT EDIT.",
        "//",
        "// Produced by tools/codegen (Python standard library only) from the pinned",
        f"// minecraft-data snapshot tools/codegen/spec/{snapshot.directory.name} "
        f"(protocol {snapshot.protocol_version}, Minecraft {snapshot.minecraft_version}).",
        "// Regenerate with 'make codegen'; 'make codegen-check' fails when this file",
        "// drifts from the snapshot.",
        "//",
        f"// source: {snapshot.source_url}",
        f"// commit: {snapshot.commit}",
        f"// path: {snapshot.path}",
        f"// snapshot sha256 (SHA256SUMS): {snapshot.digest}",
        "",
        "namespace mc_proto",
        "",
    ]


def _render_blocks(snapshot: Snapshot) -> str:
    strings = _Strings()
    entries: list[tuple[BlockEntry, int, int]] = []
    for block in snapshot.blocks:
        off, length = strings.add(block.name)
        entries.append((block, off, length))
    state_count = snapshot.blocks[-1].max_state + 1
    lines = _header(snapshot)
    lines += [
        "/// One compact entry per block; state ids are the half-open range",
        "/// [min_state, max_state]. State ids are dense and globally ordered.",
        f"pub const BLOCK_COUNT: u32 = {len(snapshot.blocks)}u32",
        f"pub const BLOCK_STATE_COUNT: u32 = {state_count}u32",
        f"pub const MAX_BLOCK_STATE_ID: u16 = {snapshot.blocks[-1].max_state}u16",
        "",
        f'pub const BLOCK_NAMES: str = "{strings.literal()}"',
        "",
        "@derive(Copy)",
        "pub struct BlockStateRange {",
        "    pub block: u16",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "    pub min_state: u16",
        "    pub max_state: u16",
        "    pub default_state: u16",
        "}",
        "",
        f"pub const BLOCK_STATE_RANGES: [BlockStateRange; {len(entries)}] = [",
    ]
    for block, off, length in entries:
        lines.append(
            "    BlockStateRange { "
            f"block: {block.block_id}u16, name_off: {off}u32, name_len: {length}u16, "
            f"min_state: {block.min_state}u16, max_state: {block.max_state}u16, "
            f"default_state: {block.default_state}u16 }},"
        )
    lines.append("]")
    lines.append("")
    return "\n".join(lines)


def _render_entities(snapshot: Snapshot) -> str:
    strings = _Strings()
    entries: list[tuple[EntityEntry, int, int]] = []
    for entity in snapshot.entities:
        off, length = strings.add(entity.name)
        entries.append((entity, off, length))
    lines = _header(snapshot)
    lines += [
        f"pub const ENTITY_TYPE_COUNT: u32 = {len(entries)}u32",
        "",
        f'pub const ENTITY_NAMES: str = "{strings.literal()}"',
        "",
        "@derive(Copy)",
        "pub struct EntityType {",
        "    pub id: u16",
        "    pub internal_id: u16",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "}",
        "",
        f"pub const ENTITY_TYPES: [EntityType; {len(entries)}] = [",
    ]
    for entity, off, length in entries:
        lines.append(
            "    EntityType { "
            f"id: {entity.id}u16, internal_id: {entity.internal_id}u16, "
            f"name_off: {off}u32, name_len: {length}u16 }},"
        )
    lines += ["]", "", "/// What minecraft-data calls the entity's type."]
    lines += [
        f"pub const ENTITY_CLASS_{name.upper()}: u8 = {code}u8" for code, name in enumerate(ENTITY_CLASSES)
    ]
    lines += [
        "",
        "/// The bounding box and class of each entity type, indexed by type id.",
        "@derive(Copy)",
        "pub struct EntityBody {",
        "    pub class: u8",
        "    pub width: f64",
        "    pub height: f64",
        "}",
        "",
        f"pub const ENTITY_BODIES: [EntityBody; {len(entries)}] = [",
    ]
    for entity, _, _ in entries:
        lines.append(
            "    EntityBody { "
            f"class: {ENTITY_CLASSES.index(entity.kind)}u8, "
            f"width: {entity.width!r}f64, height: {entity.height!r}f64 }},"
        )
    lines.append("]")
    lines.append("")
    return "\n".join(lines)


def _render_items(snapshot: Snapshot) -> str:
    strings = _Strings()
    for item in snapshot.items:
        strings.add(item.name)
    lines = _header(snapshot)
    lines += [
        f"pub const ITEM_COUNT: u32 = {len(snapshot.items)}u32",
        "",
        "/// Every item name in id order, one per line: line n names item n.",
        f'pub const ITEM_NAMES: str = "{strings.literal()}"',
        "",
        "/// The largest stack of each item, indexed by item id.",
        f"pub const ITEM_STACK_SIZES: [u8; {len(snapshot.items)}] = [",
    ]
    lines += _number_rows([item.stack_size for item in snapshot.items], "u8")
    lines += ["]", ""]
    return "\n".join(lines)


def _number_rows(values: list[int], suffix: str) -> list[str]:
    return [
        "    " + " ".join(f"{value}{suffix}," for value in values[at : at + 16])
        for at in range(0, len(values), 16)
    ]


def _render_recipes(snapshot: Snapshot) -> str:
    cells: list[int] = []
    rows: list[str] = []
    for recipe in snapshot.recipes:
        rows.append(
            "    CraftingRecipe { "
            f"result: {recipe.result}u16, count: {recipe.count}u8, "
            f"width: {recipe.width}u8, height: {recipe.height}u8, "
            f"cell_off: {len(cells)}u32, cell_len: {len(recipe.cells)}u8 }},"
        )
        cells.extend(recipe.cells)
    lines = _header(snapshot)
    lines += [
        "/// One crafting-grid recipe. A shaped recipe lists `width * height` cells row",
        "/// by row with item 0 for an empty cell; a shapeless one has width 0 and lists",
        "/// its ingredients. Recipes are ordered by result id.",
        "@derive(Copy)",
        "pub struct CraftingRecipe {",
        "    pub result: u16",
        "    pub count: u8",
        "    pub width: u8",
        "    pub height: u8",
        "    pub cell_off: u32",
        "    pub cell_len: u8",
        "}",
        "",
        f"pub const CRAFTING_RECIPES: [CraftingRecipe; {len(rows)}] = [",
        *rows,
        "]",
        "",
        f"pub const CRAFTING_CELLS: [u16; {len(cells)}] = [",
    ]
    lines += _number_rows(cells, "u16")
    lines += ["]", ""]
    return "\n".join(lines)


def _render_particles(snapshot: Snapshot) -> str:
    strings = _Strings()
    entries: list[tuple[ParticleEntry, int, int]] = []
    for particle in snapshot.particles:
        off, length = strings.add(particle.name)
        entries.append((particle, off, length))
    lines = _header(snapshot)
    lines += [
        f"pub const PARTICLE_TYPE_COUNT: u32 = {len(entries)}u32",
        "",
        f'pub const PARTICLE_NAMES: str = "{strings.literal()}"',
        "",
        "@derive(Copy)",
        "pub struct ParticleType {",
        "    pub id: u16",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "}",
        "",
        f"pub const PARTICLE_TYPES: [ParticleType; {len(entries)}] = [",
    ]
    for particle, off, length in entries:
        lines.append(
            "    ParticleType { "
            f"id: {particle.id}u16, name_off: {off}u32, name_len: {length}u16 }},"
        )
    lines.append("]")
    lines.append("")
    return "\n".join(lines)


def _render_protocol(model: ProtocolModel) -> str:
    lines = [
        "// GENERATED FILE - DO NOT EDIT.",
        "//",
        "// Produced by tools/codegen (Python standard library only) from the pinned",
        f"// minecraft-data snapshot tools/codegen/spec/{model.minecraft_version} "
        f"(protocol {model.protocol_version}, Minecraft {model.minecraft_version}).",
        "// Regenerate with 'make codegen'; 'make codegen-check' fails when this file",
        "// drifts from the snapshot.",
        "//",
        f"// source: {model.source_url}",
        f"// commit: {model.commit}",
        f"// path: {model.path}",
        f"// snapshot sha256 (SHA256SUMS): {model.digest}",
        "",
        "namespace mc_proto",
        "",
        f"pub const PROTOCOL_VERSION: u32 = {model.protocol_version}u32",
        f'pub const PROTOCOL_MINECRAFT_VERSION: str = "{model.minecraft_version}"',
        f'pub const PROTOCOL_COMMIT: str = "{model.commit}"',
        f'pub const PROTOCOL_SNAPSHOT_SHA256: str = "{model.digest}"',
        "",
    ]
    for code, state in enumerate(STATES):
        lines.append(f"pub const PROTOCOL_STATE_{state.upper()}: u8 = {code}u8")
    for code, direction in enumerate(DIRECTIONS):
        lines.append(f"pub const PROTOCOL_DIRECTION_{DIRECTION_CONSTS[code]}: u8 = {code}u8")
    lines.append("")
    for name, value in KIND_CONSTS:
        lines.append(f"pub const {name}: u8 = {value}u8")
    lines += [
        "pub const TYPE_FLAG_ARRAY_COUNT_NAME: u8 = 1u8",
        "pub const TYPE_FLAG_BUFFER_COUNT_FIXED: u8 = 1u8",
        "pub const TYPE_FIELD_FLAG_ANON: u8 = 1u8",
        "pub const TYPE_NO_NODE: u32 = 0xFFFFFFFFu32",
        "",
    ]
    for code, primitive in enumerate(model.primitives):
        lines.append(f"pub const TYPE_PRIM_{_const_ident(primitive, 'primitive')}: u8 = {code}u8")
    lines += [
        "",
        f"pub const PACKET_COUNT: u32 = {len(model.packets)}u32",
        f"pub const NAMED_TYPE_COUNT: u32 = {len(model.named_types)}u32",
        f"pub const TYPE_NODE_COUNT: u32 = {len(model.nodes)}u32",
        f"pub const TYPE_FIELD_COUNT: u32 = {len(model.fields)}u32",
        f"pub const TYPE_BRANCH_COUNT: u32 = {len(model.branches)}u32",
        f"pub const TYPE_MAPPING_COUNT: u32 = {len(model.mappings)}u32",
        f"pub const BITFIELD_MEMBER_COUNT: u32 = {len(model.bitfields)}u32",
        f"pub const BITFLAG_COUNT: u32 = {len(model.flags)}u32",
        "",
    ]
    scope_counts: dict[tuple[int, int], int] = {}
    for packet in model.packets:
        key = (packet.state_code, packet.direction_code)
        scope_counts[key] = scope_counts.get(key, 0) + 1
    for state_code, state in enumerate(STATES):
        for direction_code, direction in enumerate(DIRECTIONS):
            count_name = f"PACKET_COUNT_{state.upper()}_{DIRECTION_CONSTS[direction_code]}"
            lines.append(f"pub const {count_name}: u32 = {scope_counts.get((state_code, direction_code), 0)}u32")
    lines.append("")
    for packet in model.packets:
        const_name = (
            f"PACKET_{packet.state.upper()}_{DIRECTION_CONSTS[packet.direction_code]}_"
            f"{_const_ident(packet.name, 'packet name')}_ID"
        )
        lines.append(f"pub const {const_name}: u16 = {packet.id}u16")
    lines += [
        "",
        f'pub const PROTOCOL_STRINGS: str = "{_escape_literal(model.strings)}"',
        "",
        "@derive(Copy)",
        "pub struct PacketEntry {",
        "    pub state: u8",
        "    pub direction: u8",
        "    pub id: u16",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "    pub node: u32",
        "}",
        "",
        f"pub const PACKETS: [PacketEntry; {len(model.packets)}] = [",
    ]
    for packet in model.packets:
        lines.append(
            "    PacketEntry { "
            f"state: {packet.state_code}u8, direction: {packet.direction_code}u8, id: {packet.id}u16, "
            f"name_off: {packet.name_off}u32, name_len: {packet.name_len}u16, node: {packet.node}u32 }},"
        )
    lines += [
        "]",
        "",
        "@derive(Copy)",
        "pub struct NamedType {",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "    pub node: u32",
        "}",
        "",
        f"pub const NAMED_TYPES: [NamedType; {len(model.named_types)}] = [",
    ]
    for named in model.named_types:
        lines.append(
            "    NamedType { "
            f"name_off: {named.name_off}u32, name_len: {named.name_len}u16, node: {named.node}u32 }},"
        )
    lines += [
        "]",
        "",
        "@derive(Copy)",
        "pub struct TypeNode {",
        "    pub kind: u8",
        "    pub prim: u8",
        "    pub flags: u8",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "    pub aux_off: u32",
        "    pub aux_len: u16",
        "    pub a: u32",
        "    pub b: u32",
        "    pub c: u32",
        "}",
        "",
        f"pub const TYPE_NODES: [TypeNode; {len(model.nodes)}] = [",
    ]
    for node in model.nodes:
        lines.append(
            "    TypeNode { "
            f"kind: {node.kind}u8, prim: {node.prim}u8, flags: {node.flags}u8, "
            f"name_off: {node.name_off}u32, name_len: {node.name_len}u16, "
            f"aux_off: {node.aux_off}u32, aux_len: {node.aux_len}u16, "
            f"a: {node.a}u32, b: {node.b}u32, c: {node.c}u32 }},"
        )
    lines += [
        "]",
        "",
        "@derive(Copy)",
        "pub struct TypeField {",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "    pub flags: u8",
        "    pub node: u32",
        "}",
        "",
        f"pub const TYPE_FIELDS: [TypeField; {len(model.fields)}] = [",
    ]
    for field in model.fields:
        lines.append(
            "    TypeField { "
            f"name_off: {field.name_off}u32, name_len: {field.name_len}u16, "
            f"flags: {field.flags}u8, node: {field.node}u32 }},"
        )
    lines += [
        "]",
        "",
        "@derive(Copy)",
        "pub struct TypeBranch {",
        "    pub key_off: u32",
        "    pub key_len: u16",
        "    pub node: u32",
        "}",
        "",
        f"pub const TYPE_BRANCHES: [TypeBranch; {len(model.branches)}] = [",
    ]
    for branch in model.branches:
        lines.append(
            "    TypeBranch { "
            f"key_off: {branch.key_off}u32, key_len: {branch.key_len}u16, node: {branch.node}u32 }},"
        )
    lines += [
        "]",
        "",
        "@derive(Copy)",
        "pub struct TypeMapping {",
        "    pub key_off: u32",
        "    pub key_len: u16",
        "    pub value_off: u32",
        "    pub value_len: u16",
        "}",
        "",
        f"pub const TYPE_MAPPINGS: [TypeMapping; {len(model.mappings)}] = [",
    ]
    for mapping in model.mappings:
        lines.append(
            "    TypeMapping { "
            f"key_off: {mapping.key_off}u32, key_len: {mapping.key_len}u16, "
            f"value_off: {mapping.value_off}u32, value_len: {mapping.value_len}u16 }},"
        )
    lines += [
        "]",
        "",
        "@derive(Copy)",
        "pub struct BitfieldMember {",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "    pub size: u16",
        "    pub signed: u8",
        "}",
        "",
        f"pub const BITFIELD_MEMBERS: [BitfieldMember; {len(model.bitfields)}] = [",
    ]
    for member in model.bitfields:
        lines.append(
            "    BitfieldMember { "
            f"name_off: {member.name_off}u32, name_len: {member.name_len}u16, "
            f"size: {member.size}u16, signed: {member.signed}u8 }},"
        )
    lines += [
        "]",
        "",
        "@derive(Copy)",
        "pub struct FlagName {",
        "    pub name_off: u32",
        "    pub name_len: u16",
        "}",
        "",
        f"pub const BITFLAGS: [FlagName; {len(model.flags)}] = [",
    ]
    for flag in model.flags:
        lines.append(
            "    FlagName { "
            f"name_off: {flag.name_off}u32, name_len: {flag.name_len}u16 }},"
        )
    lines += ["]", ""]
    return "\n".join(lines)


@dataclass(frozen=True)
class SnapshotOutputs:
    files: dict[str, str]
    snapshot: Snapshot
    protocol: ProtocolModel


def generate_snapshot(directory: pathlib.Path) -> SnapshotOutputs:
    snapshot = load_snapshot(directory)
    protocol = build_protocol_model(snapshot)
    return SnapshotOutputs(
        files={
            "protocol.blood": _render_protocol(protocol),
            "blocks.blood": _render_blocks(snapshot),
            "entities.blood": _render_entities(snapshot),
            "items.blood": _render_items(snapshot),
            "particles.blood": _render_particles(snapshot),
            "recipes.blood": _render_recipes(snapshot),
        },
        snapshot=snapshot,
        protocol=protocol,
    )

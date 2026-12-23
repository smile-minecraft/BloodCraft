"""BloodCraft frame codegen.

Turns the declarative frame table in spec/frames.json into Blood constants so
that the wire ids live in exactly one place.

Python standard library only: no third-party imports, no install step, no
network access. The output is deterministic, so --check can compare the
committed file byte for byte.
"""

from __future__ import annotations

import hashlib
import json
import pathlib
import re
from dataclasses import dataclass

SPEC_VERSION = 1

TYPES = {"u8", "u16", "u32", "u64", "i32", "i64"}

WIDE_TYPES = {"u64", "i64"}


@dataclass(frozen=True)
class Field:
    name: str
    type: str

    def width(self) -> int:
        return 8 if self.type in WIDE_TYPES else 4


@dataclass(frozen=True)
class Frame:
    name: str
    id: int
    summary: str
    fields: tuple[Field, ...]


@dataclass(frozen=True)
class Spec:
    abi: int
    frames: tuple[Frame, ...]


class SpecError(Exception):
    """The frame spec is malformed or contradicts itself."""


IDENT_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _ident(value: object, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise SpecError(f"{where}: expected a non-empty string")
    if IDENT_PATTERN.fullmatch(value) is None:
        raise SpecError(f"{where}: {value!r} is not an ASCII Blood identifier")
    return value


def load_spec(text: str) -> Spec:
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as error:
        raise SpecError(f"spec is not valid JSON: {error}") from error
    if not isinstance(raw, dict):
        raise SpecError("spec root must be an object")
    abi = raw.get("abi")
    if not isinstance(abi, int) or abi <= 0:
        raise SpecError("spec.abi must be a positive integer")
    frames_raw = raw.get("frames")
    if not isinstance(frames_raw, list) or not frames_raw:
        raise SpecError("spec.frames must be a non-empty list")
    frames: list[Frame] = []
    seen_names: set[str] = set()
    seen_ids: set[int] = set()
    for index, entry in enumerate(frames_raw):
        where = f"spec.frames[{index}]"
        if not isinstance(entry, dict):
            raise SpecError(f"{where} must be an object")
        name = _ident(entry.get("name"), where + ".name")
        frame_id = entry.get("id")
        if not isinstance(frame_id, int) or not 0 < frame_id < 1 << 16:
            raise SpecError(f"{where}.id must fit a u16")
        summary = entry.get("summary", "")
        if not isinstance(summary, str):
            raise SpecError(f"{where}.summary must be a string")
        fields_raw = entry.get("fields", [])
        if not isinstance(fields_raw, list):
            raise SpecError(f"{where}.fields must be a list")
        fields: list[Field] = []
        for field_index, field_raw in enumerate(fields_raw):
            field_where = f"{where}.fields[{field_index}]"
            if not isinstance(field_raw, dict):
                raise SpecError(f"{field_where} must be an object")
            field_name = _ident(field_raw.get("name"), field_where + ".name")
            field_type = field_raw.get("type")
            if field_type not in TYPES:
                raise SpecError(f"{field_where}.type must be one of {sorted(TYPES)}")
            fields.append(Field(field_name, field_type))
        if name in seen_names:
            raise SpecError(f"{where}: duplicate frame name {name!r}")
        if frame_id in seen_ids:
            raise SpecError(f"{where}: duplicate frame id {frame_id}")
        seen_names.add(name)
        seen_ids.add(frame_id)
        frames.append(Frame(name, frame_id, summary, tuple(fields)))
    return Spec(abi, tuple(frames))


def read_spec(path: pathlib.Path) -> Spec:
    return load_spec(path.read_text(encoding="utf-8"))


def _canonical(spec: Spec) -> bytes:
    payload = {
        "abi": spec.abi,
        "frames": [
            {
                "name": frame.name,
                "id": frame.id,
                "summary": frame.summary,
                "fields": [{"name": field.name, "type": field.type} for field in frame.fields],
            }
            for frame in spec.frames
        ],
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def render(spec: Spec, spec_digest: str) -> str:
    lines = [
        "// GENERATED FILE - DO NOT EDIT.",
        "//",
        "// Produced by tools/codegen (Python standard library only) from",
        "// tools/codegen/spec/frames.json. Regenerate with 'make codegen';",
        "// 'make codegen-check' fails when this file drifts from the spec.",
        "//",
        f"// spec sha256: {spec_digest}",
        "",
        "namespace mc_proto",
        "",
        "/// Wire ABI revision described by the frame spec.",
        f"pub const FRAME_ABI: u32 = {spec.abi}u32",
        "",
        "/// Number of frames described by the frame spec.",
        f"pub const FRAME_COUNT: u32 = {len(spec.frames)}u32",
        "",
    ]
    for frame in spec.frames:
        upper = frame.name.upper()
        if frame.summary:
            lines.append(f"/// {frame.summary}")
        lines.append(f"pub const FRAME_{upper}_ID: u16 = {frame.id}u16")
        lines.append(f"pub const FRAME_{upper}_FIELDS: u32 = {len(frame.fields)}u32")
        offset = 0
        for field in frame.fields:
            lines.append(f"pub const FRAME_{upper}_{field.name.upper()}_OFFSET: u32 = {offset}u32")
            offset += field.width()
        lines.append("")
    return "\n".join(lines).rstrip("\n") + "\n"


def generate(spec: Spec) -> str:
    return render(spec, hashlib.sha256(_canonical(spec)).hexdigest())


def generate_from_path(spec_path: pathlib.Path) -> str:
    return generate(read_spec(spec_path))

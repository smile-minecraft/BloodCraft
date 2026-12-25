#!/usr/bin/env python3
"""Structural self-test for the render plugin's embedded SPIR-V.

The plugin deliberately ships shader bytecode instead of compiling shaders at
runtime, so nothing in CI ever runs a shader compiler. That makes the module
itself worth a test: this file re-assembles the bytecode from the checked-in
generator (catching hand edits to the header that the generator did not make),
decodes every instruction, checks the SPIR-V invariants a driver cares about
(header, exact word coverage, unique result ids in the right operand slot,
bound, one compute entry point named "main", local size 8x8x1, and set 0
bindings 0..2), and invokes `spirv-val` when it is installed on PATH.

Run from the repository root:

    python3 tests/render/test_shader_module.py
"""

from __future__ import annotations

import importlib.util
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

OP_ENTRY_POINT = 15
OP_EXECUTION_MODE = 16
OP_TYPE_VOID = 19
OP_TYPE_BOOL = 20
OP_TYPE_INT = 21
OP_TYPE_FLOAT = 22
OP_TYPE_VECTOR = 23
OP_TYPE_ARRAY = 28
OP_TYPE_RUNTIME_ARRAY = 29
OP_TYPE_STRUCT = 30
OP_TYPE_POINTER = 32
OP_TYPE_FUNCTION = 33
OP_CONSTANT = 43
OP_DECORATE = 71
OP_FUNCTION = 54
OP_VARIABLE = 59
OP_LABEL = 248

# Opcodes whose Result Id is operands[0] (no Result Type).
RESULT_AT_0 = {
    OP_TYPE_VOID,
    OP_TYPE_BOOL,
    OP_TYPE_INT,
    OP_TYPE_FLOAT,
    OP_TYPE_VECTOR,
    OP_TYPE_ARRAY,
    OP_TYPE_STRUCT,
    OP_TYPE_POINTER,
    OP_TYPE_FUNCTION,
    OP_TYPE_RUNTIME_ARRAY,
    OP_LABEL,
}

# Opcodes whose Result Type is operands[0] and Result Id is operands[1].
RESULT_AT_1 = {
    OP_CONSTANT,
    OP_FUNCTION,
    OP_VARIABLE,
    61,   # OpLoad
    65,   # OpAccessChain
    80,   # OpCompositeConstruct
    81,   # OpCompositeExtract
    109,  # OpConvertFToU
    112,  # OpConvertUToF
    127,  # OpFNegate
    128,  # OpIAdd
    129,  # OpFAdd
    131,  # OpFSub
    132,  # OpIMul
    133,  # OpFMul
    136,  # OpFDiv
    148,  # OpDot
    166,  # OpLogicalOr
    169,  # OpSelect
    174,  # OpUGreaterThanEqual
    176,  # OpULessThan
    184,  # OpFOrdLessThan
    186,  # OpFOrdGreaterThan
    188,  # OpFOrdLessThanEqual
    190,  # OpFOrdGreaterThanEqual
    196,  # OpShiftLeftLogical
    197,  # OpBitwiseOr
}

DECORATION_BINDING = 33
DECORATION_DESCRIPTOR_SET = 34
EXECUTION_MODE_LOCAL_SIZE = 17


def assemble() -> list[int]:
    spec = importlib.util.spec_from_file_location(
        "render_shader_gen", ROOT / "plugins" / "render" / "shader_gen.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build_words()


def decode(words: list[int]) -> list[tuple[int, int, int, list[int]]]:
    """Returns (opcode, start, word_count, operands) for every instruction."""
    instructions = []
    pos = 5
    while pos < len(words):
        header = words[pos]
        word_count = header >> 16
        opcode = header & 0xFFFF
        assert word_count >= 1, f"word count < 1 at word {pos}"
        assert pos + word_count <= len(words), (
            f"instruction {opcode} at word {pos} overruns the module"
        )
        operands = list(words[pos + 1 : pos + word_count])
        instructions.append((opcode, pos, word_count, operands))
        pos += word_count
    assert pos == len(words), f"{len(words) - pos} trailing words after last instruction"
    return instructions


def main() -> int:
    words = assemble()

    assert words[0] == 0x07230203, "magic is not SPIR-V"
    assert words[1] == (1 << 16), "module is not SPIR-V 1.0"
    bound = words[3]
    assert bound > 1, f"invalid id bound {bound}"

    # The checked-in header must match what the generator produces, word for word.
    header = (ROOT / "plugins" / "render" / "render_shader.h").read_text()
    header_words = [
        int(tok.rstrip("u,"), 16)
        for line in header.splitlines()
        if line.strip().startswith("0x")
        for tok in line.strip().split()
    ]
    assert header_words == words, "checked-in bytecode differs from the generator"

    instructions = decode(words)

    # Every Result Id must be > 0, < bound, and defined at most once.
    seen_ids: set[int] = set()
    for opcode, pos, _wc, operands in instructions:
        if opcode in RESULT_AT_0:
            rid = operands[0]
        elif opcode in RESULT_AT_1:
            rtype, rid = operands[0], operands[1]
            assert 0 < rtype < bound, f"bad result type {rtype} at word {pos}"
        else:
            continue
        assert 0 < rid < bound, f"result id {rid} out of bound {bound} at word {pos}"
        assert rid not in seen_ids, f"duplicate result id {rid} at word {pos}"
        seen_ids.add(rid)

    entry_points = [i for i in instructions if i[0] == OP_ENTRY_POINT]
    assert len(entry_points) == 1, "expected exactly one entry point"
    ep = entry_points[0][3]
    assert ep[0] == 5, "entry point is not a compute shader"
    # Entry point name is encoded as packed little-endian 32-bit words.
    assert ep[2] == struct.unpack("<I", b"main")[0] and ep[3] == 0, "entry point name is not 'main'"

    local_sizes = [
        i for i in instructions if i[0] == OP_EXECUTION_MODE and i[3][1] == EXECUTION_MODE_LOCAL_SIZE
    ]
    assert len(local_sizes) == 1, "expected one LocalSize execution mode"
    assert local_sizes[0][3][2:] == [8, 8, 1], "local size is not 8x8x1"

    bindings = {}
    for opcode, _pos, _wc, operands in instructions:
        if opcode == OP_DECORATE and len(operands) >= 3:
            target, decoration, value = operands[0], operands[1], operands[2]
            if decoration == DECORATION_BINDING:
                bindings.setdefault(target, {})[DECORATION_BINDING] = value
            if decoration == DECORATION_DESCRIPTOR_SET:
                bindings.setdefault(target, {})[DECORATION_DESCRIPTOR_SET] = value
    uniform_bindings = sorted(
        (v.get(DECORATION_DESCRIPTOR_SET), v.get(DECORATION_BINDING))
        for v in bindings.values()
    )
    assert uniform_bindings == [(0, 0), (0, 1), (0, 2)], (
        f"descriptor bindings are not set 0 bindings 0..2: {uniform_bindings}"
    )

    functions = [i for i in instructions if i[0] == OP_FUNCTION]
    assert len(functions) == 1, "expected one function"

    spirv_val = shutil.which("spirv-val")
    if spirv_val:
        with tempfile.NamedTemporaryFile(suffix=".spv") as spv:
            spv.write(struct.pack(f"<{len(words)}I", *words))
            spv.flush()
            res = subprocess.run([spirv_val, spv.name], capture_output=True, text=True, check=False)
            assert res.returncode == 0, f"spirv-val failed:\n{res.stdout}\n{res.stderr}"

    print(
        f"shader-module: {len(words)} words, {len(instructions)} instructions, "
        f"{len(seen_ids)} unique ids ok"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

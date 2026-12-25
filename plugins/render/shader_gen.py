#!/usr/bin/env python3
"""Assembles the render plugin's compute shader into SPIR-V 1.0 words.

The plugin carries its shader as bytecode because the render image has no
shader compiler in it: no glslang, no SDK, only the software driver. This
generator needs nothing but the standard library, and the header it produces
(render_shader.h) is what the C side embeds. To review the bytecode, read
this file; to change it, change this file and regenerate:

    python3 plugins/render/shader_gen.py > plugins/render/render_shader.h

Per invocation (one pixel):

    dir = forward + tan_x * ndc_x * right + tan_y * ndc_y * up
    for each quad (corner, edge A, edge B, normal, rgb, alpha):
        t = dot(corner - eye, normal) / dot(dir, normal)
        reject when the ray is parallel to the plane, starts behind the eye,
        or is not nearer than the best hit so far
        reject when the hit point lies outside the corner + a*A + b*B
        parallelogram (a or b outside 0..1)
    write the nearest quad's colour, else the sky colour, packed RGBA8

Binding layout, mirrored by the C side (std140 uniform / std430 storage):

    set 0 binding 0   uniform  vec4 u[5]  (20 floats total, identical bytes to float u[20])
        u[0..2] camera position    u[3..5] unit forward
        u[6..8] unit right         u[9..11] unit up
        u[12] tan across           u[13] tan down
        u[14] width                u[15] height
        u[16] quad count           u[17..19] sky rgb
    set 0 binding 1   readonly buffer  float q[]  (16 floats per quad:
        corner xyz, edge A xyz, edge B xyz, normal xyz, rgb, alpha)
    set 0 binding 2   writeonly buffer uint  o[]  (packed RGBA8,
        (a << 24) | (b << 16) | (g << 8) | r)
"""

from __future__ import annotations

import struct
import sys

MAGIC = 0x07230203
VERSION_1_0 = 1 << 16
GENERATOR_ID = 0x00424352

OP_SOURCE = 3
OP_NAME = 5
OP_MEMORY_MODEL = 14
OP_ENTRY_POINT = 15
OP_EXECUTION_MODE = 16
OP_CAPABILITY = 17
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
OP_MEMBER_DECORATE = 72
OP_FUNCTION = 54
OP_FUNCTION_END = 56
OP_VARIABLE = 59
OP_LOAD = 61
OP_STORE = 62
OP_ACCESS_CHAIN = 65
OP_COMPOSITE_CONSTRUCT = 80
OP_COMPOSITE_EXTRACT = 81
OP_CONVERT_F_TO_U = 109
OP_CONVERT_U_TO_F = 112
OP_F_NEGATE = 127
OP_I_ADD = 128
OP_F_ADD = 129
OP_F_SUB = 131
OP_I_MUL = 132
OP_F_MUL = 133
OP_F_DIV = 136
OP_DOT = 148
OP_LOGICAL_OR = 166
OP_SELECT = 169
OP_U_GREATER_THAN_EQUAL = 174
OP_U_LESS_THAN = 176
OP_F_ORD_LESS_THAN = 184
OP_F_ORD_GREATER_THAN = 186
OP_F_ORD_LESS_THAN_EQUAL = 188
OP_F_ORD_GREATER_THAN_EQUAL = 190
OP_SHIFT_LEFT_LOGICAL = 196
OP_BITWISE_OR = 197
OP_LOOP_MERGE = 246
OP_SELECTION_MERGE = 247
OP_LABEL = 248
OP_BRANCH = 249
OP_BRANCH_CONDITIONAL = 250
OP_RETURN = 253

CAPABILITY_SHADER = 1
ADDRESSING_LOGICAL = 0
MEMORY_MODEL_GLSL450 = 1
EXECUTION_MODEL_GL_COMPUTE = 5
EXECUTION_MODE_LOCAL_SIZE = 17
STORAGE_CLASS_INPUT = 1
STORAGE_CLASS_UNIFORM = 2
STORAGE_CLASS_FUNCTION = 7

DECORATION_BLOCK = 2
DECORATION_BUFFER_BLOCK = 3
DECORATION_ARRAY_STRIDE = 6
DECORATION_BUILTIN = 11
DECORATION_NON_WRITABLE = 24
DECORATION_BINDING = 33
DECORATION_DESCRIPTOR_SET = 34
DECORATION_OFFSET = 35
BUILTIN_GLOBAL_INVOCATION_ID = 28

CONTROL_NONE = 0


def encode_string(text: str) -> list[int]:
    """Packs an ASCII string + NUL terminator into little-endian 32-bit SPIR-V words."""
    raw = text.encode("ascii") + b"\x00"
    while len(raw) % 4 != 0:
        raw += b"\x00"
    return [struct.unpack_from("<I", raw, i)[0] for i in range(0, len(raw), 4)]


def fbits(value: float) -> int:
    return struct.unpack("<I", struct.pack("<f", value))[0]


class Module:
    """A minimal SPIR-V 1.0 word emitter with proper section ordering and encoding."""

    def __init__(self) -> None:
        self._next = 1
        self.sec_cap: list[int] = []
        self.sec_entry: list[int] = []
        self.sec_debug: list[int] = []
        self.sec_annot: list[int] = []
        self.sec_types: list[int] = []
        self.sec_func: list[int] = []
        self._u32_consts: dict[int, int] = {}
        self._f32_consts: dict[int, int] = {}

    def id(self) -> int:
        rid = self._next
        self._next += 1
        return rid

    @staticmethod
    def _emit(buf: list[int], opcode: int, *words: int) -> None:
        buf.append(((len(words) + 1) << 16) | opcode)
        buf.extend(words)

    def cap(self, opcode: int, *words: int) -> None:
        self._emit(self.sec_cap, opcode, *words)

    def entry(self, opcode: int, *words: int) -> None:
        self._emit(self.sec_entry, opcode, *words)

    def debug(self, opcode: int, *words: int) -> None:
        self._emit(self.sec_debug, opcode, *words)

    def name(self, target: int, text: str) -> None:
        self.debug(OP_NAME, target, *encode_string(text))

    def annot(self, opcode: int, *words: int) -> None:
        self._emit(self.sec_annot, opcode, *words)

    def type_op(self, opcode: int, *operands: int) -> int:
        """Emits an instruction with Result Id (no Result Type), e.g. OpType*."""
        rid = self.id()
        self._emit(self.sec_types, opcode, rid, *operands)
        return rid

    def global_val(self, opcode: int, res_type: int, *operands: int) -> int:
        """Emits a global value instruction (OpConstant, global OpVariable)."""
        rid = self.id()
        self._emit(self.sec_types, opcode, res_type, rid, *operands)
        return rid

    def const_u32(self, t_u32: int, value: int) -> int:
        if value not in self._u32_consts:
            self._u32_consts[value] = self.global_val(OP_CONSTANT, t_u32, value & 0xFFFFFFFF)
        return self._u32_consts[value]

    def const_f32(self, t_f32: int, value: float) -> int:
        bits = fbits(value)
        if bits not in self._f32_consts:
            self._f32_consts[bits] = self.global_val(OP_CONSTANT, t_f32, bits)
        return self._f32_consts[bits]

    def fn_op(self, opcode: int, *words: int) -> None:
        self._emit(self.sec_func, opcode, *words)

    def fn_val(self, opcode: int, res_type: int, *operands: int) -> int:
        """Emits a function-body instruction with Result Type and Result Id."""
        rid = self.id()
        self._emit(self.sec_func, opcode, res_type, rid, *operands)
        return rid

    def label(self, lid: int) -> None:
        self._emit(self.sec_func, OP_LABEL, lid)

    def finish(self) -> list[int]:
        header = [MAGIC, VERSION_1_0, GENERATOR_ID, self._next, 0]
        return (
            header
            + self.sec_cap
            + self.sec_entry
            + self.sec_debug
            + self.sec_annot
            + self.sec_types
            + self.sec_func
        )


def build_words() -> list[int]:
    m = Module()

    # ---- 1. Capabilities & Memory Model ----
    m.cap(OP_CAPABILITY, CAPABILITY_SHADER)
    m.cap(OP_MEMORY_MODEL, ADDRESSING_LOGICAL, MEMORY_MODEL_GLSL450)

    # ---- 2. Types, Constants & Global Variables ----
    t_void = m.type_op(OP_TYPE_VOID)
    t_bool = m.type_op(OP_TYPE_BOOL)
    t_u32 = m.type_op(OP_TYPE_INT, 32, 0)
    t_f32 = m.type_op(OP_TYPE_FLOAT, 32)
    t_v3f = m.type_op(OP_TYPE_VECTOR, t_f32, 3)
    t_v4f = m.type_op(OP_TYPE_VECTOR, t_f32, 4)
    t_v3u = m.type_op(OP_TYPE_VECTOR, t_u32, 3)

    c_u0 = m.const_u32(t_u32, 0)
    c_u1 = m.const_u32(t_u32, 1)
    c_u5 = m.const_u32(t_u32, 5)
    c_u8 = m.const_u32(t_u32, 8)
    c_u16 = m.const_u32(t_u32, 16)
    c_u24 = m.const_u32(t_u32, 24)
    c_f0 = m.const_f32(t_f32, 0.0)
    c_f_half = m.const_f32(t_f32, 0.5)
    c_f1 = m.const_f32(t_f32, 1.0)
    c_f2 = m.const_f32(t_f32, 2.0)
    c_f_eps = m.const_f32(t_f32, 1e-6)
    c_f_far = m.const_f32(t_f32, 1e30)
    c_f255 = m.const_f32(t_f32, 255.0)

    # Uniform buffer: vec4[5] gives std140 ArrayStride=16 with exact 20-float layout.
    t_arr5_v4 = m.type_op(OP_TYPE_ARRAY, t_v4f, c_u5)
    t_rt_f = m.type_op(OP_TYPE_RUNTIME_ARRAY, t_f32)
    t_rt_u = m.type_op(OP_TYPE_RUNTIME_ARRAY, t_u32)
    t_struct_u = m.type_op(OP_TYPE_STRUCT, t_arr5_v4)
    t_struct_q = m.type_op(OP_TYPE_STRUCT, t_rt_f)
    t_struct_o = m.type_op(OP_TYPE_STRUCT, t_rt_u)

    t_ptr_u_uni = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_UNIFORM, t_struct_u)
    t_ptr_q_uni = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_UNIFORM, t_struct_q)
    t_ptr_o_uni = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_UNIFORM, t_struct_o)
    t_ptr_v4f_uni = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_UNIFORM, t_v4f)
    t_ptr_f_uni = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_UNIFORM, t_f32)
    t_ptr_u32_uni = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_UNIFORM, t_u32)
    t_ptr_v3u_in = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_INPUT, t_v3u)
    t_ptr_f_fn = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_FUNCTION, t_f32)
    t_ptr_u32_fn = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_FUNCTION, t_u32)
    t_ptr_v4f_fn = m.type_op(OP_TYPE_POINTER, STORAGE_CLASS_FUNCTION, t_v4f)
    t_fn_main = m.type_op(OP_TYPE_FUNCTION, t_void)

    v_gid = m.global_val(OP_VARIABLE, t_ptr_v3u_in, STORAGE_CLASS_INPUT)
    v_params = m.global_val(OP_VARIABLE, t_ptr_u_uni, STORAGE_CLASS_UNIFORM)
    v_quads = m.global_val(OP_VARIABLE, t_ptr_q_uni, STORAGE_CLASS_UNIFORM)
    v_pixels = m.global_val(OP_VARIABLE, t_ptr_o_uni, STORAGE_CLASS_UNIFORM)

    # Pre-allocate function id for entry point & execution mode.
    fn_main = m.id()

    # ---- 3. Entry Point & Execution Mode ----
    m.entry(OP_ENTRY_POINT, EXECUTION_MODEL_GL_COMPUTE, fn_main, *encode_string("main"), v_gid)
    m.entry(OP_EXECUTION_MODE, fn_main, EXECUTION_MODE_LOCAL_SIZE, 8, 8, 1)

    # ---- 4. Debug ----
    m.debug(OP_SOURCE, 2, 450)
    m.name(fn_main, "main")
    m.name(t_struct_u, "Params")
    m.name(t_struct_q, "QuadBuffer")
    m.name(t_struct_o, "PixelBuffer")
    m.name(v_gid, "gl_GlobalInvocationID")
    m.name(v_params, "params")
    m.name(v_quads, "quads")
    m.name(v_pixels, "pixels")

    # ---- 5. Annotations ----
    m.annot(OP_DECORATE, t_arr5_v4, DECORATION_ARRAY_STRIDE, 16)
    m.annot(OP_DECORATE, t_rt_f, DECORATION_ARRAY_STRIDE, 4)
    m.annot(OP_DECORATE, t_rt_u, DECORATION_ARRAY_STRIDE, 4)
    m.annot(OP_DECORATE, t_struct_u, DECORATION_BLOCK)
    m.annot(OP_DECORATE, t_struct_q, DECORATION_BUFFER_BLOCK)
    m.annot(OP_DECORATE, t_struct_o, DECORATION_BUFFER_BLOCK)
    m.annot(OP_MEMBER_DECORATE, t_struct_u, 0, DECORATION_OFFSET, 0)
    m.annot(OP_MEMBER_DECORATE, t_struct_q, 0, DECORATION_OFFSET, 0)
    m.annot(OP_MEMBER_DECORATE, t_struct_q, 0, DECORATION_NON_WRITABLE)
    m.annot(OP_MEMBER_DECORATE, t_struct_o, 0, DECORATION_OFFSET, 0)
    m.annot(OP_DECORATE, v_gid, DECORATION_BUILTIN, BUILTIN_GLOBAL_INVOCATION_ID)
    m.annot(OP_DECORATE, v_params, DECORATION_DESCRIPTOR_SET, 0)
    m.annot(OP_DECORATE, v_params, DECORATION_BINDING, 0)
    m.annot(OP_DECORATE, v_quads, DECORATION_DESCRIPTOR_SET, 0)
    m.annot(OP_DECORATE, v_quads, DECORATION_BINDING, 1)
    m.annot(OP_DECORATE, v_pixels, DECORATION_DESCRIPTOR_SET, 0)
    m.annot(OP_DECORATE, v_pixels, DECORATION_BINDING, 2)

    # ---- 6. Function Body ----
    m.fn_op(OP_FUNCTION, t_void, fn_main, CONTROL_NONE, t_fn_main)

    l_entry = m.id()
    m.label(l_entry)

    # Function-scope variables must appear at the very start of the entry block.
    var_best = m.fn_val(OP_VARIABLE, t_ptr_f_fn, STORAGE_CLASS_FUNCTION)
    var_colour = m.fn_val(OP_VARIABLE, t_ptr_v4f_fn, STORAGE_CLASS_FUNCTION)
    var_i = m.fn_val(OP_VARIABLE, t_ptr_u32_fn, STORAGE_CLASS_FUNCTION)
    m.name(var_best, "best")
    m.name(var_colour, "colour")
    m.name(var_i, "quad_index")

    def u_at(index: int) -> int:
        vec_idx = m.const_u32(t_u32, index // 4)
        chain = m.fn_val(OP_ACCESS_CHAIN, t_ptr_v4f_uni, v_params, c_u0, vec_idx)
        vec = m.fn_val(OP_LOAD, t_v4f, chain)
        return m.fn_val(OP_COMPOSITE_EXTRACT, t_f32, vec, index % 4)

    def q_at(base: int, offset: int) -> int:
        idx = m.fn_val(OP_I_ADD, t_u32, base, m.const_u32(t_u32, offset))
        chain = m.fn_val(OP_ACCESS_CHAIN, t_ptr_f_uni, v_quads, c_u0, idx)
        return m.fn_val(OP_LOAD, t_f32, chain)

    def vec3(x: int, y: int, z: int) -> int:
        return m.fn_val(OP_COMPOSITE_CONSTRUCT, t_v3f, x, y, z)

    def ext(value: int, index: int) -> int:
        return m.fn_val(OP_COMPOSITE_EXTRACT, t_f32, value, index)

    # Out-of-bounds guard: skip invocations outside width x height.
    gid = m.fn_val(OP_LOAD, t_v3u, v_gid)
    gx = m.fn_val(OP_COMPOSITE_EXTRACT, t_u32, gid, 0)
    gy = m.fn_val(OP_COMPOSITE_EXTRACT, t_u32, gid, 1)

    w_f = u_at(14)
    h_f = u_at(15)
    w_u = m.fn_val(OP_CONVERT_F_TO_U, t_u32, w_f)
    h_u = m.fn_val(OP_CONVERT_F_TO_U, t_u32, h_f)
    oob_x = m.fn_val(OP_U_GREATER_THAN_EQUAL, t_bool, gx, w_u)
    oob_y = m.fn_val(OP_U_GREATER_THAN_EQUAL, t_bool, gy, h_u)
    oob = m.fn_val(OP_LOGICAL_OR, t_bool, oob_x, oob_y)

    l_ret = m.id()
    l_main = m.id()
    m.fn_op(OP_SELECTION_MERGE, l_main, CONTROL_NONE)
    m.fn_op(OP_BRANCH_CONDITIONAL, oob, l_ret, l_main)

    m.label(l_ret)
    m.fn_op(OP_RETURN)

    m.label(l_main)

    # Initialise loop state: best = 1e30, colour = (sky.rgb, 1.0), i = 0.
    sky_colour = m.fn_val(OP_COMPOSITE_CONSTRUCT, t_v4f, u_at(17), u_at(18), u_at(19), c_f1)
    m.fn_op(OP_STORE, var_best, c_f_far)
    m.fn_op(OP_STORE, var_colour, sky_colour)
    m.fn_op(OP_STORE, var_i, c_u0)

    # Ray through the pixel centre (not normalised; t compares along one ray).
    gx_f = m.fn_val(OP_CONVERT_U_TO_F, t_f32, gx)
    gy_f = m.fn_val(OP_CONVERT_U_TO_F, t_f32, gy)
    px = m.fn_val(OP_F_ADD, t_f32, gx_f, c_f_half)
    py = m.fn_val(OP_F_ADD, t_f32, gy_f, c_f_half)
    pxn = m.fn_val(OP_F_DIV, t_f32, px, w_f)
    pyn = m.fn_val(OP_F_DIV, t_f32, py, h_f)
    ndc_x = m.fn_val(OP_F_SUB, t_f32, m.fn_val(OP_F_MUL, t_f32, pxn, c_f2), c_f1)
    ndc_y = m.fn_val(OP_F_SUB, t_f32, c_f1, m.fn_val(OP_F_MUL, t_f32, pyn, c_f2))

    eye = vec3(u_at(0), u_at(1), u_at(2))
    fwd = vec3(u_at(3), u_at(4), u_at(5))
    rgt = vec3(u_at(6), u_at(7), u_at(8))
    upv = vec3(u_at(9), u_at(10), u_at(11))
    sx = m.fn_val(OP_F_MUL, t_f32, u_at(12), ndc_x)
    sy = m.fn_val(OP_F_MUL, t_f32, u_at(13), ndc_y)
    dx = m.fn_val(OP_F_ADD, t_f32, ext(fwd, 0), m.fn_val(OP_F_MUL, t_f32, sx, ext(rgt, 0)))
    dx = m.fn_val(OP_F_ADD, t_f32, dx, m.fn_val(OP_F_MUL, t_f32, sy, ext(upv, 0)))
    dy = m.fn_val(OP_F_ADD, t_f32, ext(fwd, 1), m.fn_val(OP_F_MUL, t_f32, sx, ext(rgt, 1)))
    dy = m.fn_val(OP_F_ADD, t_f32, dy, m.fn_val(OP_F_MUL, t_f32, sy, ext(upv, 1)))
    dz = m.fn_val(OP_F_ADD, t_f32, ext(fwd, 2), m.fn_val(OP_F_MUL, t_f32, sx, ext(rgt, 2)))
    dz = m.fn_val(OP_F_ADD, t_f32, dz, m.fn_val(OP_F_MUL, t_f32, sy, ext(upv, 2)))
    direction = vec3(dx, dy, dz)

    quad_count = m.fn_val(OP_CONVERT_F_TO_U, t_u32, u_at(16))

    # ---- Structured quad loop ----
    l_head = m.id()
    l_body = m.id()
    l_cont = m.id()
    l_exit = m.id()

    m.fn_op(OP_BRANCH, l_head)
    m.label(l_head)
    i = m.fn_val(OP_LOAD, t_u32, var_i)
    more = m.fn_val(OP_U_LESS_THAN, t_bool, i, quad_count)
    m.fn_op(OP_LOOP_MERGE, l_exit, l_cont, CONTROL_NONE)
    m.fn_op(OP_BRANCH_CONDITIONAL, more, l_body, l_exit)

    m.label(l_body)
    base = m.fn_val(OP_I_MUL, t_u32, i, c_u16)
    corner = vec3(q_at(base, 0), q_at(base, 1), q_at(base, 2))
    edge_a = vec3(q_at(base, 3), q_at(base, 4), q_at(base, 5))
    edge_b = vec3(q_at(base, 6), q_at(base, 7), q_at(base, 8))
    normal = vec3(q_at(base, 9), q_at(base, 10), q_at(base, 11))
    quad_colour = m.fn_val(
        OP_COMPOSITE_CONSTRUCT, t_v4f, q_at(base, 12), q_at(base, 13), q_at(base, 14), q_at(base, 15)
    )

    # Check 1: ray not parallel to plane
    denom = m.fn_val(OP_DOT, t_f32, direction, normal)
    neg_denom = m.fn_val(OP_F_NEGATE, t_f32, denom)
    denom_lt0 = m.fn_val(OP_F_ORD_LESS_THAN, t_bool, denom, c_f0)
    ad = m.fn_val(OP_SELECT, t_f32, denom_lt0, neg_denom, denom)
    ok_angle = m.fn_val(OP_F_ORD_GREATER_THAN_EQUAL, t_bool, ad, c_f_eps)

    l_chk2 = m.id()
    l_end1 = m.id()
    m.fn_op(OP_SELECTION_MERGE, l_end1, CONTROL_NONE)
    m.fn_op(OP_BRANCH_CONDITIONAL, ok_angle, l_chk2, l_end1)

    m.label(l_chk2)
    # Check 2: hit in front of eye and nearer than current best
    corner_eye = m.fn_val(OP_F_SUB, t_v3f, corner, eye)
    num = m.fn_val(OP_DOT, t_f32, corner_eye, normal)
    t_hit = m.fn_val(OP_F_DIV, t_f32, num, denom)
    best = m.fn_val(OP_LOAD, t_f32, var_best)
    t_le0 = m.fn_val(OP_F_ORD_LESS_THAN_EQUAL, t_bool, t_hit, c_f0)
    t_gebest = m.fn_val(OP_F_ORD_GREATER_THAN_EQUAL, t_bool, t_hit, best)
    behind = m.fn_val(OP_LOGICAL_OR, t_bool, t_le0, t_gebest)

    l_chk3 = m.id()
    l_end2 = m.id()
    m.fn_op(OP_SELECTION_MERGE, l_end2, CONTROL_NONE)
    m.fn_op(OP_BRANCH_CONDITIONAL, behind, l_end2, l_chk3)

    m.label(l_chk3)
    # Check 3: hit lies inside corner + a*A + b*B with a, b in [0, 1]
    t_vec = vec3(t_hit, t_hit, t_hit)
    hit_pos = m.fn_val(OP_F_ADD, t_v3f, eye, m.fn_val(OP_F_MUL, t_v3f, direction, t_vec))
    rel = m.fn_val(OP_F_SUB, t_v3f, hit_pos, corner)
    a_num = m.fn_val(OP_DOT, t_f32, rel, edge_a)
    a_den = m.fn_val(OP_DOT, t_f32, edge_a, edge_a)
    a_c = m.fn_val(OP_F_DIV, t_f32, a_num, a_den)
    b_num = m.fn_val(OP_DOT, t_f32, rel, edge_b)
    b_den = m.fn_val(OP_DOT, t_f32, edge_b, edge_b)
    b_c = m.fn_val(OP_F_DIV, t_f32, b_num, b_den)
    a_lt0 = m.fn_val(OP_F_ORD_LESS_THAN, t_bool, a_c, c_f0)
    a_gt1 = m.fn_val(OP_F_ORD_GREATER_THAN, t_bool, a_c, c_f1)
    b_lt0 = m.fn_val(OP_F_ORD_LESS_THAN, t_bool, b_c, c_f0)
    b_gt1 = m.fn_val(OP_F_ORD_GREATER_THAN, t_bool, b_c, c_f1)
    or1 = m.fn_val(OP_LOGICAL_OR, t_bool, a_lt0, a_gt1)
    or2 = m.fn_val(OP_LOGICAL_OR, t_bool, b_lt0, b_gt1)
    outside = m.fn_val(OP_LOGICAL_OR, t_bool, or1, or2)

    l_hit = m.id()
    l_end3 = m.id()
    m.fn_op(OP_SELECTION_MERGE, l_end3, CONTROL_NONE)
    m.fn_op(OP_BRANCH_CONDITIONAL, outside, l_end3, l_hit)

    m.label(l_hit)
    m.fn_op(OP_STORE, var_best, t_hit)
    m.fn_op(OP_STORE, var_colour, quad_colour)
    m.fn_op(OP_BRANCH, l_end3)

    m.label(l_end3)
    m.fn_op(OP_BRANCH, l_end2)

    m.label(l_end2)
    m.fn_op(OP_BRANCH, l_end1)

    m.label(l_end1)
    m.fn_op(OP_BRANCH, l_cont)

    m.label(l_cont)
    i_next = m.fn_val(OP_I_ADD, t_u32, i, c_u1)
    m.fn_op(OP_STORE, var_i, i_next)
    m.fn_op(OP_BRANCH, l_head)

    m.label(l_exit)

    # ---- Pack winner colour into RGBA8 and store ----
    colour = m.fn_val(OP_LOAD, t_v4f, var_colour)
    cr = m.fn_val(OP_COMPOSITE_EXTRACT, t_f32, colour, 0)
    cg = m.fn_val(OP_COMPOSITE_EXTRACT, t_f32, colour, 1)
    cb = m.fn_val(OP_COMPOSITE_EXTRACT, t_f32, colour, 2)
    ca = m.fn_val(OP_COMPOSITE_EXTRACT, t_f32, colour, 3)

    def quantise(value: int) -> int:
        lt0 = m.fn_val(OP_F_ORD_LESS_THAN, t_bool, value, c_f0)
        lo = m.fn_val(OP_SELECT, t_f32, lt0, c_f0, value)
        gt1 = m.fn_val(OP_F_ORD_GREATER_THAN, t_bool, lo, c_f1)
        clamped = m.fn_val(OP_SELECT, t_f32, gt1, c_f1, lo)
        scaled = m.fn_val(OP_F_ADD, t_f32, m.fn_val(OP_F_MUL, t_f32, clamped, c_f255), c_f_half)
        return m.fn_val(OP_CONVERT_F_TO_U, t_u32, scaled)

    r8 = quantise(cr)
    g8 = quantise(cg)
    b8 = quantise(cb)
    a8 = quantise(ca)

    g_sh = m.fn_val(OP_SHIFT_LEFT_LOGICAL, t_u32, g8, c_u8)
    b_sh = m.fn_val(OP_SHIFT_LEFT_LOGICAL, t_u32, b8, c_u16)
    a_sh = m.fn_val(OP_SHIFT_LEFT_LOGICAL, t_u32, a8, c_u24)
    rg = m.fn_val(OP_BITWISE_OR, t_u32, r8, g_sh)
    rgb = m.fn_val(OP_BITWISE_OR, t_u32, rg, b_sh)
    rgba = m.fn_val(OP_BITWISE_OR, t_u32, rgb, a_sh)

    row = m.fn_val(OP_I_MUL, t_u32, gy, w_u)
    pixel = m.fn_val(OP_I_ADD, t_u32, row, gx)
    o_chain = m.fn_val(OP_ACCESS_CHAIN, t_ptr_u32_uni, v_pixels, c_u0, pixel)
    m.fn_op(OP_STORE, o_chain, rgba)

    m.fn_op(OP_RETURN)
    m.fn_op(OP_FUNCTION_END)

    return m.finish()


if __name__ == "__main__":
    words = build_words()
    out = []
    out.append("/* Generated by plugins/render/shader_gen.py - do not edit by hand.")
    out.append(" * Regenerate with: python3 plugins/render/shader_gen.py > this file.")
    out.append(" * SPIR-V 1.0 compute shader: one quad raycast per pixel. The generator's")
    out.append(" * docstring documents the binding layout and the algorithm.")
    out.append(" */")
    out.append("#ifndef MCBOT_RENDER_SHADER_H")
    out.append("#define MCBOT_RENDER_SHADER_H")
    out.append("")
    out.append("#include <stdint.h>")
    out.append("")
    out.append("#define MCBOT_RENDER_SHADER_WORDS %d" % len(words))
    out.append("")
    out.append("static const uint32_t mcbot_render_shader_code[] = {")
    for i in range(0, len(words), 6):
        out.append("    " + " ".join("0x%08xu," % w for w in words[i : i + 6]))
    out.append("};")
    out.append("")
    out.append("#endif /* MCBOT_RENDER_SHADER_H */")
    out.append("")
    sys.stdout.write("\n".join(out))

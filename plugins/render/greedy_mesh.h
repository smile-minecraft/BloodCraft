#ifndef MCBOT_RENDER_GREEDY_MESH_H
#define MCBOT_RENDER_GREEDY_MESH_H

/*
 * Greedy meshing over the scene's voxel grid, as a pure function.
 *
 * The input is the grid the caller described with the scene ABI: `nx * ny *
 * nz` cells in x-major order (index = (x * ny + y) * nz + z). A cell holds a
 * material word: 0 for air, otherwise the block id in the low 16 bits and
 * the MCBOT_RENDER_BLOCK_WATER flag in bit 16. Light (0..15) travels beside
 * it so merged faces can average it.
 *
 * Coplanar faces of one material that touch are merged into the largest
 * rectangles a two-axis sweep finds, per the classic greedy-meshing walk:
 * for each of the six face directions, sweep the grid one slab at a time,
 * and in each slab repeatedly take the widest unmasked row and extend it as
 * far down as the material stays identical. The merge is what keeps a flat
 * 4x4 floor at 1 quad instead of 16.
 *
 * The output quads are axis-aligned: corner (in world block coordinates),
 * two edge vectors, and the face normal. Colours and lighting are the
 * caller's business; this file only merges geometry.
 */

#include <stdint.h>

/* A merged face. `edge_a` and `edge_b` span the quad from `corner`. */
typedef struct McbotRenderQuad {
    double corner[3];
    double edge_a[3];
    double edge_b[3];
    double normal[3];
    int32_t block_x;
    int32_t block_y;
    int32_t block_z;
    uint16_t block;
    uint8_t light;
    uint8_t flags; /* MCBOT_RENDER_BLOCK_* of the material the face shows */
} McbotRenderQuad;

/* The grid greedy_mesh() reads. `materials` and `lights` hold nx*ny*nz
 * cells; both may be NULL for an all-air grid. */
typedef struct McbotRenderGrid {
    uint32_t *materials; /* 0 = air; else block | (flags << 16) */
    uint8_t *lights;     /* 0..15 per cell */
    int32_t min_x;
    int32_t min_y;
    int32_t min_z;
    uint32_t nx;
    uint32_t ny;
    uint32_t nz;
} McbotRenderGrid;

/* Material word helpers. */
static inline uint32_t mcbot_render_material(uint16_t block, uint8_t flags) {
    return (uint32_t)block | ((uint32_t)flags << 16);
}

static inline uint16_t mcbot_render_material_block(uint32_t material) {
    return (uint16_t)(material & 0xFFFFu);
}

static inline uint8_t mcbot_render_material_flags(uint32_t material) {
    return (uint8_t)(material >> 16);
}

/*
 * Meshes `grid` into `out` (capacity `cap`) and answers how many quads
 * the grid needs, always: when the answer exceeds `cap` nothing was
 * written and the caller retries with a bigger buffer. Air neighbours
 * outside the grid count as air, so the grid's boundary faces are drawn.
 */
uint32_t mcbot_render_greedy_mesh(const McbotRenderGrid *grid, McbotRenderQuad *out, uint32_t cap);

#endif /* MCBOT_RENDER_GREEDY_MESH_H */

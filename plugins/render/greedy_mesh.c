/*
 * Greedy meshing implementation. See greedy_mesh.h for the contract.
 *
 * The sweep works one face direction at a time. For direction d, a cell
 * shows a face when it is solid and the neighbour along d is not the same
 * material (air, water faces air; water under water does not). The slab of
 * faces at depth k is then merged in the two remaining axes: a mask marks
 * which cells still need a quad, the scan takes the topmost-leftmost
 * unmasked cell, extends right while the material matches, then extends
 * down while the whole row matches, and emits one rectangle for all of it.
 */

#include "greedy_mesh.h"

#include "mcbot_render_plugin.h"

#include <stddef.h>
#include <stdlib.h>

/* The six face directions as (axis, sign). */
static const int kDirections[6][2] = {
    {0, 1}, {0, -1}, {1, 1}, {1, -1}, {2, 1}, {2, -1},
};

/* Reads one cell; outside the grid is air. */
static uint32_t cell_material(const McbotRenderGrid *grid, int32_t x, int32_t y, int32_t z) {
    if (grid->materials == NULL || x < 0 || y < 0 || z < 0) {
        return 0;
    }
    if ((uint32_t)x >= grid->nx || (uint32_t)y >= grid->ny || (uint32_t)z >= grid->nz) {
        return 0;
    }
    return grid->materials[((uint32_t)x * grid->ny + (uint32_t)y) * grid->nz + (uint32_t)z];
}

static uint8_t cell_light(const McbotRenderGrid *grid, int32_t x, int32_t y, int32_t z) {
    if (grid->lights == NULL || x < 0 || y < 0 || z < 0) {
        return 0;
    }
    if ((uint32_t)x >= grid->nx || (uint32_t)y >= grid->ny || (uint32_t)z >= grid->nz) {
        return 0;
    }
    return grid->lights[((uint32_t)x * grid->ny + (uint32_t)y) * grid->nz + (uint32_t)z];
}

/* True when the cell at (x,y,z) shows a face along direction (axis, sign):
 * it is solid and the neighbour in that direction does not show the same
 * material. Water against water merges away; water against anything else
 * (or air) shows, which is what lets a lake surface stay one quad while
 * the inside of the lake stays empty. */
static int face_visible(const McbotRenderGrid *grid, int32_t x, int32_t y, int32_t z, int axis,
                        int sign) {
    const uint32_t here = cell_material(grid, x, y, z);
    if (here == 0) {
        return 0;
    }
    int32_t n[3] = {x, y, z};
    n[axis] += sign;
    const uint32_t there = cell_material(grid, n[0], n[1], n[2]);
    if (here == there) {
        return 0;
    }
    /* A solid face against water is still visible (the water is transparent);
     * a water face against a solid is not, the solid already covers it. */
    const uint8_t here_flags = mcbot_render_material_flags(here);
    const uint8_t there_flags = mcbot_render_material_flags(there);
    if (there != 0 && (here_flags & 0x01u) == 0u && (there_flags & 0x01u) != 0u) {
        return 0;
    }
    return 1;
}

/* Emits one merged quad for the face direction (axis, sign) covering cells
 * [x0..x0+w-1] in the first in-plane axis and [v0..v0+h-1] in the second.
 * face_i is the grid coordinate along the face axis. */
static uint32_t emit_face(const McbotRenderGrid *grid, int axis, int sign, int32_t face_i,
                          int32_t x0, int32_t v0, uint32_t width, uint32_t height, uint32_t block,
                          uint8_t light, uint8_t flags, McbotRenderQuad *out, uint32_t cap,
                          uint32_t used) {
    if (used >= cap) {
        return used;
    }
    /* The two axes other than the face axis. */
    const int axes[3][2] = {{1, 2}, {0, 2}, {0, 1}};
    const int a = axes[axis][0];
    const int b = axes[axis][1];

    double corner[3];
    double edge_a[3];
    double edge_b[3];
    double normal[3];
    int32_t cell[3];

    /* Work in grid-local coordinates; the caller adds the min offsets. */
    cell[axis] = face_i + (sign > 0 ? 1 : 0);
    cell[a] = x0;
    cell[b] = v0;
    corner[0] = (double)cell[0];
    corner[1] = (double)cell[1];
    corner[2] = (double)cell[2];

    edge_a[0] = 0.0;
    edge_a[1] = 0.0;
    edge_a[2] = 0.0;
    edge_a[a] = (double)width;
    edge_b[0] = 0.0;
    edge_b[1] = 0.0;
    edge_b[2] = 0.0;
    edge_b[b] = (double)height;

    normal[0] = 0.0;
    normal[1] = 0.0;
    normal[2] = 0.0;
    normal[axis] = (double)sign;

    out[used].corner[0] = corner[0] + (double)grid->min_x;
    out[used].corner[1] = corner[1] + (double)grid->min_y;
    out[used].corner[2] = corner[2] + (double)grid->min_z;
    out[used].edge_a[0] = edge_a[0];
    out[used].edge_a[1] = edge_a[1];
    out[used].edge_a[2] = edge_a[2];
    out[used].edge_b[0] = edge_b[0];
    out[used].edge_b[1] = edge_b[1];
    out[used].edge_b[2] = edge_b[2];
    out[used].normal[0] = normal[0];
    out[used].normal[1] = normal[1];
    out[used].normal[2] = normal[2];
    out[used].block_x = cell[0] + grid->min_x;
    out[used].block_y = cell[1] + grid->min_y;
    out[used].block_z = cell[2] + grid->min_z;
    out[used].block = (uint16_t)block;
    out[used].light = light;
    out[used].flags = flags;
    return used + 1u;
}

/* One slab of the sweep: mask is width*height of 1-bit "face here", plus the
 * material and light of each face cell so merges only join identical ones. */
typedef struct McbotRenderSlab {
    uint32_t *materials; /* 0 = no face */
    uint8_t *lights;
    uint32_t width;
    uint32_t height;
} McbotRenderSlab;

uint32_t mcbot_render_greedy_mesh(const McbotRenderGrid *grid, McbotRenderQuad *out, uint32_t cap) {
    if (grid == NULL || grid->nx == 0u || grid->ny == 0u || grid->nz == 0u) {
        return 0;
    }
    /* Worst case every cell shows every face; with the caps the ABI already
     * enforces this cannot overflow a uint32. */
    uint32_t used = 0;
    uint32_t total = 0;

    /* Per-direction scratch, sized for the largest in-plane slab. */
    const size_t area_xy = (size_t)grid->nx * (size_t)grid->ny;
    const size_t area_xz = (size_t)grid->nx * (size_t)grid->nz;
    const size_t area_yz = (size_t)grid->ny * (size_t)grid->nz;
    size_t slab_cells = area_xy;
    if (area_xz > slab_cells) {
        slab_cells = area_xz;
    }
    if (area_yz > slab_cells) {
        slab_cells = area_yz;
    }
    if (slab_cells == 0u || slab_cells > (size_t)MCBOT_RENDER_MAX_GRID_CELLS) {
        return 0;
    }
    uint32_t *masks = (uint32_t *)malloc(slab_cells * sizeof(uint32_t));
    uint8_t *lights = (uint8_t *)malloc(slab_cells);
    if (masks == NULL || lights == NULL) {
        /* Without scratch memory the honest answer is "nothing meshed". */
        free(masks);
        free(lights);
        return 0;
    }

    for (int dir = 0; dir < 6; dir++) {
        const int axis = kDirections[dir][0];
        const int sign = kDirections[dir][1];
        const int axes[3][2] = {{1, 2}, {0, 2}, {0, 1}};
        const int a = axes[axis][0];
        const int b = axes[axis][1];
        int32_t dims[3] = {(int32_t)grid->nx, (int32_t)grid->ny, (int32_t)grid->nz};
        const int32_t depth = dims[axis];
        const int32_t width = dims[a];
        const int32_t height = dims[b];

        for (int32_t i = 0; i < depth; i++) {
            /* Build the face mask for this slab. */
            uint32_t distinct = 0;
            for (int32_t v = 0; v < height; v++) {
                for (int32_t u = 0; u < width; u++) {
                    int32_t c[3];
                    c[axis] = i;
                    c[a] = u;
                    c[b] = v;
                    const size_t idx = (size_t)v * (size_t)width + (size_t)u;
                    if (face_visible(grid, c[0], c[1], c[2], axis, sign)) {
                        masks[idx] = cell_material(grid, c[0], c[1], c[2]);
                        lights[idx] = cell_light(grid, c[0], c[1], c[2]);
                        distinct++;
                    } else {
                        masks[idx] = 0;
                    }
                }
            }
            if (distinct == 0u) {
                continue;
            }
            /* Merge: take the top-left open cell, extend right, then down. */
            for (int32_t v0 = 0; v0 < height; v0++) {
                for (int32_t u0 = 0; u0 < width; u0++) {
                    const size_t idx = (size_t)v0 * (size_t)width + (size_t)u0;
                    if (masks[idx] == 0u) {
                        continue;
                    }
                    const uint32_t material = masks[idx];
                    const uint8_t light = lights[idx];
                    int32_t w = 1;
                    while (u0 + w < width) {
                        const size_t n = (size_t)v0 * (size_t)width + (size_t)(u0 + w);
                        if (masks[n] != material || lights[n] != light) {
                            break;
                        }
                        w++;
                    }
                    int32_t h = 1;
                    int done = 0;
                    while (v0 + h < height && !done) {
                        for (int32_t u = 0; u < w; u++) {
                            const size_t n =
                                (size_t)(v0 + h) * (size_t)width + (size_t)(u0 + u);
                            if (masks[n] != material || lights[n] != light) {
                                done = 1;
                                break;
                            }
                        }
                        if (!done) {
                            h++;
                        }
                    }
                    /* Count first, emit only while there is room. */
                    total++;
                    if (used < cap) {
                        used = emit_face(grid, axis, sign, i, u0, v0, (uint32_t)w, (uint32_t)h,
                                         mcbot_render_material_block(material), light,
                                         mcbot_render_material_flags(material), out, cap, used);
                    }
                    /* Clear the merged area. */
                    for (int32_t v = v0; v < v0 + h; v++) {
                        for (int32_t u = u0; u < u0 + w; u++) {
                            const size_t n =
                                (size_t)v * (size_t)width + (size_t)u;
                            masks[n] = 0;
                        }
                    }
                }
            }
        }
    }

    free(masks);
    free(lights);
    /* The caller learns the true quad count even when the buffer was small:
     * a full answer with a partial write would silently drop geometry. */
    if (total > cap) {
        return total;
    }
    return used;
}

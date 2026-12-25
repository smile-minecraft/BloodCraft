/*
 * Greedy meshing unit tests (tests/render/test_greedy_mesh.c).
 *
 * The merge is what makes Tier 2 worth having, so the tests pin its exact
 * behaviour: a flat 4x4 floor merges to ONE quad where per-face expansion
 * would draw 16, cells at negative coordinates mesh correctly (the grid's
 * min offsets are world coordinates, not array indices), water disappears
 * against water and stays visible against air, light differences keep
 * quads apart, and a too-small buffer answers the true count instead of a
 * partial answer.
 *
 * Built by `make render-plugin-test`; every failure exits non-zero.
 */

#include "mcbot_render_plugin.h"

#include "greedy_mesh.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static int failures;

static void check(int condition, const char *what) {
    if (!condition) {
        fprintf(stderr, "test_greedy_mesh: FAIL %s\n", what);
        failures++;
    }
}

/* A grid filled with the given material at y == floor (a 4x4 ground slab). */
static McbotRenderGrid flat_grid(int32_t min_x, int32_t min_y, int32_t min_z, uint16_t block) {
    McbotRenderGrid grid;
    memset(&grid, 0, sizeof(grid));
    grid.nx = 4;
    grid.ny = 4;
    grid.nz = 4;
    grid.min_x = min_x;
    grid.min_y = min_y;
    grid.min_z = min_z;
    const uint32_t cells = grid.nx * grid.ny * grid.nz;
    grid.materials = (uint32_t *)calloc(cells, sizeof(uint32_t));
    grid.lights = (uint8_t *)calloc(cells, sizeof(uint8_t));
    /* Solid slab at y == 0 (the "floor" in this local frame). */
    for (uint32_t x = 0; x < 4; x++) {
        for (uint32_t z = 0; z < 4; z++) {
            grid.materials[(x * grid.ny + 0) * grid.nz + z] = mcbot_render_material(block, 0);
            grid.lights[(x * grid.ny + 0) * grid.nz + z] = 15;
        }
    }
    return grid;
}

static void free_grid(McbotRenderGrid *grid) {
    free(grid->materials);
    free(grid->lights);
    memset(grid, 0, sizeof(*grid));
}

static void test_flat_merge_beats_per_face(void) {
    McbotRenderGrid grid = flat_grid(0, 0, 0, 3);
    /* The top face of the slab: greedy meshing must merge the 4x4 cells of
     * one material and light into one quad. Per-face expansion would be 16
     * top quads (and 4x4 more for every side). */
    McbotRenderQuad quads[512];
    const uint32_t count = mcbot_render_greedy_mesh(&grid, quads, 512);
    check(count < 16, "a 4x4 flat slab needs fewer quads than 16");
    /* The merged top quad itself: */
    int found_top = 0;
    for (uint32_t i = 0; i < count; i++) {
        if (quads[i].normal[1] == 1.0 && quads[i].edge_a[0] == 4.0 && quads[i].edge_b[2] == 4.0) {
            found_top = 1;
        }
    }
    check(found_top, "the slab's top face merges into one 4x4 quad");
    free_grid(&grid);
}

static void test_negative_coordinates(void) {
    /* The same slab, but placed at negative world coordinates: the corner of
     * the merged top quad must carry those offsets, not wrap around. */
    McbotRenderGrid grid = flat_grid(-40, -30, -20, 7);
    McbotRenderQuad quads[512];
    const uint32_t count = mcbot_render_greedy_mesh(&grid, quads, 512);
    check(count > 0, "negative-origin grids still mesh");
    for (uint32_t i = 0; i < count; i++) {
        check(quads[i].corner[0] >= -40.0 && quads[i].corner[0] <= -36.0,
              "quad x stays inside the negative grid");
        check(quads[i].corner[2] >= -20.0 && quads[i].corner[2] <= -16.0,
              "quad z stays inside the negative grid");
    }
    free_grid(&grid);
}

static void test_light_splits_quads(void) {
    /* Two slabs, different light: the merge must NOT join them into one
     * quad, or the baked shading would be wrong on one of them. */
    McbotRenderGrid grid = flat_grid(0, 0, 0, 5);
    for (uint32_t x = 2; x < 4; x++) {
        for (uint32_t z = 0; z < 4; z++) {
            grid.lights[(x * grid.ny + 0) * grid.nz + z] = 3;
        }
    }
    McbotRenderQuad quads[512];
    const uint32_t count = mcbot_render_greedy_mesh(&grid, quads, 512);
    int top_quads = 0;
    for (uint32_t i = 0; i < count; i++) {
        if (quads[i].normal[1] == 1.0 && quads[i].block == 5) {
            top_quads++;
        }
    }
    check(top_quads == 2, "different lights keep the top as two quads");
    free_grid(&grid);
}

static void test_water_rules(void) {
    /* A water cell beside air shows its face; the same water inside water
     * merges away; a solid against water still shows its face. */
    McbotRenderGrid grid;
    memset(&grid, 0, sizeof(grid));
    grid.nx = 2;
    grid.ny = 1;
    grid.nz = 1;
    grid.min_x = 0;
    grid.min_y = 0;
    grid.min_z = 0;
    grid.materials = (uint32_t *)calloc(2, sizeof(uint32_t));
    grid.lights = (uint8_t *)calloc(2, 1);
    grid.materials[0] = mcbot_render_material(35, MCBOT_RENDER_BLOCK_WATER);
    grid.materials[1] = mcbot_render_material(1, 0);
    McbotRenderQuad quads[64];
    const uint32_t count = mcbot_render_greedy_mesh(&grid, quads, 64);
    int water_faces = 0;
    int solid_faces = 0;
    for (uint32_t i = 0; i < count; i++) {
        if (quads[i].flags & MCBOT_RENDER_BLOCK_WATER) {
            water_faces++;
        } else if (quads[i].block == 1) {
            solid_faces++;
        }
    }
    check(water_faces > 0, "water against a different material still shows faces");
    check(solid_faces > 0, "a solid under water keeps its faces");
    free_grid(&grid);

    /* Water against water: no faces at all. */
    McbotRenderGrid lake;
    memset(&lake, 0, sizeof(lake));
    lake.nx = 4;
    lake.ny = 1;
    lake.nz = 4;
    lake.materials = (uint32_t *)calloc(16, sizeof(uint32_t));
    lake.lights = (uint8_t *)calloc(16, 1);
    for (uint32_t i = 0; i < 16; i++) {
        lake.materials[i] = mcbot_render_material(35, MCBOT_RENDER_BLOCK_WATER);
    }
    const uint32_t inner = mcbot_render_greedy_mesh(&lake, quads, 64);
    /* Only the outer shell of the lake meshs: 16 cells of the top face
     * merge to 1, and the sides merge per slab; nothing interior remains. */
    check(inner < 16, "water inside water merges away");
    free_grid(&lake);
}

static void test_small_buffer_answers_count(void) {
    McbotRenderGrid grid = flat_grid(0, 0, 0, 3);
    const uint32_t need = mcbot_render_greedy_mesh(&grid, NULL, 0);
    check(need > 0, "a null buffer still answers the quad count");
    McbotRenderQuad small[1];
    const uint32_t truncated = mcbot_render_greedy_mesh(&grid, small, 1);
    check(truncated == need, "a truncated run answers the true count, not what fit");
    free_grid(&grid);
}

static void test_empty_grid(void) {
    McbotRenderGrid grid;
    memset(&grid, 0, sizeof(grid));
    grid.nx = 2;
    grid.ny = 2;
    grid.nz = 2;
    grid.materials = (uint32_t *)calloc(8, sizeof(uint32_t));
    grid.lights = (uint8_t *)calloc(8, 1);
    McbotRenderQuad quads[8];
    const uint32_t count = mcbot_render_greedy_mesh(&grid, quads, 8);
    check(count == 0, "all air meshes to nothing");
    free_grid(&grid);
}

int main(void) {
    test_flat_merge_beats_per_face();
    test_negative_coordinates();
    test_light_splits_quads();
    test_water_rules();
    test_small_buffer_answers_count();
    test_empty_grid();
    if (failures == 0) {
        printf("test_greedy_mesh: ok\n");
        return 0;
    }
    return 1;
}

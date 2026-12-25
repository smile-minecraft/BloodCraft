/*
 * A plugin that is almost the real thing but speaks ABI version 2 (tests/
 * render/bad_abi_plugin.c). The loader must dlsym its entry, read the
 * descriptor and refuse it on the version check, so the wrong-ABI path is
 * exercised with a genuine dlopen and a genuine descriptor, not a truncated
 * file.
 *
 * Built by `make render-plugin-test` only; nothing ships it.
 */

#include "mcbot_render_plugin.h"

#include <stdint.h>

static int stub_ok(void) {
    return MCBOT_RENDER_OK;
}

static int stub_reset(void) {
    return MCBOT_RENDER_OK;
}

static int stub_camera(const McRenderCamera *camera) {
    (void)camera;
    return MCBOT_RENDER_OK;
}

static int stub_world(int32_t min_x, int32_t min_y, int32_t min_z,
                      uint32_t nx, uint32_t ny, uint32_t nz) {
    (void)min_x;
    (void)min_y;
    (void)min_z;
    (void)nx;
    (void)ny;
    (void)nz;
    return MCBOT_RENDER_OK;
}

static int stub_block(uint64_t index, uint16_t block, uint8_t light, uint8_t flags) {
    (void)index;
    (void)block;
    (void)light;
    (void)flags;
    return MCBOT_RENDER_OK;
}

static int stub_entity(uint32_t id, double min_x, double min_y, double min_z,
                       double max_x, double max_y, double max_z) {
    (void)id;
    (void)min_x;
    (void)min_y;
    (void)min_z;
    (void)max_x;
    (void)max_y;
    (void)max_z;
    return MCBOT_RENDER_OK;
}

static int stub_particle(double x, double y, double z) {
    (void)x;
    (void)y;
    (void)z;
    return MCBOT_RENDER_OK;
}

static int stub_sign(double x, double y, double z, const uint8_t *text, uint64_t text_len) {
    (void)x;
    (void)y;
    (void)z;
    (void)text;
    (void)text_len;
    return MCBOT_RENDER_OK;
}

static int stub_assets(const uint8_t *dir, uint64_t dir_len) {
    (void)dir;
    (void)dir_len;
    return MCBOT_RENDER_OK;
}

static int stub_render(uint8_t *rgba, uint64_t rgba_len, uint32_t width, uint32_t height) {
    (void)rgba;
    (void)rgba_len;
    (void)width;
    (void)height;
    return MCBOT_RENDER_NO_VULKAN_DEVICE;
}

static int stub_device(uint8_t *out, uint64_t out_len) {
    (void)out;
    (void)out_len;
    return MCBOT_RENDER_NO_VULKAN_DEVICE;
}

/* The one symbol the loader looks for, with a deliberately wrong version. */
static const McRenderPlugin kBadPlugin = {
    MCBOT_RENDER_PLUGIN_MAGIC,
    MCBOT_RENDER_PLUGIN_ABI_VERSION + 1u, /* not this loader's version */
    MCBOT_RENDER_CAP_VULKAN,
    0u,
    stub_reset,
    stub_camera,
    stub_world,
    stub_block,
    stub_entity,
    stub_particle,
    stub_sign,
    stub_assets,
    stub_render,
    stub_device,
    stub_ok,
};

const McRenderPlugin *mcbot_render_plugin_entry(void) {
    return &kBadPlugin;
}

/*
 * mcbot_render_loader: the loader half of the Tier 2 render plugin ABI.
 *
 * It dlopen()s the plugin the caller names, checks the McRenderPlugin
 * descriptor (magic, ABI version, non-null function pointers) and forwards
 * the scene calls. That is all it does: no Vulkan, no game concepts, no
 * rendering. Every refusal is a code from mcbot_render_plugin.h, so a
 * missing or broken plugin can never crash the caller that plans to fall
 * back to the Tier 1 CPU renderer.
 *
 * One plugin is loaded per process. load() of a second path closes the
 * first; close() closes whatever is loaded. dlclose() runs the plugin's
 * shutdown first, so the plugin's Vulkan objects die inside its own
 * library, before its code is unmapped.
 */

#include "mcbot_render_plugin.h"

#include <dlfcn.h>
#include <string.h>

/* The process-wide plugin state. Written by load()/close(), read by every
 * forwarder; the render path is single-threaded like the rest of libmcbot. */
static struct {
    void *handle;                /* dlopen() handle, NULL when unloaded */
    const McRenderPlugin *plugin; /* the checked descriptor, NULL likewise */
    int32_t last_load_status;    /* the last load()'s answer */
} mcbot_render_loader_state = { NULL, NULL, MCBOT_RENDER_OK };

/* Copies (bytes, len) into out (a NUL-terminated buffer of out_len) and
 * answers 1 when it fits. Like mcbot_tls_copy_host: length-bounded, no
 * strncpy guesswork, NUL always written. */
static int mcbot_render_copy_bytes(const uint8_t *bytes, uint64_t len,
                                   char *out, uint64_t out_len) {
    if (bytes == NULL || len >= out_len) {
        return 0;
    }
    memcpy(out, bytes, (size_t)len);
    out[len] = '\0';
    return 1;
}

/* Closes the current plugin, running its shutdown first. Idempotent. */
static void mcbot_render_drop(void) {
    if (mcbot_render_loader_state.plugin != NULL &&
        mcbot_render_loader_state.plugin->shutdown != NULL) {
        (void)mcbot_render_loader_state.plugin->shutdown();
    }
    if (mcbot_render_loader_state.handle != NULL) {
        (void)dlclose(mcbot_render_loader_state.handle);
    }
    mcbot_render_loader_state.handle = NULL;
    mcbot_render_loader_state.plugin = NULL;
}

/* Checks a freshly dlsym'd descriptor: right magic, right ABI, and every
 * function pointer present. Answers MCBOT_RENDER_ABI_MISMATCH on any doubt:
 * a half-loaded plugin is worse than none. */
static int mcbot_render_descriptor_ok(const McRenderPlugin *plugin) {
    if (plugin == NULL ||
        plugin->magic != MCBOT_RENDER_PLUGIN_MAGIC ||
        plugin->abi_version != MCBOT_RENDER_PLUGIN_ABI_VERSION ||
        plugin->reserved != 0u ||
        plugin->reset == NULL || plugin->set_camera == NULL ||
        plugin->set_world == NULL || plugin->set_block == NULL ||
        plugin->set_entity == NULL || plugin->set_particle == NULL ||
        plugin->set_sign == NULL || plugin->set_assets_dir == NULL ||
        plugin->render == NULL || plugin->device_name == NULL ||
        plugin->shutdown == NULL) {
        return 0;
    }
    return 1;
}

int32_t mcbot_render_plugin_status(void) {
    if (mcbot_render_loader_state.plugin != NULL) {
        return 1;
    }
    if (mcbot_render_loader_state.last_load_status == MCBOT_RENDER_NO_PLUGIN) {
        return 2;
    }
    if (mcbot_render_loader_state.last_load_status == MCBOT_RENDER_ABI_MISMATCH) {
        return 3;
    }
    return 0;
}

int32_t mcbot_render_plugin_load(const uint8_t *path, uint64_t path_len) {
    if (path == NULL || path_len == 0u || path_len > MCBOT_RENDER_MAX_PATH_BYTES) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    char name[MCBOT_RENDER_MAX_PATH_BYTES + 1u];
    if (!mcbot_render_copy_bytes(path, path_len, name, sizeof(name))) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    mcbot_render_drop();
    mcbot_render_loader_state.last_load_status = MCBOT_RENDER_OK;

    void *handle = dlopen(name, RTLD_NOW | RTLD_LOCAL);
    if (handle == NULL) {
        mcbot_render_loader_state.last_load_status = MCBOT_RENDER_NO_PLUGIN;
        return MCBOT_RENDER_NO_PLUGIN;
    }
    dlerror();
    mcbot_render_plugin_entry_fn entry =
        (mcbot_render_plugin_entry_fn)dlsym(handle, "mcbot_render_plugin_entry");
    if (entry == NULL) {
        (void)dlclose(handle);
        mcbot_render_loader_state.last_load_status = MCBOT_RENDER_NO_PLUGIN;
        return MCBOT_RENDER_NO_PLUGIN;
    }
    const McRenderPlugin *plugin = entry();
    if (!mcbot_render_descriptor_ok(plugin)) {
        (void)dlclose(handle);
        mcbot_render_loader_state.last_load_status = MCBOT_RENDER_ABI_MISMATCH;
        return MCBOT_RENDER_ABI_MISMATCH;
    }
    mcbot_render_loader_state.handle = handle;
    mcbot_render_loader_state.plugin = plugin;
    return MCBOT_RENDER_OK;
}

int32_t mcbot_render_plugin_loaded(void) {
    return mcbot_render_loader_state.plugin != NULL ? 1 : 0;
}

int32_t mcbot_render_plugin_abi(void) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return (int32_t)mcbot_render_loader_state.plugin->abi_version;
}

int32_t mcbot_render_plugin_caps_loaded(void) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return (int32_t)mcbot_render_loader_state.plugin->caps;
}

int32_t mcbot_render_plugin_device(uint8_t *out, uint64_t out_len) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return mcbot_render_loader_state.plugin->device_name(out, out_len);
}

int32_t mcbot_render_plugin_close(void) {
    mcbot_render_drop();
    mcbot_render_loader_state.last_load_status = MCBOT_RENDER_OK;
    return MCBOT_RENDER_OK;
}

int32_t mcbot_render_scene_reset(void) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return mcbot_render_loader_state.plugin->reset();
}

int32_t mcbot_render_scene_camera(double ox, double oy, double oz,
                                  double fx, double fy, double fz,
                                  double rx, double ry, double rz,
                                  double ux, double uy, double uz,
                                  double tan_x, double tan_y) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    const McRenderCamera camera = {
        ox, oy, oz, fx, fy, fz, rx, ry, rz, ux, uy, uz, tan_x, tan_y,
    };
    return mcbot_render_loader_state.plugin->set_camera(&camera);
}

int32_t mcbot_render_scene_world(int32_t min_x, int32_t min_y, int32_t min_z,
                                 uint32_t nx, uint32_t ny, uint32_t nz) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return mcbot_render_loader_state.plugin->set_world(min_x, min_y, min_z, nx, ny, nz);
}

int32_t mcbot_render_scene_block(uint64_t index, uint16_t block,
                                 uint8_t light, uint8_t flags) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return mcbot_render_loader_state.plugin->set_block(index, block, light, flags);
}

int32_t mcbot_render_scene_entity(uint32_t id,
                                  double min_x, double min_y, double min_z,
                                  double max_x, double max_y, double max_z) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return mcbot_render_loader_state.plugin->set_entity(
        id, min_x, min_y, min_z, max_x, max_y, max_z);
}

int32_t mcbot_render_scene_particle(double x, double y, double z) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    return mcbot_render_loader_state.plugin->set_particle(x, y, z);
}

int32_t mcbot_render_scene_sign(double x, double y, double z,
                                const uint8_t *text, uint64_t text_len) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    if (text == NULL && text_len != 0u) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    return mcbot_render_loader_state.plugin->set_sign(x, y, z, text, text_len);
}

int32_t mcbot_render_assets_dir(const uint8_t *dir, uint64_t dir_len) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    if (dir == NULL && dir_len != 0u) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    return mcbot_render_loader_state.plugin->set_assets_dir(dir, dir_len);
}

int32_t mcbot_render_render(uint8_t *rgba, uint64_t rgba_len,
                            uint32_t width, uint32_t height) {
    if (mcbot_render_loader_state.plugin == NULL) {
        return MCBOT_RENDER_NOT_LOADED;
    }
    if (rgba == NULL || width == 0u || height == 0u) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    const uint64_t need = (uint64_t)width * (uint64_t)height * 4u;
    if (rgba_len < need) {
        return MCBOT_RENDER_BAD_ARGUMENT;
    }
    return mcbot_render_loader_state.plugin->render(rgba, rgba_len, width, height);
}

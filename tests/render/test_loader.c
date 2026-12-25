/*
 * Loader unit tests (tests/render/test_loader.c).
 *
 * The loader is what keeps the main binary honest: without a plugin, with
 * a plugin that is missing, and with a plugin that speaks the wrong ABI,
 * every call must answer a refusal code and never crash. The tests build a
 * deliberately wrong-ABI plugin (tests/render/bad_abi_plugin.c) beside the
 * real one and drive both.
 *
 * Built and run by `make render-plugin-test`, which passes the plugin
 * paths as argv[1] (real) and argv[2] (wrong ABI). Exit code 0 = pass.
 */

#include "mcbot_render_plugin.h"

#include <stdio.h>
#include <string.h>

static int failures;

static void check(int condition, const char *what) {
    if (!condition) {
        fprintf(stderr, "test_loader: FAIL %s\n", what);
        failures++;
    }
}

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "usage: test_loader <real-plugin> <bad-abi-plugin>\n");
        return 2;
    }

    /* A fresh process: nothing loaded, the refusal says so. */
    check(mcbot_render_plugin_loaded() == 0, "nothing is loaded at startup");
    check(mcbot_render_plugin_status() == 0, "status at startup is quiet (0)");
    check(mcbot_render_scene_reset() == MCBOT_RENDER_NOT_LOADED,
          "scene calls refuse with nothing loaded");
    check(mcbot_render_render((uint8_t *)"", 4, 1, 1) == MCBOT_RENDER_NOT_LOADED,
          "render refuses with nothing loaded");

    /* A path that does not exist. */
    {
        const char *missing = "/nonexistent/libmcbot_render.so";
        check(mcbot_render_plugin_load((const uint8_t *)missing, strlen(missing)) ==
                  MCBOT_RENDER_NO_PLUGIN,
              "a missing plugin refuses with NO_PLUGIN");
    }
    check(mcbot_render_plugin_loaded() == 0, "a missing plugin loads nothing");
    check(mcbot_render_plugin_status() == 2, "status remembers the NO_PLUGIN refusal");

    /* A plugin with the wrong ABI version. */
    check(mcbot_render_plugin_load((const uint8_t *)argv[2], strlen(argv[2])) ==
              MCBOT_RENDER_ABI_MISMATCH,
          "a wrong-ABI plugin refuses with ABI_MISMATCH");
    check(mcbot_render_plugin_loaded() == 0, "a wrong-ABI plugin loads nothing");
    check(mcbot_render_plugin_status() == 3, "status remembers the ABI refusal");

    /* The real plugin. */
    check(mcbot_render_plugin_load((const uint8_t *)argv[1], strlen(argv[1])) ==
              MCBOT_RENDER_OK,
          "the real plugin loads");
    check(mcbot_render_plugin_loaded() == 1, "the real plugin is loaded");
    check(mcbot_render_plugin_abi() == MCBOT_RENDER_PLUGIN_ABI_VERSION,
          "the plugin reports the loader's ABI version");
    const int32_t caps = mcbot_render_plugin_caps_loaded();
    check((caps & MCBOT_RENDER_CAP_VULKAN) != 0, "the plugin advertises a Vulkan path");
    check((caps & MCBOT_RENDER_CAP_WATER) != 0, "the plugin advertises water cells");
    check((caps & MCBOT_RENDER_CAP_SIGNS) != 0, "the plugin advertises sign text");

    /* The device query is honest either way: a real device name, or the
     * NO_VULKAN_DEVICE refusal on a host without Vulkan. Both are passes;
     * a crash or a fake name would not be. */
    uint8_t name[MCBOT_RENDER_MAX_DEVICE_BYTES];
    memset(name, 0, sizeof(name));
    const int32_t device = mcbot_render_plugin_device(name, sizeof(name));
    if (device >= 0) {
        check((uint32_t)device <= sizeof(name), "a device name fits the scratch buffer");
        check(name[0] != 0, "a successful device query writes a name");
    } else {
        check(device == MCBOT_RENDER_NO_VULKAN_DEVICE,
              "an unsuccessful device query is NO_VULKAN_DEVICE");
    }

    /* The plugin-side scene calls answer through the loader. */
    check(mcbot_render_scene_reset() == MCBOT_RENDER_OK, "scene_reset forwards");
    check(mcbot_render_scene_camera(0, 1, 0, 0, 0, -1, 1, 0, 0, 0, 1, 0, 1.0, 1.0) ==
              MCBOT_RENDER_OK,
          "scene_camera forwards");
    check(mcbot_render_scene_world(0, 0, 0, 2, 2, 2) == MCBOT_RENDER_OK, "scene_world forwards");
    check(mcbot_render_scene_block(0, 1, 15, 0) == MCBOT_RENDER_OK, "scene_block forwards");
    check(mcbot_render_scene_block(9999, 1, 15, 0) == MCBOT_RENDER_BAD_ARGUMENT,
          "a cell outside the grid is BAD_ARGUMENT");
    check(mcbot_render_scene_sign(0, 1, 0, (const uint8_t *)"x", 1) == MCBOT_RENDER_OK,
          "scene_sign forwards");

    /* close() unloads; status goes quiet again. */
    check(mcbot_render_plugin_close() == MCBOT_RENDER_OK, "close succeeds");
    check(mcbot_render_plugin_loaded() == 0, "close unloads");
    check(mcbot_render_render((uint8_t *)"", 4, 1, 1) == MCBOT_RENDER_NOT_LOADED,
          "render refuses after close");

    if (failures == 0) {
        printf("test_loader: ok\n");
        return 0;
    }
    return 1;
}

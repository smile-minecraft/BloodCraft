#ifndef MCBOT_RENDER_PLUGIN_H
#define MCBOT_RENDER_PLUGIN_H

/*
 * mcbot_render_plugin: the Tier 2 offscreen 3D render plugin ABI.
 *
 * The plugin (plugins/render/, libmcbot_render) draws a described scene into
 * an offscreen RGBA8 buffer through Vulkan. The loader
 * (ffi-thin/src/mcbot_render_loader.c, compiled into libmcbot) dlopen()s the
 * plugin, checks the descriptor below, and forwards the scene calls. The
 * main mcbot binary never links the plugin: without one, with a broken one,
 * or on a host with no Vulkan device, every entry point answers a negative
 * code and the caller falls back to the Tier 1 CPU DDA renderer.
 *
 * The plugin is a pure C11 library. It declares the few Vulkan 1.0 types and
 * constants it needs itself and loads them at runtime, so building it needs
 * no Vulkan SDK, and loading it needs no Vulkan ICD to succeed - a missing
 * device is reported, never crashed on.
 *
 * ===========================================================================
 * WHO OWNS WHAT
 * ===========================================================================
 *
 *   the loader owns   the dlopen handle, the one loaded plugin at a time, and
 *                     the dlclose() on every path that replaces or drops it
 *   the plugin owns   its Vulkan instance/device (created lazily on render)
 *                     and its scene storage; both are freed by shutdown()
 *   the caller owns   every buffer it passes in (the RGBA output, the device
 *                     name scratch), so no call allocates anything the caller
 *                     would have to free
 *
 * ===========================================================================
 * RESULT CODES (shared by the loader and the plugin)
 * ===========================================================================
 *
 *   MCBOT_RENDER_OK              the call did what it was asked
 *   MCBOT_RENDER_NOT_LOADED      no plugin is loaded in this process
 *   MCBOT_RENDER_BUSY            the plugin is mid-render; try again
 *   MCBOT_RENDER_BAD_ARGUMENT    a null pointer, a bad size or a bad index
 *   MCBOT_RENDER_NO_PLUGIN       the file is missing or is not a plugin
 *   MCBOT_RENDER_ABI_MISMATCH    the plugin speaks another ABI version
 *   MCBOT_RENDER_NO_VULKAN_DEVICE
 *                                no Vulkan loader, or no physical device:
 *                                the caller's cue to fall back to the CPU
 *   MCBOT_RENDER_SCENE_FULL      more entities/particles/signs than the
 *                                plugin has room for (scene still renders)
 *   MCBOT_RENDER_FAILED          the plugin's own failure; nothing was
 *                                partially committed
 *
 * ===========================================================================
 * THE SCENE (built by set_* calls, consumed by render)
 * ===========================================================================
 *
 * A scene is a world grid plus overlays. The grid is a dense box of cells:
 *   index = ((x - min_x) * ny + (y - min_y)) * nz + (z - min_z)
 * with x-major order, then y, then z. A cell is air unless set_block() says
 * otherwise; block ids are the caller's business (the network codec's ids),
 * light is the 0..15 block-light scale, and flags mark special cells:
 *
 *   MCBOT_RENDER_BLOCK_WATER     the cell renders as transparent water
 *
 * Overlays are world-space and may lie anywhere, inside or outside the grid:
 * entity boxes (axis-aligned, double coordinates), particles (billboarded
 * points) and signs (a dot-matrix text plane). Nothing in the scene is an
 * asset of the game: without an assets dir the plugin paints procedural
 * clean-room colours and checker patterns only.
 */

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* 'M' 'C' 'R' '1': identifies the descriptor family below. */
#define MCBOT_RENDER_PLUGIN_MAGIC 0x3152434Du

/* The revision of this descriptor the loader will accept. */
#define MCBOT_RENDER_PLUGIN_ABI_VERSION 1u

/* Result codes. */
#define MCBOT_RENDER_OK 0
#define MCBOT_RENDER_NOT_LOADED (-1)
#define MCBOT_RENDER_BUSY (-2)
#define MCBOT_RENDER_BAD_ARGUMENT (-3)
#define MCBOT_RENDER_NO_PLUGIN (-4)
#define MCBOT_RENDER_ABI_MISMATCH (-5)
#define MCBOT_RENDER_NO_VULKAN_DEVICE (-6)
#define MCBOT_RENDER_SCENE_FULL (-7)
#define MCBOT_RENDER_FAILED (-8)

/* Capability bits the plugin reports in McRenderPlugin.caps. */
#define MCBOT_RENDER_CAP_VULKAN 1u       /* renders through Vulkan */
#define MCBOT_RENDER_CAP_WATER 2u        /* draws MCBOT_RENDER_BLOCK_WATER cells */
#define MCBOT_RENDER_CAP_ENTITIES 4u     /* draws entity boxes */
#define MCBOT_RENDER_CAP_PARTICLES 8u    /* draws billboarded particles */
#define MCBOT_RENDER_CAP_SIGNS 16u       /* draws dot-matrix sign text */
#define MCBOT_RENDER_CAP_ASSETS_DIR 32u  /* reads an assets dir when given one */

/* The one block flag of McRenderPlugin.set_block. */
#define MCBOT_RENDER_BLOCK_WATER 1u

/* Longest path the loader accepts, without the NUL it adds. */
#define MCBOT_RENDER_MAX_PATH_BYTES 4096u
/* Longest assets dir or sign text accepted, without NUL. */
#define MCBOT_RENDER_MAX_TEXT_BYTES 256u
/* Longest device name the plugin may report, without NUL. */
#define MCBOT_RENDER_MAX_DEVICE_BYTES 96u
/* The largest scene the plugin must accept (cells and overlays). */
#define MCBOT_RENDER_MAX_GRID_CELLS (64u * 1024u * 1024u)
#define MCBOT_RENDER_MAX_ENTITIES 4096u
#define MCBOT_RENDER_MAX_PARTICLES 65536u
#define MCBOT_RENDER_MAX_SIGNS 64u

/* The pinhole camera of one scene: eye position, the unit forward, right and
 * up vectors, and the half-frustum tangents across and down the image. This
 * is mc_render's Camera, flattened into plain doubles. */
typedef struct McRenderCamera {
    double ox, oy, oz;
    double fx, fy, fz;
    double rx, ry, rz;
    double ux, uy, uz;
    double tan_x, tan_y;
} McRenderCamera;

/*
 * The plugin's whole public surface, as one const table. The plugin exports
 * exactly one symbol, mcbot_render_plugin_entry(), returning a pointer to
 * this struct that stays valid for the library's lifetime. Every function
 * pointer is non-null; every function answers a code from the list above.
 */
typedef struct McRenderPlugin {
    uint32_t magic;    /* MCBOT_RENDER_PLUGIN_MAGIC */
    uint32_t abi_version; /* MCBOT_RENDER_PLUGIN_ABI_VERSION */
    uint32_t caps;     /* MCBOT_RENDER_CAP_* bits */
    uint32_t reserved; /* 0 today */

    /* Starts a fresh scene: clears the grid, overlays, camera and assets
     * dir. Must be called before any other set_*. */
    int (*reset)(void);

    /* Sets the camera the next render() projects with. */
    int (*set_camera)(const McRenderCamera *camera);

    /* Declares the world grid's origin and cell counts. nx/ny/nz may be 0
     * for a scene with overlays only. */
    int (*set_world)(int32_t min_x, int32_t min_y, int32_t min_z,
                     uint32_t nx, uint32_t ny, uint32_t nz);

    /* Writes one cell of the grid (index as spelled above). Block 0 with
     * no flags turns the cell back to air. */
    int (*set_block)(uint64_t index, uint16_t block, uint8_t light, uint8_t flags);

    /* Adds an entity box (min <= max, world doubles). */
    int (*set_entity)(uint32_t id,
                      double min_x, double min_y, double min_z,
                      double max_x, double max_y, double max_z);

    /* Adds a particle position (world doubles). */
    int (*set_particle)(double x, double y, double z);

    /* Adds a sign: upright, facing -Z toward the default camera, painted
     * with the first MCBOT_RENDER_MAX_TEXT_BYTES bytes of text. */
    int (*set_sign)(double x, double y, double z,
                    const uint8_t *text, uint64_t text_len);

    /* Points the plugin at a directory of local PNG block overrides. The
     * plugin reads it lazily at render(); an unreadable dir is ignored,
     * never fatal, and the procedural palette stays. A dir whose path
     * walks out of itself (a ".." segment) is refused with
     * MCBOT_RENDER_BAD_ARGUMENT: the caller named a directory, not an
     * escape from it. */
    int (*set_assets_dir)(const uint8_t *dir, uint64_t dir_len);

    /* Renders the current scene into rgba (width*height*4 bytes, row-major,
     * top row first, non-premultiplied alpha). Creates the Vulkan objects
     * on first use; answers MCBOT_RENDER_NO_VULKAN_DEVICE when the host
     * has none. */
    int (*render)(uint8_t *rgba, uint64_t rgba_len, uint32_t width, uint32_t height);

    /* Writes the device the last render used into out and answers how many
     * bytes were written (0 when the plugin has not rendered yet). */
    int (*device_name)(uint8_t *out, uint64_t out_len);

    /* Frees everything reset() would keep: the Vulkan objects and the
     * cached assets. Called by the loader before dlclose(). */
    int (*shutdown)(void);
} McRenderPlugin;

/* The one symbol a plugin exports. */
typedef const McRenderPlugin *(*mcbot_render_plugin_entry_fn)(void);

/* ===========================================================================
 * THE LOADER (implemented in ffi-thin, compiled into libmcbot)
 * ===========================================================================
 *
 * One plugin is loaded per process. mcbot_render_plugin_load() closes a
 * previously loaded plugin first, so a caller never juggles two handles.
 * Path bytes are (pointer, length) without a NUL, like every other buffer
 * in this ABI; the loader copies them.
 *
 * The status codes below answer questions a report or a test asks:
 *   0  nothing loaded, nothing tried yet
 *   1  a plugin is loaded (mcbot_render_plugin_* forward to it)
 *   2  MCBOT_RENDER_NO_PLUGIN: the last load() found no plugin
 *   3  MCBOT_RENDER_ABI_MISMATCH: the last load() found a wrong-ABI plugin
 */

int32_t mcbot_render_plugin_status(void);
int32_t mcbot_render_plugin_load(const uint8_t *path, uint64_t path_len);
int32_t mcbot_render_plugin_loaded(void);
int32_t mcbot_render_plugin_abi(void);
int32_t mcbot_render_plugin_caps_loaded(void);
int32_t mcbot_render_plugin_device(uint8_t *out, uint64_t out_len);
int32_t mcbot_render_plugin_close(void);

int32_t mcbot_render_scene_reset(void);
int32_t mcbot_render_scene_camera(double ox, double oy, double oz,
                                  double fx, double fy, double fz,
                                  double rx, double ry, double rz,
                                  double ux, double uy, double uz,
                                  double tan_x, double tan_y);
int32_t mcbot_render_scene_world(int32_t min_x, int32_t min_y, int32_t min_z,
                                 uint32_t nx, uint32_t ny, uint32_t nz);
int32_t mcbot_render_scene_block(uint64_t index, uint16_t block,
                                 uint8_t light, uint8_t flags);
int32_t mcbot_render_scene_entity(uint32_t id,
                                  double min_x, double min_y, double min_z,
                                  double max_x, double max_y, double max_z);
int32_t mcbot_render_scene_particle(double x, double y, double z);
int32_t mcbot_render_scene_sign(double x, double y, double z,
                                const uint8_t *text, uint64_t text_len);
int32_t mcbot_render_assets_dir(const uint8_t *dir, uint64_t dir_len);
int32_t mcbot_render_render(uint8_t *rgba, uint64_t rgba_len,
                            uint32_t width, uint32_t height);

#ifdef __cplusplus
}
#endif

#endif /* MCBOT_RENDER_PLUGIN_H */

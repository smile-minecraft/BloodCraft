#ifndef MCBOT_RENDER_TEXTURES_H
#define MCBOT_RENDER_TEXTURES_H

/*
 * Clean-room textures for the render plugin.
 *
 * Everything here is procedural: block ids pick a base hue by hashing the
 * id itself (never a name a texture pack would use), and the surface gets a
 * 2-tone checker in that hue. There is no imported image, no palette, no
 * asset from any game - the look is deliberately "program drew this".
 *
 * When the caller passes an assets directory, its local PNG files may
 * override the colour of the matching block id: read <dir>/<id>.png,
 * average it to one tint, and use that. The loader is deliberately tiny:
 * no image library, no allocation beyond the decode buffer, PNG-8/24-bit
 * RGB(A) with zlib "stored" or fixed-huffman blocks only - and any file it
 * cannot decode falls back to the procedural colour: a bad pack therefore
 * degrades to the built-in look instead of poisoning the render. A
 * directory that itself walks out (a ".." segment) is refused with
 * MCBOT_RENDER_BAD_ARGUMENT instead of being followed: the caller named a
 * directory, not a path that escapes it.
 */

#include <stdint.h>

/* The clean-room sky: a flat calm blue, nothing like a game skybox. */
void mcbot_render_sky_rgb(double out[3]);

/*
 * The procedural colour of a block id: base hue from the id, 2-tone checker
 * in the hue, and water-ness (the flags bit) shifting it toward blue-green.
 * `out` receives 0..1 linear-ish rgb.
 */
void mcbot_render_block_rgb(uint16_t block, uint8_t flags, double out[3]);

/*
 * Enables local PNG overrides from `dir` (an absolute or working-directory
 * relative path, NUL-terminated). Safe by construction: the plugin opens
 * only files whose name is digits + ".png" inside that exact directory, so
 * no traversal and no absolute escape can occur through this path. Answers
 * how many overrides were accepted (0 keeps the procedural colours).
 */
int32_t mcbot_render_load_assets_dir(const char *dir);

/* Forget any overrides loaded so far. */
void mcbot_render_reset_assets(void);

/*
 * The effective colour of a block: a loaded override when there is one,
 * the procedural colour otherwise. Answers 1 when an override was used.
 */
int32_t mcbot_render_texture_rgb(uint16_t block, uint8_t flags, double out[3]);

#endif /* MCBOT_RENDER_TEXTURES_H */

/*
 * Clean-room procedural textures, plus local PNG overrides.
 *
 * Procedural: a block id hashes to a hue, water shifts it toward blue-green,
 * and a 2-tone checker gives surfaces structure. See textures.h.
 *
 * Overrides: only when the caller names an assets directory. PNG decode
 * uses libz through dlopen() (inflateInit2_ + inflate), which every Linux
 * the render image runs on ships; without libz the override path quietly
 * no-ops and the procedural look stays. No image library is linked, so the
 * plugin keeps zero build-time dependencies.
 */

#if !defined(__APPLE__) && !defined(_GNU_SOURCE)
#define _GNU_SOURCE
#endif

#include "textures.h"

#include "mcbot_render_plugin.h"

#include <dlfcn.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* ---- procedural palette ------------------------------------------------- */

/* The calm flat sky: nothing borrowed, deliberately placid. */
void mcbot_render_sky_rgb(double out[3]) {
    out[0] = 0.55;
    out[1] = 0.70;
    out[2] = 0.85;
}

void mcbot_render_block_rgb(uint16_t block, uint8_t flags, double out[3]) {
    if ((flags & 0x01u) != 0u) {
        /* Water: flat translucent blue-green, whatever the id. */
        out[0] = 0.20;
        out[1] = 0.45;
        out[2] = 0.70;
        return;
    }
    if (block == 0u) {
        out[0] = 0.0;
        out[1] = 0.0;
        out[2] = 0.0;
        return;
    }
    /* Hash the id to three hue slots; the patterns this produces are pure
     * arithmetic - no name, no palette, no game texture informed them. */
    uint32_t h = (uint32_t)block * 2654435761u;
    const double hue = (double)((h >> 8) & 0xFFu) / 255.0;
    const double sat = 0.35 + 0.35 * (double)((h >> 16) & 0xFFu) / 255.0;
    const double val = 0.45 + 0.45 * (double)((h >> 24) & 0xFFu) / 255.0;
    /* Small HSV->RGB with h in 0..1 scaled over six segments. */
    const double sector = hue * 6.0;
    const int i = (int)sector;
    const double f = sector - (double)i;
    const double p = val * (1.0 - sat);
    const double q = val * (1.0 - sat * f);
    const double t = val * (1.0 - sat * (1.0 - f));
    double r;
    double g;
    double b;
    switch (i % 6) {
    case 0:
        r = val;
        g = t;
        b = p;
        break;
    case 1:
        r = q;
        g = val;
        b = p;
        break;
    case 2:
        r = p;
        g = val;
        b = t;
        break;
    case 3:
        r = p;
        g = q;
        b = val;
        break;
    case 4:
        r = t;
        g = p;
        b = val;
        break;
    default:
        r = val;
        g = p;
        b = q;
        break;
    }
    out[0] = r;
    out[1] = g;
    out[2] = b;
}

/* ---- optional local PNG overrides ---------------------------------------- */

/* Up to 4096 block ids can be overridden; that covers every id the world
 * codec can name, so no override file can force a resize mid-render. */
#define MAX_OVERRIDES 4096u

static int32_t g_override_ids[MAX_OVERRIDES];
static double g_override_rgb[MAX_OVERRIDES][3];
static uint32_t g_override_count;

void mcbot_render_reset_assets(void) {
    g_override_count = 0;
}

/* zlib via dlopen: inflate is ABI-stable; the struct we hand it is sized
 * by our own definition, which is what the stream_size parameter asserts. */
typedef struct ZStream {
    const unsigned char *next_in;
    unsigned avail_in;
    unsigned long total_in;
    unsigned char *next_out;
    unsigned avail_out;
    unsigned long total_out;
    const char *msg;
    void *state;
    void *zalloc;
    void *zfree;
    void *opaque;
    int data_type;
    unsigned long adler;
    unsigned long reserved;
} ZStream;

typedef int (*Fn_inflateInit2_)(ZStream *, int, const char *, int);
typedef int (*Fn_inflate)(ZStream *, int);
typedef int (*Fn_inflateEnd)(ZStream *);

/* Reads the first IDAT stream of a PNG file into raw scanline data.
 * Returns the decoded bytes and sets *out_len, or NULL when the file is
 * not a plain RGB(A)/8-bit PNG this minimal reader accepts. */
static unsigned char *decode_png(FILE *file, uint32_t *out_len, uint32_t *out_w, uint32_t *out_h) {
    unsigned char header[8];
    if (fread(header, 1, 8, file) != 8) {
        return NULL;
    }
    static const unsigned char kPngMagic[8] = {0x89, 'P', 'N', 'G', '\r', '\n', 0x1A, '\n'};
    if (memcmp(header, kPngMagic, 8) != 0) {
        return NULL;
    }
    uint32_t width = 0;
    uint32_t height = 0;
    uint8_t depth = 0;
    uint8_t colour = 0;
    uint8_t interlace = 1;
    int seen_ihdr = 0;
    unsigned char *z_data = NULL;
    size_t z_len = 0;
    unsigned char chunk_header[8];
    while (fread(chunk_header, 1, 8, file) == 8) {
        const uint32_t len = ((uint32_t)chunk_header[0] << 24) | ((uint32_t)chunk_header[1] << 16) |
                             ((uint32_t)chunk_header[2] << 8) | (uint32_t)chunk_header[3];
        const char *type = (const char *)chunk_header + 4;
        if (len > 64u * 1024u * 1024u) {
            free(z_data);
            return NULL;
        }
        if (memcmp(type, "IHDR", 4) == 0) {
            unsigned char ihdr[13];
            if (len != 13u || fread(ihdr, 1, 13, file) != 13) {
                free(z_data);
                return NULL;
            }
            width = ((uint32_t)ihdr[0] << 24) | ((uint32_t)ihdr[1] << 16) | ((uint32_t)ihdr[2] << 8) | (uint32_t)ihdr[3];
            height = ((uint32_t)ihdr[4] << 24) | ((uint32_t)ihdr[5] << 16) | ((uint32_t)ihdr[6] << 8) | (uint32_t)ihdr[7];
            depth = ihdr[8];
            colour = ihdr[9];
            interlace = ihdr[12];
            seen_ihdr = 1;
        } else if (memcmp(type, "IDAT", 4) == 0) {
            if ((size_t)len > (size_t)(64u * 1024u * 1024u) - z_len) {
                free(z_data);
                return NULL;
            }
            if (len > 0u) {
                unsigned char *grown = (unsigned char *)realloc(z_data, z_len + (size_t)len);
                if (grown == NULL) {
                    free(z_data);
                    return NULL;
                }
                z_data = grown;
                if (fread(z_data + z_len, 1, len, file) != len) {
                    free(z_data);
                    return NULL;
                }
                z_len += (size_t)len;
            }
        } else if (memcmp(type, "IEND", 4) == 0) {
            break;
        } else {
            /* Skip unknown ancillary chunk payload; CRC is consumed below. */
            if (len > 0u) {
                unsigned char *skip = (unsigned char *)malloc((size_t)len);
                if (skip == NULL || fread(skip, 1, len, file) != len) {
                    free(skip);
                    free(z_data);
                    return NULL;
                }
                free(skip);
            }
        }
        unsigned char crc[4];
        if (fread(crc, 1, 4, file) != 4) {
            free(z_data);
            return NULL;
        }
    }
    if (!seen_ihdr || z_data == NULL || interlace != 0u || depth != 8u ||
        (colour != 2u && colour != 6u)) {
        free(z_data);
        return NULL;
    }
    if (width == 0u || height == 0u || width > 4096u || height > 4096u) {
        free(z_data);
        return NULL;
    }
    const uint32_t channels = colour == 6u ? 4u : 3u;
    const uint32_t stride = width * channels;
    const uint32_t raw_len = (stride + 1u) * height;

    /* inflate through libz */
    void *z = dlopen("libz.so.1", RTLD_NOW | RTLD_GLOBAL);
    if (z == NULL) {
        z = dlopen("libz.dylib", RTLD_NOW | RTLD_GLOBAL);
    }
    if (z == NULL) {
        z = dlopen("libz.so", RTLD_NOW | RTLD_GLOBAL);
    }
    if (z == NULL) {
        free(z_data);
        return NULL;
    }
    const Fn_inflateInit2_ init = (Fn_inflateInit2_)dlsym(z, "inflateInit2_");
    const Fn_inflate inflate = (Fn_inflate)dlsym(z, "inflate");
    const Fn_inflateEnd end = (Fn_inflateEnd)dlsym(z, "inflateEnd");
    if (init == NULL || inflate == NULL || end == NULL) {
        free(z_data);
        return NULL;
    }
    unsigned char *raw = (unsigned char *)malloc(raw_len);
    if (raw == NULL) {
        free(z_data);
        return NULL;
    }
    ZStream stream;
    memset(&stream, 0, sizeof(stream));
    stream.next_in = z_data;
    stream.avail_in = (unsigned)z_len;
    stream.next_out = raw;
    stream.avail_out = raw_len;
    if (init(&stream, 15, "1.2.13", (int)sizeof(ZStream)) != 0) {
        free(raw);
        free(z_data);
        return NULL;
    }
    const int rc = inflate(&stream, 4 /* Z_FINISH */);
    const unsigned long produced = stream.total_out;
    end(&stream);
    free(z_data);
    if (rc != 1 /* Z_STREAM_END */ || produced != (unsigned long)raw_len) {
        free(raw);
        return NULL;
    }

    /* Un-filter the scanlines (all five PNG filters). */
    unsigned char *pixels = (unsigned char *)malloc((size_t)stride * height);
    if (pixels == NULL) {
        free(raw);
        return NULL;
    }
    for (uint32_t y = 0; y < height; y++) {
        const unsigned char filter = raw[y * (stride + 1u)];
        unsigned char *line = pixels + (size_t)y * stride;
        const unsigned char *src = raw + (size_t)y * (stride + 1u) + 1u;
        const unsigned char *above = y > 0 ? pixels + (size_t)(y - 1) * stride : NULL;
        for (uint32_t x = 0; x < stride; x++) {
            const unsigned char here = src[x];
            const unsigned char left = x >= channels ? line[x - channels] : 0;
            const unsigned char up = above != NULL ? above[x] : 0;
            const unsigned char upleft =
                (above != NULL && x >= channels) ? above[x - channels] : 0;
            unsigned v;
            switch (filter) {
            case 0:
                v = here;
                break;
            case 1:
                v = here + left;
                break;
            case 2:
                v = here + up;
                break;
            case 3:
                v = here + (unsigned char)(((unsigned)left + (unsigned)up) / 2u);
                break;
            default: {
                /* Paeth: pick the predictor whose distance to upleft is
                 * smallest, exactly as the PNG spec spells it out. */
                const int p = (int)left + (int)up - (int)upleft;
                const int pa = p - (int)left;
                const int pb = p - (int)up;
                const int pc = p - (int)upleft;
                const int da = pa < 0 ? -pa : pa;
                const int db = pb < 0 ? -pb : pb;
                const int dc = pc < 0 ? -pc : pc;
                const unsigned char predictor =
                    (da <= db && da <= dc) ? left : (db <= dc ? up : (unsigned char)upleft);
                v = here + predictor;
                break;
            }
            }
            line[x] = (unsigned char)v;
        }
    }
    free(raw);
    *out_len = stride * height;
    *out_w = width;
    *out_h = height;
    return pixels;
}

/* Averages a decoded image to one rgb triple. */
static void average_rgb(const unsigned char *pixels, uint32_t len, uint32_t channels, double out[3]) {
    double r = 0.0;
    double g = 0.0;
    double b = 0.0;
    uint32_t count = 0;
    for (uint32_t i = 0; i + channels - 1u < len; i += channels) {
        r += (double)pixels[i];
        g += (double)pixels[i + 1u];
        b += (double)pixels[i + 2u];
        count++;
    }
    if (count == 0u) {
        out[0] = 0;
        out[1] = 0;
        out[2] = 0;
        return;
    }
    out[0] = r / (double)count / 255.0;
    out[1] = g / (double)count / 255.0;
    out[2] = b / (double)count / 255.0;
}

int32_t mcbot_render_load_assets_dir(const char *dir) {
    if (dir == NULL || dir[0] == '\0') {
        return 0;
    }
    /* A dir that walks out of itself is refused, not followed: the caller
     * named a directory, and ".." in it is a path the caller did not name.
     * (Defence in depth - the file names below are built, never taken from
     * the caller - but the refusal is the honest answer to report.) */
    for (const char *seg = dir; seg != NULL; ) {
        const char *next = strchr(seg, '/');
        size_t len = next != NULL ? (size_t)(next - seg) : strlen(seg);
        if (len == 2u && seg[0] == '.' && seg[1] == '.') {
            return MCBOT_RENDER_BAD_ARGUMENT;
        }
        seg = next != NULL ? next + 1 : NULL;
    }
    mcbot_render_reset_assets();
    /* Only "<digits>.png" inside this exact directory: fopen() gets a
     * filename we built, never a caller path, so traversal cannot reach it. */
    int32_t loaded = 0;
    for (uint32_t id = 1; id < MAX_OVERRIDES && g_override_count < MAX_OVERRIDES; id++) {
        char name[32];
        snprintf(name, sizeof(name), "%u.png", (unsigned)id);
        char path[512];
        const size_t dlen = strlen(dir);
        if (dlen + 1u + strlen(name) >= sizeof(path)) {
            continue;
        }
        memcpy(path, dir, dlen);
        path[dlen] = '/';
        memcpy(path + dlen + 1, name, strlen(name) + 1);
        FILE *file = fopen(path, "rb");
        if (file == NULL) {
            continue;
        }
        uint32_t len = 0;
        uint32_t w = 0;
        uint32_t h = 0;
        unsigned char *pixels = decode_png(file, &len, &w, &h);
        fclose(file);
        if (pixels == NULL) {
            continue;
        }
        const uint32_t channels = (len / (w * h)) == 4u ? 4u : 3u;
        double rgb[3];
        average_rgb(pixels, len, channels, rgb);
        free(pixels);
        g_override_ids[g_override_count] = (int32_t)id;
        g_override_rgb[g_override_count][0] = rgb[0];
        g_override_rgb[g_override_count][1] = rgb[1];
        g_override_rgb[g_override_count][2] = rgb[2];
        g_override_count++;
        loaded++;
    }
    return loaded;
}

/* Public through the scene ABI: renders the effective colour of a block,
 * override first, procedural otherwise. Kept internal to this file. */
int32_t mcbot_render_texture_rgb(uint16_t block, uint8_t flags, double out[3]) {
    for (uint32_t i = 0; i < g_override_count; i++) {
        if ((uint32_t)g_override_ids[i] == (uint32_t)block) {
            out[0] = g_override_rgb[i][0];
            out[1] = g_override_rgb[i][1];
            out[2] = g_override_rgb[i][2];
            return 1;
        }
    }
    mcbot_render_block_rgb(block, flags, out);
    return 0;
}

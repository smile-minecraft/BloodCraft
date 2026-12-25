/*
 * mcbot_crypto: the audited-crypto boundary of ffi-thin.
 *
 * This file implements no primitive. It dlopen()s the system's libcrypto
 * (OpenSSL or LibreSSL), binds a fixed symbol table once, and forwards every
 * call to it. When the library or any symbol is missing, every entry point
 * reports MCBOT_CRYPTO_UNAVAILABLE and the Blood side refuses online mode.
 *
 * Why dlopen instead of linking -lcrypto:
 *   - the library is a runtime property of the machine (Homebrew OpenSSL,
 *     LibreSSL, distro OpenSSL), and a link-time dependency would make the
 *     binary fail to load instead of failing one call with a code the CLI can
 *     explain;
 *   - macOS ships a restricted /usr/lib/libcrypto.dylib that aborts the
 *     process when a non-Apple binary loads it ("loading libcrypto in an
 *     unsafe way"). A candidate list keeps that path out entirely, while a
 *     -lcrypto link would silently bind to it.
 *
 * Secret material only ever lives in the caller's buffers, the library's own
 * key schedule and this process's handle table; nothing here formats, logs or
 * copies it anywhere else, and every close wipes the schedule first.
 */

#include "mcbot_crypto.h"
#include "mcbot_internal.h"

#include <dlfcn.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdlib.h>
#include <string.h>

/* OpenSSL's rsa.h value; the header itself is not a build dependency here. */
#define MCBOT_RSA_PKCS1_PADDING 1

/* Openssl answers these with a context the caller never inspects. */
typedef void *mcbot_evp_ctx;
typedef void *mcbot_evp_cipher;
typedef void *mcbot_evp_pkey;
typedef void *mcbot_evp_pkey_ctx;
typedef void *mcbot_evp_md;
typedef void *mcbot_evp_md_ctx;
typedef void *mcbot_engine;

/* One slot per symbol this ABI calls; every field is resolved or absent. */
struct mcbot_crypto_api {
    mcbot_evp_ctx (*cipher_ctx_new)(void);
    void (*cipher_ctx_free)(mcbot_evp_ctx);
    int32_t (*encrypt_init_ex)(mcbot_evp_ctx, const mcbot_evp_cipher, mcbot_engine, const uint8_t *, const uint8_t *);
    int32_t (*decrypt_init_ex)(mcbot_evp_ctx, const mcbot_evp_cipher, mcbot_engine, const uint8_t *, const uint8_t *);
    int32_t (*cipher_update)(mcbot_evp_ctx, uint8_t *, int32_t *, const uint8_t *, int32_t);
    mcbot_evp_cipher (*aes_128_cfb8)(void);
    mcbot_evp_pkey (*d2i_pubkey)(mcbot_evp_pkey *, const uint8_t **, int64_t);
    void (*pkey_free)(mcbot_evp_pkey);
    int32_t (*pkey_size)(const mcbot_evp_pkey);
    int32_t (*pkey_base_id)(const mcbot_evp_pkey);
    int32_t (*pkey_bits)(const mcbot_evp_pkey);
    mcbot_evp_pkey_ctx (*pkey_ctx_new)(mcbot_evp_pkey, mcbot_engine);
    void (*pkey_ctx_free)(mcbot_evp_pkey_ctx);
    int32_t (*pkey_encrypt_init)(mcbot_evp_pkey_ctx);
    int32_t (*pkey_encrypt)(mcbot_evp_pkey_ctx, uint8_t *, size_t *, const uint8_t *, size_t);
    int32_t (*pkey_ctx_set_rsa_padding)(mcbot_evp_pkey_ctx, int32_t);
    int32_t (*pkey_verify_init)(mcbot_evp_pkey_ctx);
    int32_t (*pkey_ctx_set_signature_md)(mcbot_evp_pkey_ctx, const mcbot_evp_md);
    int32_t (*pkey_verify)(mcbot_evp_pkey_ctx, const uint8_t *, uint64_t, const uint8_t *, uint64_t);
    mcbot_evp_md (*sha1)(void);
    int32_t (*digest)(const void *, uint64_t, uint8_t *, uint32_t *, const mcbot_evp_md, mcbot_engine);
    mcbot_evp_md_ctx (*md_ctx_new)(void);
    void (*md_ctx_free)(mcbot_evp_md_ctx);
    int32_t (*digest_init_ex)(mcbot_evp_md_ctx, const mcbot_evp_md, mcbot_engine);
    int32_t (*digest_update)(mcbot_evp_md_ctx, const void *, uint64_t);
    int32_t (*digest_final_ex)(mcbot_evp_md_ctx, uint8_t *, uint32_t *);
    void (*cleanse)(void *, uint64_t);
    uint64_t (*version_num)(void);
    int32_t (*rand_bytes)(uint8_t *, int32_t);
};

/* The symbol table, in the order a bind reports its first failure. */
static const char *const g_symbol_names[] = {
    "EVP_CIPHER_CTX_new",
    "EVP_CIPHER_CTX_free",
    "EVP_EncryptInit_ex",
    "EVP_DecryptInit_ex",
    "EVP_CipherUpdate",
    "EVP_aes_128_cfb8",
    "d2i_PUBKEY",
    "EVP_PKEY_free",
    "EVP_PKEY_get_size",
    "EVP_PKEY_get_base_id",
    "EVP_PKEY_get_bits",
    "EVP_PKEY_CTX_new",
    "EVP_PKEY_CTX_free",
    "EVP_PKEY_encrypt_init",
    "EVP_PKEY_encrypt",
    "EVP_PKEY_CTX_set_rsa_padding",
    "EVP_PKEY_verify_init",
    "EVP_PKEY_CTX_set_signature_md",
    "EVP_PKEY_verify",
    "EVP_sha1",
    "EVP_Digest",
    "EVP_MD_CTX_new",
    "EVP_MD_CTX_free",
    "EVP_DigestInit_ex",
    "EVP_DigestUpdate",
    "EVP_DigestFinal_ex",
    "OPENSSL_cleanse",
    "OpenSSL_version_num",
    "RAND_bytes",
};
#define MCBOT_SYMBOL_COUNT (sizeof(g_symbol_names) / sizeof(g_symbol_names[0]))

/*
 * Candidate libraries, most specific first. On Darwin the Apple stub under
 * /usr/lib is deliberately absent: loading it aborts the process rather than
 * returning NULL. On Linux the sonames are probed by the loader itself.
 */
#if defined(__APPLE__)
static const char *const g_candidates[] = {
    "/opt/homebrew/opt/openssl@4/lib/libcrypto.4.dylib",
    "/opt/homebrew/opt/openssl@3/lib/libcrypto.3.dylib",
    "/opt/homebrew/opt/openssl@3/lib/libcrypto.dylib",
    "/opt/homebrew/opt/openssl/lib/libcrypto.dylib",
    "/opt/homebrew/opt/libressl/lib/libcrypto.dylib",
    "/opt/homebrew/lib/libcrypto.dylib",
    "/usr/local/opt/openssl@4/lib/libcrypto.4.dylib",
    "/usr/local/opt/openssl@3/lib/libcrypto.3.dylib",
    "/usr/local/opt/openssl/lib/libcrypto.dylib",
    "/usr/local/opt/libressl/lib/libcrypto.dylib",
    "/usr/local/lib/libcrypto.dylib",
    "/opt/local/lib/libcrypto.dylib",
    NULL,
};
#else
static const char *const g_candidates[] = {
    "libcrypto.so.3",
    "libcrypto.so.1.1",
    "libcrypto.so.48",
    "libcrypto.so",
    "/usr/lib/x86_64-linux-gnu/libcrypto.so.3",
    "/usr/lib/aarch64-linux-gnu/libcrypto.so.3",
    "/lib/x86_64-linux-gnu/libcrypto.so.3",
    "/usr/lib64/libcrypto.so.3",
    "/opt/homebrew/opt/openssl@3/lib/libcrypto.so.3",
    NULL,
};
#endif

/* 0 unbound, 1 binding, 2 bound, 3 permanently unavailable. */
static _Atomic int32_t g_state;
static void *g_library;
static struct mcbot_crypto_api g_api;
static int32_t g_missing_symbol; /* 1-based index, 0 when nothing is missing */
static _Atomic uint64_t g_version;

/* Handles are slots 1..MCBOT_CRYPTO_MAX_CONTEXTS in this process's table. */
#define MCBOT_CRYPTO_MAX_CONTEXTS 8

struct mcbot_crypto_slot {
    _Atomic int32_t in_use;
    _Atomic int32_t encrypt;
    mcbot_evp_ctx ctx;
};

static struct mcbot_crypto_slot g_slots[MCBOT_CRYPTO_MAX_CONTEXTS];

static int32_t mcbot_crypto_bound(void);

/* Copies a dlsym result into a typed slot without a function-pointer cast. */
static int32_t mcbot_crypto_bind_symbol(void *field, size_t field_size, const char *name) {
    void *symbol = dlsym(g_library, name);
    if (symbol == NULL) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    if (field_size != sizeof(symbol)) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    memcpy(field, &symbol, field_size);
    return MCBOT_CRYPTO_OK;
}

/*
 * Binds the table from one library. Every required symbol must be present:
 * a partially bound table would fail later, inside a login, where the reason
 * is much harder to report.
 */
static int32_t mcbot_crypto_bind_table(void) {
    struct {
        void *field;
        size_t size;
    } const slots[] = {
        {(void *)&g_api.cipher_ctx_new, sizeof(g_api.cipher_ctx_new)},
        {(void *)&g_api.cipher_ctx_free, sizeof(g_api.cipher_ctx_free)},
        {(void *)&g_api.encrypt_init_ex, sizeof(g_api.encrypt_init_ex)},
        {(void *)&g_api.decrypt_init_ex, sizeof(g_api.decrypt_init_ex)},
        {(void *)&g_api.cipher_update, sizeof(g_api.cipher_update)},
        {(void *)&g_api.aes_128_cfb8, sizeof(g_api.aes_128_cfb8)},
        {(void *)&g_api.d2i_pubkey, sizeof(g_api.d2i_pubkey)},
        {(void *)&g_api.pkey_free, sizeof(g_api.pkey_free)},
        {(void *)&g_api.pkey_size, sizeof(g_api.pkey_size)},
        {(void *)&g_api.pkey_base_id, sizeof(g_api.pkey_base_id)},
        {(void *)&g_api.pkey_bits, sizeof(g_api.pkey_bits)},
        {(void *)&g_api.pkey_ctx_new, sizeof(g_api.pkey_ctx_new)},
        {(void *)&g_api.pkey_ctx_free, sizeof(g_api.pkey_ctx_free)},
        {(void *)&g_api.pkey_encrypt_init, sizeof(g_api.pkey_encrypt_init)},
        {(void *)&g_api.pkey_encrypt, sizeof(g_api.pkey_encrypt)},
        {(void *)&g_api.pkey_ctx_set_rsa_padding, sizeof(g_api.pkey_ctx_set_rsa_padding)},
        {(void *)&g_api.pkey_verify_init, sizeof(g_api.pkey_verify_init)},
        {(void *)&g_api.pkey_ctx_set_signature_md, sizeof(g_api.pkey_ctx_set_signature_md)},
        {(void *)&g_api.pkey_verify, sizeof(g_api.pkey_verify)},
        {(void *)&g_api.sha1, sizeof(g_api.sha1)},
        {(void *)&g_api.digest, sizeof(g_api.digest)},
        {(void *)&g_api.md_ctx_new, sizeof(g_api.md_ctx_new)},
        {(void *)&g_api.md_ctx_free, sizeof(g_api.md_ctx_free)},
        {(void *)&g_api.digest_init_ex, sizeof(g_api.digest_init_ex)},
        {(void *)&g_api.digest_update, sizeof(g_api.digest_update)},
        {(void *)&g_api.digest_final_ex, sizeof(g_api.digest_final_ex)},
        {(void *)&g_api.cleanse, sizeof(g_api.cleanse)},
        {(void *)&g_api.version_num, sizeof(g_api.version_num)},
        {(void *)&g_api.rand_bytes, sizeof(g_api.rand_bytes)},
    };
    const size_t count = sizeof(slots) / sizeof(slots[0]);
    for (size_t i = 0; i < count; i += 1) {
        if (mcbot_crypto_bind_symbol(slots[i].field, slots[i].size, g_symbol_names[i]) != MCBOT_CRYPTO_OK) {
            g_missing_symbol = (int32_t)(i + 1u);
            return MCBOT_CRYPTO_UNAVAILABLE;
        }
    }
    g_missing_symbol = 0;
    return MCBOT_CRYPTO_OK;
}

/*
 * Tries the explicit candidates in order. MCBOT_CRYPTO_LIB, when set, names the
 * one library to use and is the only one tried: an operator who points at a
 * path gets that path's answer, not a silent substitution.
 *
 * The override must be an absolute path. A relative one would resolve against
 * the process's working directory, which belongs to the caller rather than to
 * this file, so it is refused instead of honoured.
 */
static int32_t mcbot_crypto_open_library(void) {
    const char *override = getenv("MCBOT_CRYPTO_LIB");
    if (override != NULL && override[0] != '\0') {
        if (override[0] != '/') {
            return MCBOT_CRYPTO_UNAVAILABLE;
        }
        g_library = dlopen(override, RTLD_NOW | RTLD_LOCAL);
        if (g_library == NULL) {
            return MCBOT_CRYPTO_UNAVAILABLE;
        }
        const int32_t bound = mcbot_crypto_bind_table();
        if (bound != MCBOT_CRYPTO_OK) {
            dlclose(g_library);
            g_library = NULL;
        }
        return bound;
    }
    for (size_t i = 0; g_candidates[i] != NULL; i += 1) {
        g_library = dlopen(g_candidates[i], RTLD_NOW | RTLD_LOCAL);
        if (g_library == NULL) {
            continue;
        }
        if (mcbot_crypto_bind_table() == MCBOT_CRYPTO_OK) {
            return MCBOT_CRYPTO_OK;
        }
        dlclose(g_library);
        g_library = NULL;
    }
    return MCBOT_CRYPTO_UNAVAILABLE;
}

/* Binds once. A second caller waits for the first instead of binding again. */
static int32_t mcbot_crypto_bound(void) {
    int32_t expected = 0;
    if (atomic_load_explicit(&g_state, memory_order_acquire) == 2) {
        return MCBOT_CRYPTO_OK;
    }
    if (atomic_compare_exchange_strong_explicit(&g_state, &expected, 1, memory_order_acq_rel,
                                                memory_order_acquire)) {
        int32_t status = mcbot_crypto_open_library();
        if (status == MCBOT_CRYPTO_OK) {
            uint64_t version = 0;
            if (g_api.version_num != NULL) {
                version = (uint64_t)g_api.version_num();
            }
            atomic_store_explicit(&g_version, version, memory_order_release);
            atomic_store_explicit(&g_state, 2, memory_order_release);
            return MCBOT_CRYPTO_OK;
        }
        atomic_store_explicit(&g_state, 3, memory_order_release);
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    for (;;) {
        int32_t state = atomic_load_explicit(&g_state, memory_order_acquire);
        if (state == 2) {
            return MCBOT_CRYPTO_OK;
        }
        if (state == 3) {
            return MCBOT_CRYPTO_UNAVAILABLE;
        }
        /* state == 0 (another binder gave up mid-way) or 1 (still binding). */
        if (state == 0) {
            return mcbot_crypto_bound();
        }
    }
}

int32_t mcbot_crypto_available(void) {
    return mcbot_crypto_bound() == MCBOT_CRYPTO_OK ? 1 : 0;
}

int32_t mcbot_crypto_missing_symbol(void) {
    if (mcbot_crypto_bound() == MCBOT_CRYPTO_OK) {
        return 0;
    }
    return g_missing_symbol;
}

uint64_t mcbot_crypto_version(void) {
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return 0;
    }
    return atomic_load_explicit(&g_version, memory_order_acquire);
}

const void *mcbot_crypto_anchor(void) {
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return NULL;
    }
    const void *anchor = NULL;
    memcpy(&anchor, &g_api.version_num, sizeof(anchor));
    return anchor;
}

int32_t mcbot_crypto_random(uint8_t *out, uint64_t len) {
    if (out == NULL && len > 0) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    while (len > 0) {
        int32_t chunk = len > 0x7fffffffu ? 0x7fffffff : (int32_t)len;
        if (g_api.rand_bytes(out, chunk) != 1) {
            return MCBOT_CRYPTO_FAILED;
        }
        out += (size_t)chunk;
        len -= (uint64_t)chunk;
    }
    return MCBOT_CRYPTO_OK;
}

int32_t mcbot_crypto_wipe(uint8_t *bytes, uint64_t len) {
    if (bytes == NULL && len > 0) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    if (len > 0) {
        g_api.cleanse(bytes, (size_t)len);
    }
    return MCBOT_CRYPTO_OK;
}

/* --- AES-128-CFB8 -------------------------------------------------------- */

static int64_t mcbot_crypto_slot_of(int64_t handle) {
    if (handle < 1 || handle > MCBOT_CRYPTO_MAX_CONTEXTS) {
        return -1;
    }
    return handle;
}

int64_t mcbot_crypto_cfb8_open(const uint8_t *key, uint64_t key_len, const uint8_t *iv, uint64_t iv_len,
                               int32_t encrypt) {
    if (key == NULL || iv == NULL || key_len != MCBOT_CRYPTO_AES128_KEY_BYTES ||
        iv_len != MCBOT_CRYPTO_AES128_KEY_BYTES) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (encrypt != 0 && encrypt != 1) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    for (size_t i = 0; i < MCBOT_CRYPTO_MAX_CONTEXTS; i += 1) {
        int32_t expected = 0;
        if (!atomic_compare_exchange_strong_explicit(&g_slots[i].in_use, &expected, 1, memory_order_acq_rel,
                                                     memory_order_acquire)) {
            continue;
        }
        mcbot_evp_ctx ctx = g_api.cipher_ctx_new();
        if (ctx == NULL) {
            atomic_store_explicit(&g_slots[i].in_use, 0, memory_order_release);
            return MCBOT_CRYPTO_FAILED;
        }
        mcbot_evp_cipher cipher = g_api.aes_128_cfb8();
        if (cipher == NULL) {
            g_api.cipher_ctx_free(ctx);
            atomic_store_explicit(&g_slots[i].in_use, 0, memory_order_release);
            return MCBOT_CRYPTO_UNAVAILABLE;
        }
        int32_t ok = encrypt == 1 ? g_api.encrypt_init_ex(ctx, cipher, NULL, key, iv)
                                  : g_api.decrypt_init_ex(ctx, cipher, NULL, key, iv);
        if (ok != 1) {
            g_api.cipher_ctx_free(ctx);
            atomic_store_explicit(&g_slots[i].in_use, 0, memory_order_release);
            return MCBOT_CRYPTO_FAILED;
        }
        g_slots[i].ctx = ctx;
        atomic_store_explicit(&g_slots[i].encrypt, encrypt, memory_order_release);
        /* in_use is already 1: the slot becomes visible only now, with ctx set. */
        return (int64_t)(i + 1u);
    }
    return MCBOT_CRYPTO_FAILED;
}

int32_t mcbot_crypto_cfb8_update(int64_t handle, uint8_t *bytes, uint64_t len) {
    const int64_t slot = mcbot_crypto_slot_of(handle);
    if (slot < 0) {
        return MCBOT_CRYPTO_BAD_HANDLE;
    }
    if (bytes == NULL && len > 0) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (atomic_load_explicit(&g_slots[slot - 1].in_use, memory_order_acquire) != 1) {
        return MCBOT_CRYPTO_BAD_HANDLE;
    }
    if (len == 0) {
        return MCBOT_CRYPTO_OK;
    }
    /* EVP takes an int length; a session frame is far below that. */
    if (len > 0x7fffffffu) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    mcbot_evp_ctx ctx = g_slots[slot - 1].ctx;
    int32_t written = 0;
    if (g_api.cipher_update(ctx, bytes, &written, bytes, (int32_t)len) != 1) {
        return MCBOT_CRYPTO_FAILED;
    }
    if ((uint64_t)written != len) {
        return MCBOT_CRYPTO_FAILED;
    }
    return MCBOT_CRYPTO_OK;
}

int32_t mcbot_crypto_cfb8_close(int64_t handle) {
    const int64_t slot = mcbot_crypto_slot_of(handle);
    if (slot < 0) {
        return MCBOT_CRYPTO_BAD_HANDLE;
    }
    int32_t expected = 1;
    if (!atomic_compare_exchange_strong_explicit(&g_slots[slot - 1].in_use, &expected, 2, memory_order_acq_rel,
                                                 memory_order_acquire)) {
        return MCBOT_CRYPTO_BAD_HANDLE;
    }
    mcbot_evp_ctx ctx = g_slots[slot - 1].ctx;
    g_slots[slot - 1].ctx = NULL;
    if (ctx != NULL) {
        /* EVP_CIPHER_CTX_free wipes the key schedule before it releases it. */
        g_api.cipher_ctx_free(ctx);
    }
    atomic_store_explicit(&g_slots[slot - 1].in_use, 0, memory_order_release);
    return MCBOT_CRYPTO_OK;
}

/* --- SHA-1 --------------------------------------------------------------- */

int32_t mcbot_crypto_sha1(const uint8_t *data, uint64_t len, uint8_t *out, uint64_t out_len) {
    if ((data == NULL && len > 0) || out == NULL || out_len < MCBOT_CRYPTO_SHA1_BYTES) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    mcbot_evp_md md = g_api.sha1();
    if (md == NULL) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    uint32_t digest_len = 0;
    if (g_api.digest(data, (size_t)len, out, &digest_len, md, NULL) != 1) {
        return MCBOT_CRYPTO_FAILED;
    }
    if (digest_len != MCBOT_CRYPTO_SHA1_BYTES) {
        return MCBOT_CRYPTO_FAILED;
    }
    return MCBOT_CRYPTO_OK;
}

int32_t mcbot_crypto_sha1_3(const uint8_t *a, uint64_t a_len, const uint8_t *b, uint64_t b_len, const uint8_t *c,
                            uint64_t c_len, uint8_t *out, uint64_t out_len) {
    if ((a == NULL && a_len > 0) || (b == NULL && b_len > 0) || (c == NULL && c_len > 0) || out == NULL ||
        out_len < MCBOT_CRYPTO_SHA1_BYTES) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    mcbot_evp_md md = g_api.sha1();
    if (md == NULL) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    mcbot_evp_md_ctx ctx = g_api.md_ctx_new();
    if (ctx == NULL) {
        return MCBOT_CRYPTO_FAILED;
    }
    int32_t status = MCBOT_CRYPTO_FAILED;
    uint32_t digest_len = 0;
    if (g_api.digest_init_ex(ctx, md, NULL) == 1) {
        if (a_len > 0 && g_api.digest_update(ctx, a, (size_t)a_len) != 1) {
            goto done;
        }
        if (b_len > 0 && g_api.digest_update(ctx, b, (size_t)b_len) != 1) {
            goto done;
        }
        if (c_len > 0 && g_api.digest_update(ctx, c, (size_t)c_len) != 1) {
            goto done;
        }
        if (g_api.digest_final_ex(ctx, out, &digest_len) != 1) {
            goto done;
        }
        if (digest_len != MCBOT_CRYPTO_SHA1_BYTES) {
            goto done;
        }
        status = MCBOT_CRYPTO_OK;
    }
done:
    g_api.md_ctx_free(ctx);
    return status;
}

/* --- RSA (PKCS#1 v1.5) --------------------------------------------------- */

/* EVP_PKEY_RSA from OpenSSL's evp.h; the header is not a build dependency. */
#define MCBOT_EVP_PKEY_RSA 6

/* Parses a DER SubjectPublicKeyInfo. The caller frees what it gets back. */
static mcbot_evp_pkey mcbot_crypto_parse_public_key(const uint8_t *der, uint64_t der_len) {
    if (der == NULL || der_len == 0 || der_len > 0x7fffffffu) {
        return NULL;
    }
    const uint8_t *cursor = der;
    return g_api.d2i_pubkey(NULL, &cursor, (int64_t)der_len);
}

/*
 * The one place that decides whether a parsed key may carry a shared secret:
 * it must be RSA, and its modulus must be at least the protocol's floor. Both
 * checks run on the parsed key, before any byte of a secret is handed to the
 * library, so a wrong or weak key can never consume one.
 */
static int32_t mcbot_crypto_key_width(const mcbot_evp_pkey key) {
    if (key == NULL) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (g_api.pkey_base_id(key) != MCBOT_EVP_PKEY_RSA) {
        return MCBOT_CRYPTO_KEY_NOT_RSA;
    }
    int32_t width = g_api.pkey_size(key);
    if (width < MCBOT_CRYPTO_MIN_RSA_BYTES) {
        // Includes a non-positive width: a key we cannot size is not usable.
        return MCBOT_CRYPTO_KEY_TOO_SMALL;
    }
    // The modulus width is the whole story for PKCS#1 v1.5 padding, so the bit
    // count is only consulted to catch a width the library reports oddly.
    if (g_api.pkey_bits(key) < MCBOT_CRYPTO_MIN_RSA_BYTES * 8) {
        return MCBOT_CRYPTO_KEY_TOO_SMALL;
    }
    return width;
}

int32_t mcbot_crypto_rsa_public_key_len(const uint8_t *der, uint64_t der_len) {
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    mcbot_evp_pkey key = mcbot_crypto_parse_public_key(der, der_len);
    int32_t width = mcbot_crypto_key_width(key);
    if (key != NULL) {
        g_api.pkey_free(key);
    }
    return width;
}

int32_t mcbot_crypto_rsa_encrypt(const uint8_t *der, uint64_t der_len, const uint8_t *plain, uint64_t plain_len,
                                 uint8_t *out, uint64_t capacity) {
    /*
     * Every buffer is checked before the library sees it. A NULL plaintext with
     * a non-zero length used to reach EVP_PKEY_encrypt and fault, so the caller
     * got a crash instead of a code it could report.
     */
    if ((plain == NULL && plain_len > 0) || out == NULL || capacity == 0) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    mcbot_evp_pkey key = mcbot_crypto_parse_public_key(der, der_len);
    if (key == NULL) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    const int32_t width = mcbot_crypto_key_width(key);
    if (width < 0) {
        g_api.pkey_free(key);
        return width;
    }
    if (capacity < (uint64_t)width) {
        // Refused rather than truncated: a short buffer would encrypt to a
        // ciphertext the caller could not send.
        g_api.pkey_free(key);
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    int32_t status = MCBOT_CRYPTO_FAILED;
    mcbot_evp_pkey_ctx ctx = g_api.pkey_ctx_new(key, NULL);
    if (ctx == NULL) {
        g_api.pkey_free(key);
        return MCBOT_CRYPTO_FAILED;
    }
    if (g_api.pkey_encrypt_init(ctx) != 1) {
        goto done;
    }
    if (g_api.pkey_ctx_set_rsa_padding(ctx, MCBOT_RSA_PKCS1_PADDING) < 1) {
        goto done;
    }
    {
        size_t produced = (size_t)capacity;
        if (g_api.pkey_encrypt(ctx, out, &produced, plain, (size_t)plain_len) != 1) {
            goto done;
        }
        if (produced == 0 || produced > 0x7fffffffu) {
            goto done;
        }
        status = (int32_t)produced;
    }
done:
    g_api.pkey_ctx_free(ctx);
    g_api.pkey_free(key);
    return status;
}

int32_t mcbot_crypto_rsa_verify_sha1(const uint8_t *der, uint64_t der_len, const uint8_t *message,
                                     uint64_t message_len, const uint8_t *signature, uint64_t signature_len) {
    if ((message == NULL && message_len > 0) || signature == NULL || signature_len == 0) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    if (mcbot_crypto_bound() != MCBOT_CRYPTO_OK) {
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    mcbot_evp_pkey key = mcbot_crypto_parse_public_key(der, der_len);
    if (key == NULL) {
        return MCBOT_CRYPTO_BAD_ARGUMENT;
    }
    const int32_t width = mcbot_crypto_key_width(key);
    if (width < 0) {
        g_api.pkey_free(key);
        return width;
    }
    mcbot_evp_md md = g_api.sha1();
    if (md == NULL) {
        g_api.pkey_free(key);
        return MCBOT_CRYPTO_UNAVAILABLE;
    }
    uint8_t digest[MCBOT_CRYPTO_SHA1_BYTES] = {0};
    uint32_t digest_len = 0;
    if (g_api.digest(message, (size_t)message_len, digest, &digest_len, md, NULL) != 1 ||
        digest_len != MCBOT_CRYPTO_SHA1_BYTES) {
        g_api.pkey_free(key);
        return MCBOT_CRYPTO_FAILED;
    }
    int32_t status = MCBOT_CRYPTO_FAILED;
    mcbot_evp_pkey_ctx ctx = g_api.pkey_ctx_new(key, NULL);
    if (ctx == NULL) {
        g_api.pkey_free(key);
        return MCBOT_CRYPTO_FAILED;
    }
    if (g_api.pkey_verify_init(ctx) != 1) {
        goto done;
    }
    if (g_api.pkey_ctx_set_rsa_padding(ctx, MCBOT_RSA_PKCS1_PADDING) < 1) {
        goto done;
    }
    if (g_api.pkey_ctx_set_signature_md(ctx, md) != 1) {
        goto done;
    }
    {
        int32_t verified =
            g_api.pkey_verify(ctx, signature, (size_t)signature_len, digest, (size_t)digest_len);
        status = verified == 1 ? MCBOT_CRYPTO_OK : MCBOT_CRYPTO_FAILED;
    }
done:
    g_api.pkey_ctx_free(ctx);
    g_api.pkey_free(key);
    g_api.cleanse(digest, sizeof(digest));
    return status;
}

#ifndef MCBOT_CRYPTO_H
#define MCBOT_CRYPTO_H

/*
 * mcbot_crypto: the audited-crypto boundary of ffi-thin.
 *
 * Minecraft's online mode needs three primitives, and all three are taken
 * from the system's OpenSSL/LibreSSL instead of being written here:
 *
 *   AES-128-CFB8     the stream cipher the login phase switches to
 *   RSA PKCS#1 v1.5  encrypting the shared secret to the server's public key
 *   SHA-1            the session-server digest, and key fingerprints
 *
 * Nothing in this file implements a primitive. The implementation dlopen()s
 * libcrypto at first use, binds a fixed symbol table and forwards every call.
 * If the library or one of those symbols is missing, every entry point here
 * reports MCBOT_CRYPTO_UNAVAILABLE and the Blood side refuses online mode;
 * there is no fallback and no second implementation to disagree with this
 * one. `mcbot_crypto_available()` reports that decision without doing work.
 *
 * ABI rules (the same three the rest of ffi-thin follows):
 *   - fixed-width integers only: buffers are (pointer, length) pairs and a
 *     handle is an index into this process's table, never a pointer;
 *   - 0 is "no handle" and a negative result is one of the small codes below,
 *     never an OS errno or an OpenSSL error code;
 *   - the caller owns every buffer it passes and destroys every handle it
 *     created, exactly once.
 *
 * Secret material: no function here logs, prints or stores the bytes it is
 * handed beyond the library's own key schedule, the caller's output buffer and
 * this process's handle table. mcbot_crypto_cfb8_close() releases the expanded
 * key through the library's own EVP_CIPHER_CTX_free, which is what clears it, and
 * mcbot_crypto_wipe() exists so the caller can wipe its own copy through the
 * library's cleanse.
 */

#include <stdint.h>

/* Bumped whenever an existing symbol changes meaning or signature. */
#define MCBOT_CRYPTO_ABI_VERSION 1

#define MCBOT_CRYPTO_OK 0
/* libcrypto is absent or lacks one of the symbols this ABI needs. */
#define MCBOT_CRYPTO_UNAVAILABLE (-1)
/* The handle is closed or was never a handle. */
#define MCBOT_CRYPTO_BAD_HANDLE (-2)
/* The key parsed but is not an RSA key. */
#define MCBOT_CRYPTO_KEY_NOT_RSA (-5)
/* The key is RSA but its modulus is below MCBOT_CRYPTO_MIN_RSA_BYTES. */
#define MCBOT_CRYPTO_KEY_TOO_SMALL (-6)
/* A length, key size or buffer argument was refused. */
#define MCBOT_CRYPTO_BAD_ARGUMENT (-3)
/* A primitive was asked for and the library refused the operation. */
#define MCBOT_CRYPTO_FAILED (-4)

/*
 * The smallest RSA modulus this ABI accepts, in bytes (1024 bits). Minecraft's
 * server generates a 1024-bit keypair and vanilla clients accept it, so this is
 * the protocol's floor rather than a policy choice; anything shorter is refused
 * before a secret is encrypted to it. A longer key — including the 2048-bit
 * keys a modified server may send — is accepted.
 */
#define MCBOT_CRYPTO_MIN_RSA_BYTES 128

/* AES-128 key size and CFB8 segment size, in bytes and bits. */
#define MCBOT_CRYPTO_AES128_KEY_BYTES 16
#define MCBOT_CRYPTO_CFB8_SEGMENT_BITS 8
/* SHA-1 digest length, in bytes. */
#define MCBOT_CRYPTO_SHA1_BYTES 20

/*
 * Lazily binds the library and its symbol table, then reports it: 1 when every
 * symbol this ABI uses is present, 0 when the library or one of them is not.
 * Repeated calls reuse the first answer, because a missing library is a
 * property of the machine rather than of the call site.
 *
 * The search order is a fixed list of absolute paths plus the platform
 * sonames. MCBOT_CRYPTO_LIB, when set, replaces that list with one path and is
 * accepted only if it is absolute: a relative value would make the library
 * depend on the working directory, which is the caller's, not this file's. An
 * operator who can set the environment can already preload a library, so this
 * is a convenience for pinning a build, not a boundary.
 */
int32_t mcbot_crypto_available(void);

/*
 * When `mcbot_crypto_available()` answers 0, this names the first symbol that
 * could not be bound, as a 1-based index into the ABI's symbol table (0 when
 * nothing is missing). It exists so an operator sees "libcrypto lacks
 * EVP_PKEY_encrypt" instead of "online mode unavailable".
 */
int32_t mcbot_crypto_missing_symbol(void);

/* The version number the bound library reports, or 0 when it is not bound. */
uint64_t mcbot_crypto_version(void);

/*
 * Overwrites `len` bytes at `bytes` through the library's
 * OPENSSL_cleanse-equivalent, so a wipe is not optimised away. Returns
 * MCBOT_CRYPTO_UNAVAILABLE when there is no library to do it with, so a caller
 * that cannot wipe is told so instead of assuming the memory is clean.
 */
int32_t mcbot_crypto_wipe(uint8_t *bytes, uint64_t len);

/* --- AES-128-CFB8 -------------------------------------------------------- */

/*
 * Creates a CFB8 context keyed with `key` (16 bytes) and initialised with
 * `iv` (16 bytes). `encrypt` is 1 for the sending direction and 0 for the
 * receiving direction; one context does exactly one of the two, because CFB8
 * keeps the ciphertext in its feedback register and cannot do both.
 *
 * Returns a positive handle, or one of the negative codes above.
 */
int64_t mcbot_crypto_cfb8_open(const uint8_t *key, uint64_t key_len, const uint8_t *iv, uint64_t iv_len,
                               int32_t encrypt);

/*
 * Encrypts or decrypts `len` bytes in place. The whole stream is continuous:
 * consecutive calls continue the same CFB8 feedback state, which is what a
 * TCP session does. `len` may be 0.
 */
int32_t mcbot_crypto_cfb8_update(int64_t handle, uint8_t *bytes, uint64_t len);

/*
 * Releases the context, and the key schedule with it, and closes the handle.
 *
 * A handle has one owner: calling update or close on the same handle from two
 * threads at once is not supported.
 */
int32_t mcbot_crypto_cfb8_close(int64_t handle);

/* --- SHA-1 --------------------------------------------------------------- */

/*
 * Writes SHA1(data) into `out` (20 bytes).
 */
int32_t mcbot_crypto_sha1(const uint8_t *data, uint64_t len, uint8_t *out, uint64_t out_len);

/*
 * Writes SHA1(a || b || c) into `out` (20 bytes), one shot. Minecraft's
 * session-server digest is exactly this shape: the server id string, the
 * shared secret and the server's encoded public key, in that order. The
 * hashing stays here so the Blood side never has to concatenate secret bytes
 * into a buffer of its own.
 */
int32_t mcbot_crypto_sha1_3(const uint8_t *a, uint64_t a_len, const uint8_t *b, uint64_t b_len, const uint8_t *c,
                            uint64_t c_len, uint8_t *out, uint64_t out_len);

/* --- RSA (PKCS#1 v1.5) public-key encryption ----------------------------- */

/*
 * Parses `der` (a DER SubjectPublicKeyInfo, which is what the server sends in
 * Encryption Request) and reports the modulus width in bytes without
 * encrypting anything. Returns the width, or a negative code.
 *
 * This exists so the caller can size its buffer and refuse a key that is not
 * RSA — and one shorter than MCBOT_CRYPTO_MIN_RSA_BYTES — *before* it holds a
 * shared secret it would then have to discard. A non-RSA key (an EC key, for
 * instance) answers MCBOT_CRYPTO_KEY_NOT_RSA; a short one answers
 * MCBOT_CRYPTO_KEY_TOO_SMALL; DER that does not parse answers
 * MCBOT_CRYPTO_BAD_ARGUMENT. All three are distinct so the caller can say which
 * happened instead of "bad key".
 */
int32_t mcbot_crypto_rsa_public_key_len(const uint8_t *der, uint64_t der_len);

/*
 * Encrypts `plain` (at most key_bytes - 11 bytes for PKCS#1 v1.5, so 117 for a
 * 128-byte key) with the RSA public key in `der` under PKCS#1 v1.5 padding,
 * which is what the Minecraft login phase specifies. Returns the ciphertext
 * length written to `out` (never more than its `capacity`), or one of the
 * negative codes above.
 *
 * Every buffer is checked before the library sees it: a NULL pointer with a
 * non-zero length is MCBOT_CRYPTO_BAD_ARGUMENT rather than a dereference, and a
 * `capacity` below the key width is refused rather than truncated.
 */
int32_t mcbot_crypto_rsa_encrypt(const uint8_t *der, uint64_t der_len, const uint8_t *plain, uint64_t plain_len,
                                 uint8_t *out, uint64_t capacity);

/* --- CSPRNG -------------------------------------------------------------- */

/*
 * Fills `out` with `len` bytes from the library's CSPRNG. The login shared
 * secret comes from here rather than from a seeded PRNG, because a predictable
 * AES key would make the rest of this file pointless.
 */
int32_t mcbot_crypto_random(uint8_t *out, uint64_t len);

/*
 * Verifies an RSASSA-PKCS1-v1.5 SHA-1 signature: the shape a Yggdrasil
 * `hasJoined` response carries in its `signature` field over its own
 * `serverId`/`name` text. Returns MCBOT_CRYPTO_OK when it verifies,
 * MCBOT_CRYPTO_FAILED when it does not, and a negative code otherwise —
 * including MCBOT_CRYPTO_KEY_NOT_RSA and MCBOT_CRYPTO_KEY_TOO_SMALL from the
 * key checks below, which run before any signature arithmetic.
 */
int32_t mcbot_crypto_rsa_verify_sha1(const uint8_t *der, uint64_t der_len, const uint8_t *message,
                                     uint64_t message_len, const uint8_t *signature, uint64_t signature_len);

#endif /* MCBOT_CRYPTO_H */

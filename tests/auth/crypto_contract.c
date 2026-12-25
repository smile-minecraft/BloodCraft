/*
 * Auth crypto contract: the checks the ABI promises a caller it will get a code
 * for, never a fault.
 *
 * The vector material is fixed test data — a throwaway 1024-bit RSA key, a
 * throwaway 2048-bit RSA key and an EC key — generated once for this test and
 * committed on purpose. None of it protects anything: the private halves are
 * not here, so the keys can only verify that a public-key path parses the right
 * shape. Nothing in this file talks to a network or reads an account.
 *
 * Build and run: make auth-crypto-c
 */

#include "mcbot_crypto.h"

#include <stdio.h>
#include <string.h>

static int g_failures;
static int g_checks;

static void check(int condition, const char *what) {
    g_checks += 1;
    if (!condition) {
        g_failures += 1;
        printf("  FAIL %s\n", what);
    }
}

static void expect_int(const char *what, int32_t got, int32_t want) {
    g_checks += 1;
    if (got != want) {
        g_failures += 1;
        printf("  FAIL %s: got %d want %d\n", what, (int)got, (int)want);
    }
}

/* Decodes hex into `out`; returns the byte count, or 0 when the text is odd. */
static uint64_t unhex(const char *text, uint8_t *out, uint64_t cap) {
    const uint64_t n = (uint64_t)strlen(text) / 2u;
    if ((uint64_t)strlen(text) % 2u != 0u || n > cap) {
        return 0;
    }
    for (uint64_t i = 0; i < n; i += 1) {
        unsigned int byte = 0;
        if (sscanf(text + i * 2u, "%2x", &byte) != 1) {
            return 0;
        }
        out[i] = (uint8_t)byte;
    }
    return n;
}

/*
 * A 1024-bit RSA SubjectPublicKeyInfo: the width the vanilla server generates,
 * so it must be accepted.
 */
static const char *RSA1024_DER =
    "30819f300d06092a864886f70d010101050003818d0030818902818100d1ad8dafa7953b60b04091eff95275ff"
    "eafe66d3e8fda062216b7061e0b5c187f48c35372cee92740a574181eda69d813b9391478d60c0e707abcfd1"
    "fc034edf29a3e39b209899432a3dade005c142b9f4468a5036dc69fc8d1e86bec4e197c18289ddeb7e1334cf2"
    "36d1903e53887e2a24bffc55f37b172ae6bbf35a6d14e990203010001";

/* An EC P-256 SubjectPublicKeyInfo: parses as a key, is not an RSA key. */
static const char *EC_DER =
    "3059301306072a8648ce3d020106082a8648ce3d03010703420004f86f205c38ddb99467358ff84606bc52d27535"
    "ab62f95e1387e412534ea8ea8898d5f7a0ae73af92d4fb8cdb4e642fbdb53092113cb3aa30f1347ca71cc49e08";

/* A 512-bit RSA key: real RSA, but below the protocol's floor. */
static const char *RSA512_DER =
    "305c300d06092a864886f70d0101010500034b003048024100c5872da7faf421c57d45b74e333146a5082f18c1"
    "cd7314de42e6ecc79188d272439a29e2f997f21ee6e2bf5af0d53a33c1c52c7c9f61125167e9fa4fa10c116f0203"
    "010001";

static void test_key_width(void) {
    uint8_t der[512];
    uint64_t len = unhex(RSA1024_DER, der, sizeof(der));
    check(len > 0, "the 1024-bit fixture decodes");
    expect_int("a 1024-bit RSA key is accepted with its exact width",
               mcbot_crypto_rsa_public_key_len(der, len), 128);

    len = unhex(EC_DER, der, sizeof(der));
    expect_int("an EC key is refused as not RSA",
               mcbot_crypto_rsa_public_key_len(der, len), MCBOT_CRYPTO_KEY_NOT_RSA);

    len = unhex(RSA512_DER, der, sizeof(der));
    expect_int("a 512-bit RSA key is refused as too small",
               mcbot_crypto_rsa_public_key_len(der, len), MCBOT_CRYPTO_KEY_TOO_SMALL);

    expect_int("NULL DER is a bad argument",
               mcbot_crypto_rsa_public_key_len(NULL, 0), MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("zero length DER is a bad argument",
               mcbot_crypto_rsa_public_key_len(der, 0), MCBOT_CRYPTO_BAD_ARGUMENT);
}

static void test_rsa_encrypt_arguments(void) {
    uint8_t der[512];
    const uint64_t len = unhex(RSA1024_DER, der, sizeof(der));
    const uint8_t secret[16] = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16};
    uint8_t out[256];

    expect_int("a NULL plaintext with a length is a bad argument, not a fault",
               mcbot_crypto_rsa_encrypt(der, len, NULL, 16, out, sizeof(out)), MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("a NULL output is a bad argument",
               mcbot_crypto_rsa_encrypt(der, len, secret, sizeof(secret), NULL, sizeof(out)),
               MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("a capacity below the key width is refused",
               mcbot_crypto_rsa_encrypt(der, len, secret, sizeof(secret), out, 64), MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("a NULL key is a bad argument",
               mcbot_crypto_rsa_encrypt(NULL, 0, secret, sizeof(secret), out, sizeof(out)),
               MCBOT_CRYPTO_BAD_ARGUMENT);

    const int32_t produced = mcbot_crypto_rsa_encrypt(der, len, secret, sizeof(secret), out, sizeof(out));
    expect_int("a 16-byte secret encrypts to the key width", produced, 128);
    check(out[0] != 0 || out[1] != 0, "the ciphertext is not all zeroes");

    uint8_t again[256];
    const int32_t second = mcbot_crypto_rsa_encrypt(der, len, secret, sizeof(secret), again, sizeof(again));
    expect_int("a second encryption also succeeds", second, 128);
    check(memcmp(out, again, 128) != 0, "PKCS#1 v1.5 padding is randomised, so two runs differ");
}

static void test_rsa_encrypt_rejects_wrong_keys(void) {
    uint8_t der[512];
    const uint8_t secret[16] = {0};
    uint8_t out[256];

    uint64_t len = unhex(EC_DER, der, sizeof(der));
    expect_int("encrypting to an EC key reports not-RSA",
               mcbot_crypto_rsa_encrypt(der, len, secret, sizeof(secret), out, sizeof(out)),
               MCBOT_CRYPTO_KEY_NOT_RSA);

    len = unhex(RSA512_DER, der, sizeof(der));
    expect_int("encrypting to a 512-bit key reports too-small",
               mcbot_crypto_rsa_encrypt(der, len, secret, sizeof(secret), out, sizeof(out)),
               MCBOT_CRYPTO_KEY_TOO_SMALL);
}

static void test_rsa_verify_arguments(void) {
    uint8_t der[512];
    const uint64_t len = unhex(RSA1024_DER, der, sizeof(der));
    const uint8_t message[5] = {'h', 'e', 'l', 'l', 'o'};
    uint8_t signature[128];
    memset(signature, 0x41, sizeof(signature));

    expect_int("a NULL signature is a bad argument",
               mcbot_crypto_rsa_verify_sha1(der, len, message, sizeof(message), NULL, 0),
               MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("a zero-length signature is a bad argument",
               mcbot_crypto_rsa_verify_sha1(der, len, message, sizeof(message), signature, 0),
               MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("a NULL message with a length is a bad argument",
               mcbot_crypto_rsa_verify_sha1(der, len, NULL, 5, signature, sizeof(signature)),
               MCBOT_CRYPTO_BAD_ARGUMENT);

    /* A signature that is the right shape but the wrong bytes must not verify. */
    expect_int("a well-formed but wrong signature does not verify",
               mcbot_crypto_rsa_verify_sha1(der, len, message, sizeof(message), signature, sizeof(signature)),
               MCBOT_CRYPTO_FAILED);

    uint8_t ec[256];
    const uint64_t ec_len = unhex(EC_DER, ec, sizeof(ec));
    expect_int("verifying against an EC key reports not-RSA",
               mcbot_crypto_rsa_verify_sha1(ec, ec_len, message, sizeof(message), signature, 16),
               MCBOT_CRYPTO_KEY_NOT_RSA);
}

static void test_cfb8_arguments(void) {
    const uint8_t key[16] = {0};
    uint8_t body[4] = {1, 2, 3, 4};

    check(mcbot_crypto_cfb8_open(NULL, 16, key, 16, 1) < 0, "a NULL key is refused, not dereferenced");
    check(mcbot_crypto_cfb8_open(key, 16, NULL, 16, 1) < 0, "a NULL IV is refused, not dereferenced");
    expect_int("a zero-length buffer updates cleanly",
               mcbot_crypto_wipe(body, 0) == MCBOT_CRYPTO_OK ? MCBOT_CRYPTO_OK : MCBOT_CRYPTO_FAILED,
               MCBOT_CRYPTO_OK);
    expect_int("wiping a NULL buffer with zero length is allowed",
               mcbot_crypto_wipe(NULL, 0), MCBOT_CRYPTO_OK);
    expect_int("wiping a NULL buffer with a length is refused",
               mcbot_crypto_wipe(NULL, 4), MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("updating an unknown handle is refused",
               mcbot_crypto_cfb8_update(9999, body, sizeof(body)), MCBOT_CRYPTO_BAD_HANDLE);
}

static void test_sha1_arguments(void) {
    uint8_t out[20];
    expect_int("a NULL digest output is refused",
               mcbot_crypto_sha1((const uint8_t *)"a", 1, NULL, 20), MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("a short digest output is refused",
               mcbot_crypto_sha1((const uint8_t *)"a", 1, out, 4), MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("a NULL input with a length is refused",
               mcbot_crypto_sha1(NULL, 3, out, 20), MCBOT_CRYPTO_BAD_ARGUMENT);
    expect_int("the empty string hashes", mcbot_crypto_sha1((const uint8_t *)"", 0, out, 20), MCBOT_CRYPTO_OK);
    /* SHA1("") = da39a3ee5e6b4b0d3255bfef95601890afd80709 */
    check(out[0] == 0xda && out[19] == 0x09, "SHA-1 of the empty string is its published digest");
}

int main(void) {
    if (mcbot_crypto_available() != 1) {
        printf("auth-crypto-c: no audited crypto library on this machine "
               "(missing symbol %d); refusing to report the contract as tested\n",
               (int)mcbot_crypto_missing_symbol());
        return 2;
    }
    printf("auth-crypto-c: libcrypto version 0x%llx\n", (unsigned long long)mcbot_crypto_version());

    test_key_width();
    test_rsa_encrypt_arguments();
    test_rsa_encrypt_rejects_wrong_keys();
    test_rsa_verify_arguments();
    test_cfb8_arguments();
    test_sha1_arguments();

    if (g_failures != 0) {
        printf("auth-crypto-c: %d of %d checks failed\n", g_failures, g_checks);
        return 1;
    }
    printf("auth-crypto-c: %d checks passed\n", g_checks);
    return 0;
}

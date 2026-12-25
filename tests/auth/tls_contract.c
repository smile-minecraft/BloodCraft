/*
 * TLS boundary contract: one small program per question, driven by
 * tests/auth/test_tls_boundary.py, which owns the servers and the certificates.
 *
 *   arguments                          every argument the ABI refuses
 *   image                              the path of the bound libcrypto
 *   refusal                            mcbot_tls_refusal()
 *   exchange HOST PORT CA SETUP TOTAL  open, send REQUEST, read to the end
 *   persist HOST PORT CA               keep sending until the peer is gone
 *   residue HOST PORT CA               exchange, watching what libssl frees
 *
 * It is built with AddressSanitizer, so each of these is also a memory check.
 */

#if !defined(__APPLE__)
/* dladdr() and Dl_info on glibc and musl. */
#define _GNU_SOURCE
#endif

#include "mcbot_crypto.h"
#include "mcbot_internal.h"
#include "mcbot_tls.h"

#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

/* The two made-up credentials the residue check looks for in freed memory. */
static const char REQUEST_MARK[] = "canary-in-the-request";
static const char RESPONSE_MARK[] = "canary-in-the-response";

static int g_failures;
static int g_checks;

static void expect(const char *what, int64_t got, int64_t want) {
    g_checks += 1;
    if (got != want) {
        g_failures += 1;
        printf("  FAIL %s: got %lld want %lld\n", what, (long long)got, (long long)want);
    }
}

static int64_t open_text(const char *host, uint32_t port, const char *ca, uint64_t setup_ms, uint64_t total_ms) {
    return mcbot_tls_open((const uint8_t *)host, strlen(host), port, (const uint8_t *)ca, strlen(ca), setup_ms,
                          total_ms);
}

static int check_arguments(void) {
    static const char *const hosts[] = {
        "",         ".",          ".example.com", "example.com.",  "a..b",         "127.0.0.1", "10",
        "a.b.1",    "exa mple",   "example.com/", "user@host.com", "example:443",  "[::1]",     "ex\nample.com",
        "h\xc3\xa9", "*.example.com",
    };
    char what[128];
    for (size_t i = 0; i < sizeof(hosts) / sizeof(hosts[0]); i += 1) {
        snprintf(what, sizeof(what), "host number %zu is refused", i);
        expect(what, open_text(hosts[i], 443, "", 1000, 1000), MCBOT_TLS_BAD_ARGUMENT);
    }
    static const uint8_t embedded[] = {'a', '.', 'b', 0, 'c'};
    expect("a NUL inside the host is refused", mcbot_tls_open(embedded, 5, 443, NULL, 0, 1000, 1000),
           MCBOT_TLS_BAD_ARGUMENT);
    expect("a NUL inside the path is refused",
           mcbot_tls_open((const uint8_t *)"a.test", 6, 443, embedded, 5, 1000, 1000), MCBOT_TLS_BAD_ARGUMENT);
    char longest[MCBOT_TLS_MAX_HOST_BYTES + 2];
    memset(longest, 'a', sizeof(longest) - 1u);
    longest[sizeof(longest) - 1u] = '\0';
    expect("a host that is too long is refused", open_text(longest, 443, "", 1000, 1000), MCBOT_TLS_BAD_ARGUMENT);
    expect("a NULL host is refused", mcbot_tls_open(NULL, 4, 443, NULL, 0, 1000, 1000), MCBOT_TLS_BAD_ARGUMENT);
    expect("a NULL path with a length is refused",
           mcbot_tls_open((const uint8_t *)"a.test", 6, 443, NULL, 4, 1000, 1000), MCBOT_TLS_BAD_ARGUMENT);
    expect("port 0 is refused", open_text("a.test", 0, "", 1000, 1000), MCBOT_TLS_BAD_ARGUMENT);
    expect("port 65536 is refused", open_text("a.test", 65536, "", 1000, 1000), MCBOT_TLS_BAD_ARGUMENT);
    expect("no setup time is refused", open_text("a.test", 443, "", 0, 1000), MCBOT_TLS_BAD_ARGUMENT);
    expect("no total time is refused", open_text("a.test", 443, "", 1000, 0), MCBOT_TLS_BAD_ARGUMENT);
    expect("an endless wait is refused", open_text("a.test", 443, "", 1000, UINT64_MAX), MCBOT_TLS_BAD_ARGUMENT);

    uint8_t byte = 0;
    static const int64_t handles[] = {INT64_MIN, -1, 0, 1, 8, 9, INT64_MAX};
    for (size_t i = 0; i < sizeof(handles) / sizeof(handles[0]); i += 1) {
        expect("writing to a handle nobody opened", mcbot_tls_write(handles[i], &byte, 1, 1000), MCBOT_TLS_BAD_HANDLE);
        expect("reading from a handle nobody opened", mcbot_tls_read(handles[i], &byte, 1, 1000),
               MCBOT_TLS_BAD_HANDLE);
        expect("closing a handle nobody opened", mcbot_tls_close(handles[i]), MCBOT_TLS_BAD_HANDLE);
    }
    printf("arguments: %d of %d checks failed\n", g_failures, g_checks);
    return g_failures == 0 ? 0 : 1;
}

/* One line per call, so the test can tell which of them answered what. */
static int exchange(const char *host, uint32_t port, const char *ca, uint64_t setup_ms, uint64_t total_ms) {
    const int64_t handle = open_text(host, port, ca, setup_ms, total_ms);
    printf("open=%lld\n", (long long)(handle > 0 ? 0 : handle));
    if (handle < 1) {
        /* What a careless caller would do next must not reach the peer either. */
        printf("write=%d\n",
               (int)mcbot_tls_write(handle, (const uint8_t *)REQUEST_MARK, sizeof(REQUEST_MARK) - 1u, 1000));
        return 0;
    }
    printf("write=%d\n", (int)mcbot_tls_write(handle, (const uint8_t *)REQUEST_MARK, sizeof(REQUEST_MARK) - 1u, 1000));
    uint8_t buffer[4096];
    int64_t total = 0;
    int64_t got = 0;
    do {
        got = mcbot_tls_read(handle, buffer, sizeof(buffer), setup_ms);
        total += got > 0 ? got : 0;
    } while (got > 0);
    printf("read=%lld\nend=%lld\n", (long long)total, (long long)got);
    if (got < 0) {
        printf("again=%lld\n", (long long)mcbot_tls_read(handle, buffer, sizeof(buffer), 1000));
    }
    printf("close=%d\n", (int)mcbot_tls_close(handle));
    printf("closed=%d\n", (int)mcbot_tls_close(handle));
    return 0;
}

/* A write to a peer that has gone has to come back as a code, not as SIGPIPE. */
static int persist(const char *host, uint32_t port, const char *ca) {
    const int64_t handle = open_text(host, port, ca, 3000, 5000);
    if (handle < 1) {
        printf("open=%lld\n", (long long)handle);
        return 0;
    }
    const struct timespec pause = {0, 5000000};
    int32_t written = MCBOT_TLS_OK;
    for (int i = 0; i < 200 && written == MCBOT_TLS_OK; i += 1) {
        written = mcbot_tls_write(handle, (const uint8_t *)REQUEST_MARK, sizeof(REQUEST_MARK) - 1u, 1000);
        nanosleep(&pause, NULL);
    }
    printf("write=%d\nclose=%d\n", (int)written, (int)mcbot_tls_close(handle));
    return 0;
}

/* --- residue ------------------------------------------------------------- */

/*
 * OpenSSL is given an allocator that remembers each block's size and searches it
 * for the two marks at the moment it is given back. Whatever libssl did not
 * clear by then would stay readable in the heap.
 */
static int64_t g_blocks_freed;
static int64_t g_request_residue;
static int64_t g_response_residue;

#define HEADER_BYTES 16u

static int holds(const uint8_t *bytes, size_t len, const char *mark) {
    const size_t width = strlen(mark);
    for (size_t at = 0; at + width <= len; at += 1) {
        if (memcmp(bytes + at, mark, width) == 0) {
            return 1;
        }
    }
    return 0;
}

static void *watched_malloc(size_t size, const char *file, int line) {
    (void)file;
    (void)line;
    uint8_t *block = malloc(size + HEADER_BYTES);
    if (block == NULL) {
        return NULL;
    }
    memcpy(block, &size, sizeof(size));
    return block + HEADER_BYTES;
}

static void watched_free(void *pointer, const char *file, int line) {
    (void)file;
    (void)line;
    if (pointer == NULL) {
        return;
    }
    uint8_t *block = (uint8_t *)pointer - HEADER_BYTES;
    size_t size = 0;
    memcpy(&size, block, sizeof(size));
    g_blocks_freed += 1;
    g_request_residue += holds(pointer, size, REQUEST_MARK);
    g_response_residue += holds(pointer, size, RESPONSE_MARK);
    free(block);
}

static void *watched_realloc(void *pointer, size_t size, const char *file, int line) {
    if (pointer == NULL) {
        return watched_malloc(size, file, line);
    }
    size_t old = 0;
    memcpy(&old, (uint8_t *)pointer - HEADER_BYTES, sizeof(old));
    void *grown = watched_malloc(size, file, line);
    if (grown != NULL) {
        memcpy(grown, pointer, old < size ? old : size);
        watched_free(pointer, file, line);
    }
    return grown;
}

static int residue(const char *host, uint32_t port, const char *ca) {
    typedef int (*set_functions)(void *(*)(size_t, const char *, int),
                                 void *(*)(void *, size_t, const char *, int),
                                 void (*)(void *, const char *, int));
    Dl_info info;
    memset(&info, 0, sizeof(info));
    const void *anchor = mcbot_crypto_anchor();
    if (anchor == NULL || dladdr(anchor, &info) == 0) {
        printf("residue: no libcrypto\n");
        return 2;
    }
    void *library = dlopen(info.dli_fname, RTLD_NOW | RTLD_LOCAL);
    void *symbol = library == NULL ? NULL : dlsym(library, "CRYPTO_set_mem_functions");
    set_functions install = NULL;
    memcpy(&install, &symbol, sizeof(install));
    /* Refused once OpenSSL has allocated anything, so 1 means "saw it all". */
    if (install == NULL || install(watched_malloc, watched_realloc, watched_free) != 1) {
        printf("residue: the allocator could not be installed\n");
        return 2;
    }
    const int64_t handle = open_text(host, port, ca, 3000, 5000);
    if (handle < 1) {
        printf("residue: open=%lld\n", (long long)handle);
        return 2;
    }
    const int32_t written =
        mcbot_tls_write(handle, (const uint8_t *)REQUEST_MARK, sizeof(REQUEST_MARK) - 1u, 1000);
    /* Fewer bytes than the peer sends: the rest is decrypted and never read. */
    uint8_t some[8];
    const int64_t got = mcbot_tls_read(handle, some, sizeof(some), 3000);
    mcbot_tls_close(handle);
    printf("write=%d\nread=%lld\nfreed=%d\nrequest=%lld\nresponse=%lld\n", (int)written, (long long)got,
           g_blocks_freed > 0, (long long)g_request_residue, (long long)g_response_residue);
    return 0;
}

int main(int argc, char **argv) {
    const char *question = argc > 1 ? argv[1] : "";
    if (strcmp(question, "arguments") == 0) {
        return check_arguments();
    }
    if (strcmp(question, "refusal") == 0) {
        printf("refusal=%d\nopen=%lld\n", (int)mcbot_tls_refusal(), (long long)open_text("a.test", 443, "", 100, 100));
        return 0;
    }
    if (strcmp(question, "image") == 0) {
        Dl_info info;
        const void *anchor = mcbot_crypto_anchor();
        if (anchor == NULL || dladdr(anchor, &info) == 0) {
            return 2;
        }
        printf("%s\n", info.dli_fname);
        return 0;
    }
    if (strcmp(question, "exchange") == 0 && argc == 7) {
        return exchange(argv[2], (uint32_t)strtoul(argv[3], NULL, 10), argv[4], strtoull(argv[5], NULL, 10),
                        strtoull(argv[6], NULL, 10));
    }
    if (strcmp(question, "persist") == 0 && argc == 5) {
        return persist(argv[2], (uint32_t)strtoul(argv[3], NULL, 10), argv[4]);
    }
    if (strcmp(question, "residue") == 0 && argc == 5) {
        return residue(argv[2], (uint32_t)strtoul(argv[3], NULL, 10), argv[4]);
    }
    printf("tls_contract: unknown question\n");
    return 2;
}

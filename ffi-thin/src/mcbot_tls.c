/*
 * mcbot_tls: verified TLS client connections through the system's libssl.
 *
 * This file implements no TLS and no certificate check. It binds libssl the way
 * mcbot_crypto.c binds libcrypto, configures it so that a handshake cannot
 * succeed without full verification, and adds what libssl leaves to its caller:
 * a socket, a name lookup and deadlines.
 *
 * Order of events in mcbot_tls_open(), which is what the security argument
 * rests on: arguments, library, trust roots, name lookup, TCP, handshake with
 * verification, a second look at the verification result, and only then a
 * handle. Nothing the caller wants sent can be sent before there is a handle.
 */

#if !defined(__APPLE__)
/* dladdr() and Dl_info on glibc and musl. */
#define _GNU_SOURCE
#endif

#include "mcbot_tls.h"
#include "mcbot_crypto.h"
#include "mcbot_internal.h"

#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/*
 * Values from OpenSSL's ssl.h, tls1.h, x509_vfy.h and x509v3.h; the headers are
 * not a build dependency here. All of them are the same in 3.x and 4.x.
 */
#define MCBOT_SSL_VERIFY_PEER 0x01
#define MCBOT_SSL_ERROR_WANT_READ 2
#define MCBOT_SSL_ERROR_WANT_WRITE 3
#define MCBOT_SSL_ERROR_ZERO_RETURN 6
#define MCBOT_SSL_CTRL_SET_TLSEXT_HOSTNAME 55
#define MCBOT_SSL_CTRL_SET_MIN_PROTO_VERSION 123
#define MCBOT_TLSEXT_NAMETYPE_HOST_NAME 0
#define MCBOT_TLS1_2_VERSION 0x0303
#define MCBOT_SSL_OP_CLEANSE_PLAINTEXT ((uint64_t)1 << 1)
#define MCBOT_SSL_OP_NO_RENEGOTIATION ((uint64_t)1 << 30)
#define MCBOT_X509_V_OK 0
#define MCBOT_X509_V_ERR_CERT_NOT_YET_VALID 9
#define MCBOT_X509_V_ERR_CERT_HAS_EXPIRED 10
#define MCBOT_X509_V_ERR_HOSTNAME_MISMATCH 62
#define MCBOT_X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS 0x4u
#define MCBOT_X509_CHECK_FLAG_NEVER_CHECK_SUBJECT 0x20u

/* Level 2: at least 112-bit security, which rules out SHA-1 and RSA-1024. */
#define MCBOT_TLS_SECURITY_LEVEL 2

/*
 * SSL_OP_CLEANSE_PLAINTEXT, without which received tokens stay behind in
 * libssl's record buffer, exists from this version on. LibreSSL reports
 * 0x20000000 and has no equivalent.
 */
#define MCBOT_OPENSSL_3_0 0x30000000u

/* OpenSSL answers these with pointers this file never looks behind. */
typedef void *mcbot_ssl_ctx;
typedef void *mcbot_ssl;

/*
 * Every function this file calls in OpenSSL, once. The table below, the binder
 * and the call sites are all generated from this list or typed by it, so a
 * symbol cannot be called without having been bound.
 */
#define MCBOT_TLS_SYMBOLS(X)                                                                                         \
    X(client_method, "TLS_client_method", const void *, (void))                                                      \
    X(ctx_new, "SSL_CTX_new", mcbot_ssl_ctx, (const void *))                                                         \
    X(ctx_free, "SSL_CTX_free", void, (mcbot_ssl_ctx))                                                               \
    X(ctx_ctrl, "SSL_CTX_ctrl", long, (mcbot_ssl_ctx, int, long, void *))                                            \
    X(ctx_set_options, "SSL_CTX_set_options", uint64_t, (mcbot_ssl_ctx, uint64_t))                                   \
    X(ctx_set_security_level, "SSL_CTX_set_security_level", void, (mcbot_ssl_ctx, int))                              \
    X(ctx_set_verify, "SSL_CTX_set_verify", void, (mcbot_ssl_ctx, int, void *))                                      \
    X(ctx_load_verify_file, "SSL_CTX_load_verify_file", int, (mcbot_ssl_ctx, const char *))                          \
    X(ssl_new, "SSL_new", mcbot_ssl, (mcbot_ssl_ctx))                                                                \
    X(ssl_free, "SSL_free", void, (mcbot_ssl))                                                                       \
    X(ssl_ctrl, "SSL_ctrl", long, (mcbot_ssl, int, long, void *))                                                    \
    X(set_fd, "SSL_set_fd", int, (mcbot_ssl, int))                                                                   \
    X(set1_host, "SSL_set1_host", int, (mcbot_ssl, const char *))                                                    \
    X(set_hostflags, "SSL_set_hostflags", void, (mcbot_ssl, unsigned int))                                           \
    X(connect, "SSL_connect", int, (mcbot_ssl))                                                                      \
    X(read, "SSL_read", int, (mcbot_ssl, void *, int))                                                               \
    X(write, "SSL_write", int, (mcbot_ssl, const void *, int))                                                       \
    X(shutdown, "SSL_shutdown", int, (mcbot_ssl))                                                                    \
    X(get_error, "SSL_get_error", int, (const mcbot_ssl, int))                                                       \
    X(get_verify_result, "SSL_get_verify_result", long, (const mcbot_ssl))                                           \
    X(get0_peer_certificate, "SSL_get0_peer_certificate", const void *, (const mcbot_ssl))                           \
    X(default_cert_file, "X509_get_default_cert_file", const char *, (void))                                         \
    X(err_clear, "ERR_clear_error", void, (void))

struct mcbot_tls_api {
#define X(field, name, result, args) result(*field) args;
    MCBOT_TLS_SYMBOLS(X)
#undef X
};

static pthread_once_t g_once = PTHREAD_ONCE_INIT;
static struct mcbot_tls_api g_api;
static int32_t g_refusal;

/* --- binding ------------------------------------------------------------- */

/*
 * The path of the libssl that belongs to the bound libcrypto: the same file
 * name with "crypto" replaced, in the same directory. Asking the loader where
 * libcrypto really came from is what makes "the same installation" a fact
 * rather than a search order that happens to agree.
 */
static int mcbot_tls_sibling_path(const void *anchor, char *out, size_t capacity) {
    Dl_info info;
    memset(&info, 0, sizeof(info));
    if (dladdr(anchor, &info) == 0 || info.dli_fname == NULL || info.dli_fname[0] != '/') {
        return 0;
    }
    const char *slash = strrchr(info.dli_fname, '/');
    static const char crypto[] = "libcrypto";
    if (strncmp(slash + 1, crypto, sizeof(crypto) - 1u) != 0) {
        return 0;
    }
    const int directory = (int)(slash + 1 - info.dli_fname);
    const int written =
        snprintf(out, capacity, "%.*slibssl%s", directory, info.dli_fname, slash + 1 + sizeof(crypto) - 1u);
    return written > 0 && (size_t)written < capacity;
}

static int32_t mcbot_tls_bind(void) {
    const void *anchor = mcbot_crypto_anchor();
    if (anchor == NULL) {
        return MCBOT_TLS_NO_LIBCRYPTO;
    }
    if (mcbot_crypto_version() < MCBOT_OPENSSL_3_0) {
        return MCBOT_TLS_OLD_LIBCRYPTO;
    }
    char path[1024];
    if (!mcbot_tls_sibling_path(anchor, path, sizeof(path))) {
        return MCBOT_TLS_NO_LIBSSL;
    }
    void *library = dlopen(path, RTLD_NOW | RTLD_LOCAL);
    if (library == NULL) {
        return MCBOT_TLS_NO_LIBSSL;
    }
    /*
     * dlsym() on a handle also searches what that library depends on, so this is
     * libssl's own view of libcrypto. A different address means a second copy
     * with its own state, and possibly its own version.
     */
    if (dlsym(library, "OpenSSL_version_num") != anchor) {
        dlclose(library);
        return MCBOT_TLS_FOREIGN_LIBSSL;
    }
    void *symbol = NULL;
#define X(field, name, result, args)                                                                                 \
    symbol = dlsym(library, name);                                                                                   \
    if (symbol == NULL) {                                                                                            \
        dlclose(library);                                                                                            \
        return MCBOT_TLS_INCOMPLETE_LIBSSL;                                                                          \
    }                                                                                                                \
    _Static_assert(sizeof(symbol) == sizeof(g_api.field), "a symbol fits its slot");                                 \
    memcpy(&g_api.field, &symbol, sizeof(symbol));
    MCBOT_TLS_SYMBOLS(X)
#undef X
    /* Never unloaded: OpenSSL registers exit handlers that live inside it. */
    return MCBOT_TLS_READY;
}

static void mcbot_tls_bind_once(void) {
    g_refusal = mcbot_tls_bind();
}

int32_t mcbot_tls_refusal(void) {
    if (pthread_once(&g_once, mcbot_tls_bind_once) != 0) {
        return MCBOT_TLS_NO_LIBSSL;
    }
    return g_refusal;
}

/* --- time ---------------------------------------------------------------- */

/* Later than every deadline, and still safe to add a timeout to. */
#define MCBOT_TLS_NO_CLOCK (INT64_MAX / 2)

static int64_t mcbot_tls_now_ms(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return MCBOT_TLS_NO_CLOCK;
    }
    return (int64_t)now.tv_sec * 1000 + now.tv_nsec / 1000000;
}

static int64_t mcbot_tls_earlier(int64_t a, int64_t b) {
    return a < b ? a : b;
}

/*
 * Waits until `fd` is ready for `events` or the deadline passes. The deadline is
 * looked at first, so a peer that is always ready cannot hold a loop past it.
 */
static int32_t mcbot_tls_wait(int fd, short events, int64_t deadline) {
    for (;;) {
        const int64_t now = mcbot_tls_now_ms();
        if (now >= deadline) {
            return MCBOT_TLS_TIMEOUT;
        }
        struct pollfd entry = {.fd = fd, .events = events, .revents = 0};
        /* The deadline is at most MCBOT_TLS_MAX_WAIT_MS away, which fits. */
        const int ready = poll(&entry, 1, (int)(deadline - now));
        if (ready > 0) {
            return MCBOT_TLS_OK;
        }
        if (ready < 0 && errno != EINTR) {
            return MCBOT_TLS_FAILED;
        }
    }
}

/* --- SIGPIPE ------------------------------------------------------------- */

/*
 * libssl writes with write(2), which raises SIGPIPE when the peer has gone away,
 * and a process that has not asked to ignore it dies. macOS can turn that off
 * for one socket (SO_NOSIGPIPE, set where the socket is made). Elsewhere it is
 * blocked for this thread around the call, and one that arrived meanwhile is
 * taken off the queue, so nobody else's SIGPIPE handling changes.
 */
#if defined(__APPLE__)
struct mcbot_tls_sigpipe {
    int unused;
};

static void mcbot_tls_sigpipe_block(struct mcbot_tls_sigpipe *saved) {
    saved->unused = 0;
}

static void mcbot_tls_sigpipe_restore(const struct mcbot_tls_sigpipe *saved) {
    (void)saved;
}
#else
struct mcbot_tls_sigpipe {
    sigset_t previous;
    int was_pending;
    int blocked;
};

static void mcbot_tls_sigpipe_block(struct mcbot_tls_sigpipe *saved) {
    sigset_t only;
    sigset_t pending;
    sigemptyset(&only);
    sigaddset(&only, SIGPIPE);
    sigemptyset(&pending);
    sigpending(&pending);
    saved->was_pending = sigismember(&pending, SIGPIPE) == 1;
    saved->blocked = pthread_sigmask(SIG_BLOCK, &only, &saved->previous) == 0;
}

static void mcbot_tls_sigpipe_restore(const struct mcbot_tls_sigpipe *saved) {
    if (!saved->blocked) {
        return;
    }
    if (!saved->was_pending) {
        sigset_t only;
        const struct timespec none = {0, 0};
        sigemptyset(&only);
        sigaddset(&only, SIGPIPE);
        while (sigtimedwait(&only, NULL, &none) < 0 && errno == EINTR) {
        }
    }
    pthread_sigmask(SIG_SETMASK, &saved->previous, NULL);
}
#endif

/* --- arguments ----------------------------------------------------------- */

/*
 * Copies a DNS name out of the caller's slice, or refuses it.
 *
 * Strict because of what a loose name would do further down: OpenSSL skips the
 * name check for an empty string, reads a leading dot as "any subdomain of", and
 * stops at an embedded NUL.
 */
static int mcbot_tls_copy_host(const uint8_t *host, uint64_t len, char *out) {
    if (host == NULL || len == 0 || len > MCBOT_TLS_MAX_HOST_BYTES) {
        return 0;
    }
    uint64_t label = 0;
    int label_has_letter = 0;
    for (uint64_t i = 0; i < len; i += 1) {
        const uint8_t c = host[i];
        const int letter = (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z');
        if (c == '.') {
            if (label == 0) {
                return 0;
            }
            label = 0;
            label_has_letter = 0;
        } else if (letter || c == '-' || (c >= '0' && c <= '9')) {
            label += 1;
            label_has_letter |= letter;
        } else {
            return 0;
        }
        out[i] = (char)c;
    }
    out[len] = '\0';
    /* No trailing dot, and no all-numeric last label: that would be an address. */
    return label > 0 && label_has_letter;
}

static int mcbot_tls_copy_path(const uint8_t *path, uint64_t len, char *out) {
    if (len > MCBOT_TLS_MAX_PATH_BYTES || (path == NULL && len > 0)) {
        return 0;
    }
    if (len > 0) {
        if (memchr(path, 0, (size_t)len) != NULL) {
            return 0;
        }
        memcpy(out, path, (size_t)len);
    }
    out[len] = '\0';
    return 1;
}

/* --- trust roots --------------------------------------------------------- */

static int mcbot_tls_is_file(const char *path) {
    struct stat info;
    return path != NULL && path[0] != '\0' && stat(path, &info) == 0 && S_ISREG(info.st_mode);
}

/*
 * The one file whose certificates are trusted, or NULL. A file that exists but
 * turns out to be unusable is an error and not a reason to try the next one:
 * somebody put it there, and quietly trusting something else would hide it.
 */
static const char *mcbot_tls_trust_file(const char *chosen) {
    if (chosen[0] != '\0') {
        return mcbot_tls_is_file(chosen) ? chosen : NULL;
    }
    const char *const candidates[] = {
        g_api.default_cert_file(),
        "/etc/ssl/certs/ca-certificates.crt",
        "/etc/pki/tls/certs/ca-bundle.crt",
        "/etc/ssl/ca-bundle.pem",
        "/etc/ssl/cert.pem",
    };
    for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); i += 1) {
        if (mcbot_tls_is_file(candidates[i])) {
            return candidates[i];
        }
    }
    return NULL;
}

/* A context that can only produce verified connections, or a negative code. */
static int32_t mcbot_tls_new_context(const char *ca_file, mcbot_ssl_ctx *out) {
    const char *trust = mcbot_tls_trust_file(ca_file);
    if (trust == NULL) {
        return MCBOT_TLS_NO_TRUST_ROOTS;
    }
    mcbot_ssl_ctx ctx = g_api.ctx_new(g_api.client_method());
    if (ctx == NULL) {
        return MCBOT_TLS_FAILED;
    }
    int32_t status = MCBOT_TLS_FAILED;
    /*
     * openssl.cnf may have put settings into the context already. It cannot add
     * trust roots that way, and every other setting the verification depends on
     * is overwritten here.
     */
    if (g_api.ctx_load_verify_file(ctx, trust) != 1) {
        status = MCBOT_TLS_NO_TRUST_ROOTS;
        goto fail;
    }
    if (g_api.ctx_ctrl(ctx, MCBOT_SSL_CTRL_SET_MIN_PROTO_VERSION, MCBOT_TLS1_2_VERSION, NULL) != 1) {
        goto fail;
    }
    g_api.ctx_set_security_level(ctx, MCBOT_TLS_SECURITY_LEVEL);
    g_api.ctx_set_options(ctx, MCBOT_SSL_OP_CLEANSE_PLAINTEXT | MCBOT_SSL_OP_NO_RENEGOTIATION);
    g_api.ctx_set_verify(ctx, MCBOT_SSL_VERIFY_PEER, NULL);
    *out = ctx;
    return MCBOT_TLS_OK;
fail:
    g_api.ctx_free(ctx);
    g_api.err_clear();
    return status;
}

/* --- name lookup --------------------------------------------------------- */

/*
 * getaddrinfo() has no timeout, so it runs on a thread of its own and the
 * caller waits on a pipe. Whoever finds that the other side has already moved on
 * frees the request: `state` is exchanged exactly once by each of the two.
 */
enum { MCBOT_LOOKUP_RUNNING = 0, MCBOT_LOOKUP_DONE = 1, MCBOT_LOOKUP_ABANDONED = 2 };

struct mcbot_tls_lookup {
    _Atomic int state;
    int done_read;
    int done_write;
    int code;
    struct addrinfo *found;
    char host[MCBOT_TLS_MAX_HOST_BYTES + 1];
    char port[8];
};

static void mcbot_tls_lookup_free(struct mcbot_tls_lookup *lookup) {
    if (lookup->code == 0 && lookup->found != NULL) {
        freeaddrinfo(lookup->found);
    }
    if (lookup->done_read >= 0) {
        close(lookup->done_read);
    }
    if (lookup->done_write >= 0) {
        close(lookup->done_write);
    }
    free(lookup);
}

static void *mcbot_tls_lookup_run(void *argument) {
    struct mcbot_tls_lookup *lookup = argument;
    struct addrinfo hints;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    hints.ai_flags = AI_ADDRCONFIG;
    lookup->code = getaddrinfo(lookup->host, lookup->port, &hints, &lookup->found);
    if (atomic_exchange_explicit(&lookup->state, MCBOT_LOOKUP_DONE, memory_order_acq_rel) ==
        MCBOT_LOOKUP_ABANDONED) {
        mcbot_tls_lookup_free(lookup);
        return NULL;
    }
    const uint8_t byte = 1;
    while (write(lookup->done_write, &byte, 1) < 0 && errno == EINTR) {
    }
    return NULL;
}

/* On MCBOT_TLS_OK the caller owns `*out` and frees it. */
static int32_t mcbot_tls_resolve(const char *host, uint32_t port, int64_t deadline, struct mcbot_tls_lookup **out) {
    struct mcbot_tls_lookup *lookup = calloc(1, sizeof(*lookup));
    if (lookup == NULL) {
        return MCBOT_TLS_FAILED;
    }
    int ends[2] = {-1, -1};
    if (pipe(ends) != 0) {
        free(lookup);
        return MCBOT_TLS_FAILED;
    }
    fcntl(ends[0], F_SETFD, FD_CLOEXEC);
    fcntl(ends[1], F_SETFD, FD_CLOEXEC);
    lookup->done_read = ends[0];
    lookup->done_write = ends[1];
    snprintf(lookup->host, sizeof(lookup->host), "%s", host);
    snprintf(lookup->port, sizeof(lookup->port), "%u", (unsigned int)port);

    /* The process's signal handlers must not start running on this thread. */
    sigset_t all;
    sigset_t previous;
    sigfillset(&all);
    const int masked = pthread_sigmask(SIG_SETMASK, &all, &previous) == 0;
    pthread_t worker;
    const int created = pthread_create(&worker, NULL, mcbot_tls_lookup_run, lookup);
    if (masked) {
        pthread_sigmask(SIG_SETMASK, &previous, NULL);
    }
    if (created != 0) {
        mcbot_tls_lookup_free(lookup);
        return MCBOT_TLS_FAILED;
    }

    const int32_t waited = mcbot_tls_wait(lookup->done_read, POLLIN, deadline);
    if (waited != MCBOT_TLS_OK &&
        atomic_exchange_explicit(&lookup->state, MCBOT_LOOKUP_ABANDONED, memory_order_acq_rel) ==
            MCBOT_LOOKUP_RUNNING) {
        pthread_detach(worker);
        return waited;
    }
    pthread_join(worker, NULL);
    if (waited != MCBOT_TLS_OK || lookup->code != 0 || lookup->found == NULL) {
        mcbot_tls_lookup_free(lookup);
        return waited != MCBOT_TLS_OK ? waited : MCBOT_TLS_UNRESOLVED;
    }
    *out = lookup;
    return MCBOT_TLS_OK;
}

/* --- TCP ----------------------------------------------------------------- */

/* Connects to one address. Returns 0 and a descriptor, or a negative code. */
static int32_t mcbot_tls_dial_one(const struct addrinfo *address, int64_t deadline, int *out) {
    const int fd = socket(address->ai_family, address->ai_socktype, address->ai_protocol);
    if (fd < 0) {
        return MCBOT_TLS_UNREACHABLE;
    }
    int32_t status = MCBOT_TLS_FAILED;
    const int flags = fcntl(fd, F_GETFL);
    if (flags < 0 || fcntl(fd, F_SETFL, flags | O_NONBLOCK) != 0 || fcntl(fd, F_SETFD, FD_CLOEXEC) != 0) {
        goto fail;
    }
#if defined(__APPLE__)
    const int on = 1;
    if (setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &on, sizeof(on)) != 0) {
        goto fail;
    }
#endif
    if (connect(fd, address->ai_addr, address->ai_addrlen) != 0) {
        if (errno != EINPROGRESS && errno != EINTR) {
            status = MCBOT_TLS_UNREACHABLE;
            goto fail;
        }
        status = mcbot_tls_wait(fd, POLLOUT, deadline);
        if (status != MCBOT_TLS_OK) {
            goto fail;
        }
        int problem = 0;
        socklen_t size = sizeof(problem);
        if (getsockopt(fd, SOL_SOCKET, SO_ERROR, &problem, &size) != 0 || problem != 0) {
            status = MCBOT_TLS_UNREACHABLE;
            goto fail;
        }
    }
    *out = fd;
    return MCBOT_TLS_OK;
fail:
    close(fd);
    return status;
}

/*
 * Tries the addresses in the resolver's order. Each gets an equal share of the
 * time that is left, so one that swallows packets cannot use up the others'.
 */
static int32_t mcbot_tls_dial(const struct addrinfo *found, int64_t deadline, int *out) {
    int64_t left = 0;
    for (const struct addrinfo *at = found; at != NULL; at = at->ai_next) {
        left += 1;
    }
    int32_t status = MCBOT_TLS_UNREACHABLE;
    for (const struct addrinfo *at = found; at != NULL; at = at->ai_next) {
        const int64_t now = mcbot_tls_now_ms();
        if (now >= deadline) {
            return MCBOT_TLS_TIMEOUT;
        }
        status = mcbot_tls_dial_one(at, now + (deadline - now) / left, out);
        if (status == MCBOT_TLS_OK) {
            return status;
        }
        left -= 1;
    }
    return status;
}

/* --- connections --------------------------------------------------------- */

/* A login makes one request at a time; the rest is room for parallel logins. */
#define MCBOT_TLS_MAX_CONNECTIONS 8

struct mcbot_tls_connection {
    /* 0 free, 1 open, 2 being opened or closed. */
    _Atomic int32_t state;
    int fd;
    mcbot_ssl_ctx ctx;
    mcbot_ssl ssl;
    int64_t deadline;
    /* Set by the first failure; from then on the only valid call is close. */
    int broken;
};

static struct mcbot_tls_connection g_connections[MCBOT_TLS_MAX_CONNECTIONS];

static struct mcbot_tls_connection *mcbot_tls_claim(int64_t handle, int32_t next) {
    if (handle < 1 || handle > MCBOT_TLS_MAX_CONNECTIONS) {
        return NULL;
    }
    struct mcbot_tls_connection *connection = &g_connections[handle - 1];
    int32_t expected = 1;
    if (!atomic_compare_exchange_strong_explicit(&connection->state, &expected, next, memory_order_acq_rel,
                                                 memory_order_acquire)) {
        return NULL;
    }
    return connection;
}

/*
 * Frees whatever has been set up. SSL_free() clears the record buffers and the
 * keys; the context goes last because the connection still refers to it.
 */
static void mcbot_tls_release(struct mcbot_tls_connection *connection) {
    if (connection->ssl != NULL) {
        g_api.ssl_free(connection->ssl);
    }
    if (connection->ctx != NULL) {
        g_api.ctx_free(connection->ctx);
    }
    if (connection->fd >= 0) {
        close(connection->fd);
    }
    g_api.err_clear();
    connection->ssl = NULL;
    connection->ctx = NULL;
    connection->fd = -1;
    atomic_store_explicit(&connection->state, 0, memory_order_release);
}

enum mcbot_tls_step { MCBOT_STEP_CONNECT, MCBOT_STEP_READ, MCBOT_STEP_WRITE };

/*
 * Runs one libssl operation to its end on a non-blocking socket. Returns the
 * positive count libssl returned, 0 for a proper end of stream, or a negative
 * code. A write is all or nothing: partial writes are not enabled.
 */
static int32_t mcbot_tls_drive(struct mcbot_tls_connection *connection, enum mcbot_tls_step step, void *into,
                               const void *from, int len, int64_t deadline) {
    if (mcbot_tls_now_ms() >= deadline) {
        connection->broken = 1;
        return MCBOT_TLS_TIMEOUT;
    }
    for (;;) {
        struct mcbot_tls_sigpipe saved;
        int result = 0;
        g_api.err_clear();
        mcbot_tls_sigpipe_block(&saved);
        switch (step) {
        case MCBOT_STEP_CONNECT:
            result = g_api.connect(connection->ssl);
            break;
        case MCBOT_STEP_READ:
            result = g_api.read(connection->ssl, into, len);
            break;
        case MCBOT_STEP_WRITE:
            result = g_api.write(connection->ssl, from, len);
            break;
        }
        const int error = result > 0 ? 0 : g_api.get_error(connection->ssl, result);
        mcbot_tls_sigpipe_restore(&saved);
        if (result > 0) {
            return result;
        }
        if (error == MCBOT_SSL_ERROR_ZERO_RETURN && step == MCBOT_STEP_READ) {
            return 0;
        }
        int32_t waited = MCBOT_TLS_CLOSED;
        if (error == MCBOT_SSL_ERROR_WANT_READ) {
            waited = mcbot_tls_wait(connection->fd, POLLIN, deadline);
        } else if (error == MCBOT_SSL_ERROR_WANT_WRITE) {
            waited = mcbot_tls_wait(connection->fd, POLLOUT, deadline);
        }
        if (waited != MCBOT_TLS_OK) {
            connection->broken = 1;
            return waited;
        }
    }
}

/* Which of the three things a user can act on a verification failure was. */
static int32_t mcbot_tls_verdict(long result) {
    switch (result) {
    case MCBOT_X509_V_OK:
        return MCBOT_TLS_OK;
    case MCBOT_X509_V_ERR_CERT_NOT_YET_VALID:
    case MCBOT_X509_V_ERR_CERT_HAS_EXPIRED:
        return MCBOT_TLS_CERT_DATES;
    case MCBOT_X509_V_ERR_HOSTNAME_MISMATCH:
        return MCBOT_TLS_CERT_NAME;
    default:
        return MCBOT_TLS_CERT_UNTRUSTED;
    }
}

static int32_t mcbot_tls_handshake(struct mcbot_tls_connection *connection, char *host, int64_t deadline) {
    connection->ssl = g_api.ssl_new(connection->ctx);
    if (connection->ssl == NULL) {
        return MCBOT_TLS_FAILED;
    }
    g_api.set_hostflags(connection->ssl, MCBOT_X509_CHECK_FLAG_NO_PARTIAL_WILDCARDS |
                                             MCBOT_X509_CHECK_FLAG_NEVER_CHECK_SUBJECT);
    if (g_api.set1_host(connection->ssl, host) != 1 ||
        g_api.ssl_ctrl(connection->ssl, MCBOT_SSL_CTRL_SET_TLSEXT_HOSTNAME, MCBOT_TLSEXT_NAMETYPE_HOST_NAME, host) !=
            1 ||
        g_api.set_fd(connection->ssl, connection->fd) != 1) {
        return MCBOT_TLS_FAILED;
    }
    const int32_t shaken = mcbot_tls_drive(connection, MCBOT_STEP_CONNECT, NULL, NULL, 0, deadline);
    const int32_t verdict = mcbot_tls_verdict(g_api.get_verify_result(connection->ssl));
    if (shaken <= 0) {
        if (shaken == MCBOT_TLS_TIMEOUT) {
            return shaken;
        }
        return verdict != MCBOT_TLS_OK ? verdict : MCBOT_TLS_HANDSHAKE;
    }
    /*
     * SSL_VERIFY_PEER already ends the handshake on any of this. It is asked
     * again because a handle is a promise, and the answer costs nothing.
     */
    if (verdict != MCBOT_TLS_OK) {
        return verdict;
    }
    if (g_api.get0_peer_certificate(connection->ssl) == NULL) {
        return MCBOT_TLS_CERT_UNTRUSTED;
    }
    return MCBOT_TLS_OK;
}

static int32_t mcbot_tls_establish(struct mcbot_tls_connection *connection, char *host, uint32_t port,
                                   const char *ca_file, int64_t deadline) {
    int32_t status = mcbot_tls_new_context(ca_file, &connection->ctx);
    if (status != MCBOT_TLS_OK) {
        return status;
    }
    struct mcbot_tls_lookup *lookup = NULL;
    status = mcbot_tls_resolve(host, port, deadline, &lookup);
    if (status != MCBOT_TLS_OK) {
        return status;
    }
    status = mcbot_tls_dial(lookup->found, deadline, &connection->fd);
    mcbot_tls_lookup_free(lookup);
    if (status != MCBOT_TLS_OK) {
        return status;
    }
    return mcbot_tls_handshake(connection, host, deadline);
}

static int mcbot_tls_wait_is_valid(uint64_t ms) {
    return ms > 0 && ms <= MCBOT_TLS_MAX_WAIT_MS;
}

int64_t mcbot_tls_open(const uint8_t *host, uint64_t host_len, uint32_t port, const uint8_t *ca_file,
                       uint64_t ca_file_len, uint64_t setup_ms, uint64_t total_ms) {
    char name[MCBOT_TLS_MAX_HOST_BYTES + 1];
    char path[MCBOT_TLS_MAX_PATH_BYTES + 1];
    if (!mcbot_tls_copy_host(host, host_len, name) || !mcbot_tls_copy_path(ca_file, ca_file_len, path) ||
        port == 0 || port > 65535 || !mcbot_tls_wait_is_valid(setup_ms) || !mcbot_tls_wait_is_valid(total_ms)) {
        return MCBOT_TLS_BAD_ARGUMENT;
    }
    const int64_t now = mcbot_tls_now_ms();
    if (now == MCBOT_TLS_NO_CLOCK) {
        return MCBOT_TLS_FAILED;
    }
    if (mcbot_tls_refusal() != MCBOT_TLS_READY) {
        return MCBOT_TLS_UNAVAILABLE;
    }
    for (size_t i = 0; i < MCBOT_TLS_MAX_CONNECTIONS; i += 1) {
        struct mcbot_tls_connection *connection = &g_connections[i];
        int32_t expected = 0;
        if (!atomic_compare_exchange_strong_explicit(&connection->state, &expected, 2, memory_order_acq_rel,
                                                     memory_order_acquire)) {
            continue;
        }
        connection->fd = -1;
        connection->ctx = NULL;
        connection->ssl = NULL;
        connection->broken = 0;
        connection->deadline = now + (int64_t)total_ms;
        const int32_t status = mcbot_tls_establish(connection, name, port, path,
                                                   mcbot_tls_earlier(now + (int64_t)setup_ms, connection->deadline));
        if (status != MCBOT_TLS_OK) {
            mcbot_tls_release(connection);
            return status;
        }
        atomic_store_explicit(&connection->state, 1, memory_order_release);
        return (int64_t)(i + 1u);
    }
    return MCBOT_TLS_FAILED;
}

int32_t mcbot_tls_write(int64_t handle, const uint8_t *bytes, uint64_t len, uint64_t timeout_ms) {
    struct mcbot_tls_connection *connection = mcbot_tls_claim(handle, 1);
    if (connection == NULL) {
        return MCBOT_TLS_BAD_HANDLE;
    }
    if (bytes == NULL || len == 0 || len > INT32_MAX || !mcbot_tls_wait_is_valid(timeout_ms)) {
        return MCBOT_TLS_BAD_ARGUMENT;
    }
    if (connection->broken) {
        return MCBOT_TLS_CLOSED;
    }
    const int64_t deadline = mcbot_tls_earlier(mcbot_tls_now_ms() + (int64_t)timeout_ms, connection->deadline);
    const int32_t written = mcbot_tls_drive(connection, MCBOT_STEP_WRITE, NULL, bytes, (int)len, deadline);
    if (written < 0) {
        return written;
    }
    if ((uint64_t)written != len) {
        connection->broken = 1;
        return MCBOT_TLS_FAILED;
    }
    return MCBOT_TLS_OK;
}

int64_t mcbot_tls_read(int64_t handle, uint8_t *out, uint64_t capacity, uint64_t timeout_ms) {
    struct mcbot_tls_connection *connection = mcbot_tls_claim(handle, 1);
    if (connection == NULL) {
        return MCBOT_TLS_BAD_HANDLE;
    }
    if (out == NULL || capacity == 0 || !mcbot_tls_wait_is_valid(timeout_ms)) {
        return MCBOT_TLS_BAD_ARGUMENT;
    }
    if (connection->broken) {
        return MCBOT_TLS_CLOSED;
    }
    const int len = capacity > INT32_MAX ? INT32_MAX : (int)capacity;
    const int64_t deadline = mcbot_tls_earlier(mcbot_tls_now_ms() + (int64_t)timeout_ms, connection->deadline);
    return mcbot_tls_drive(connection, MCBOT_STEP_READ, out, NULL, len, deadline);
}

int32_t mcbot_tls_close(int64_t handle) {
    struct mcbot_tls_connection *connection = mcbot_tls_claim(handle, 2);
    if (connection == NULL) {
        return MCBOT_TLS_BAD_HANDLE;
    }
    if (!connection->broken) {
        /* One attempt to say goodbye; whether it arrives changes nothing here. */
        struct mcbot_tls_sigpipe saved;
        mcbot_tls_sigpipe_block(&saved);
        g_api.shutdown(connection->ssl);
        mcbot_tls_sigpipe_restore(&saved);
    }
    mcbot_tls_release(connection);
    return MCBOT_TLS_OK;
}

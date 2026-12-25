/*
 * A preloaded library that keeps a process under test on this machine.
 *
 * The login under test is the shipped binary with its real endpoint URLs, and it
 * has no option to send them anywhere else. So the redirection happens outside
 * it: name lookups for the hosts in LOOPBACK_HOSTS answer 127.0.0.1 with the port
 * in LOOPBACK_PORT, every other name does not exist, and a connect() to anything
 * but that one address and port fails. Without this library no test may run the
 * login; the harness checks for the line it writes to LOOPBACK_LOG on load.
 *
 * "slow.test" is a name whose lookup takes longer than any test waits.
 */

#if !defined(__APPLE__)
#define _GNU_SOURCE
#include <dlfcn.h>
#endif

#include <arpa/inet.h>
#include <errno.h>
#include <netdb.h>
#include <netinet/in.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <unistd.h>

static void note(const char *what, const char *detail) {
    const char *path = getenv("LOOPBACK_LOG");
    FILE *log = path == NULL ? NULL : fopen(path, "a");
    if (log != NULL) {
        fprintf(log, "%s %s\n", what, detail);
        fclose(log);
    }
}

__attribute__((constructor)) static void announce(void) {
    note("loaded", "-");
}

static int is_listed(const char *host) {
    const char *at = getenv("LOOPBACK_HOSTS");
    const size_t width = strlen(host);
    while (at != NULL && *at != '\0') {
        const size_t len = strcspn(at, ",");
        if (len == width && strncmp(at, host, len) == 0) {
            return 1;
        }
        at += len + (at[len] == ',' ? 1u : 0u);
    }
    return 0;
}

static int is_allowed(const struct sockaddr *address) {
    const char *port = getenv("LOOPBACK_PORT");
    if (address == NULL || port == NULL || address->sa_family != AF_INET) {
        return 0;
    }
    struct sockaddr_in in;
    memcpy(&in, address, sizeof(in));
    return in.sin_addr.s_addr == htonl(INADDR_LOOPBACK) && ntohs(in.sin_port) == (uint16_t)strtoul(port, NULL, 10);
}

typedef int (*lookup_function)(const char *, const char *, const struct addrinfo *, struct addrinfo **);
typedef int (*connect_function)(int, const struct sockaddr *, socklen_t);

static int redirect_lookup(lookup_function real, const char *host, const struct addrinfo *hints,
                           struct addrinfo **out) {
    note("lookup", host == NULL ? "-" : host);
    if (host != NULL && strcmp(host, "slow.test") == 0) {
        sleep(20);
    }
    if (host == NULL || !is_listed(host)) {
        return EAI_NONAME;
    }
    struct addrinfo numeric = *hints;
    numeric.ai_family = AF_INET;
    numeric.ai_flags = AI_NUMERICHOST | AI_NUMERICSERV;
    return real("127.0.0.1", getenv("LOOPBACK_PORT"), &numeric, out);
}

static int restrict_connect(connect_function real, int fd, const struct sockaddr *address, socklen_t len) {
    if (address != NULL && address->sa_family != AF_INET && address->sa_family != AF_INET6) {
        return real(fd, address, len);
    }
    if (!is_allowed(address)) {
        note("blocked", "connect");
        errno = ENETUNREACH;
        return -1;
    }
    return real(fd, address, len);
}

#if defined(__APPLE__)
static int loopback_getaddrinfo(const char *host, const char *service, const struct addrinfo *hints,
                                struct addrinfo **out) {
    (void)service;
    return redirect_lookup(getaddrinfo, host, hints, out);
}

static int loopback_connect(int fd, const struct sockaddr *address, socklen_t len) {
    return restrict_connect(connect, fd, address, len);
}

/* dyld replaces every other image's use of the second function by the first. */
__attribute__((used, section("__DATA,__interpose"))) static const struct {
    const void *replacement;
    const void *original;
} g_interpose[] = {
    {(const void *)loopback_getaddrinfo, (const void *)getaddrinfo},
    {(const void *)loopback_connect, (const void *)connect},
};
#else
int getaddrinfo(const char *restrict host, const char *restrict service, const struct addrinfo *restrict hints,
                struct addrinfo **restrict out) {
    void *symbol = dlsym(RTLD_NEXT, "getaddrinfo");
    lookup_function real = NULL;
    (void)service;
    memcpy(&real, &symbol, sizeof(real));
    return redirect_lookup(real, host, hints, out);
}

int connect(int fd, const struct sockaddr *address, socklen_t len) {
    void *symbol = dlsym(RTLD_NEXT, "connect");
    connect_function real = NULL;
    memcpy(&real, &symbol, sizeof(real));
    return restrict_connect(real, fd, address, len);
}
#endif

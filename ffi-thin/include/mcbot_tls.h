#ifndef MCBOT_TLS_H
#define MCBOT_TLS_H

/*
 * mcbot_tls: a verified TLS client connection, and nothing above it.
 *
 * The online login has to talk to HTTPS endpoints. This boundary opens one
 * connection to one named host, proves the peer is that host, and moves bytes.
 * It knows nothing about HTTP: framing and parsing are on the Blood side.
 *
 * No TLS is implemented here. The implementation dlopen()s the system's libssl
 * at first use. There is no list of places to look: the only libssl it accepts
 * is the one lying next to the libcrypto that mcbot_crypto has already bound,
 * and only if that libssl itself resolved to the very same loaded libcrypto.
 * Anything else is refused, and so is a library older than OpenSSL 3.0.
 *
 * What a caller can rely on:
 *   - mcbot_tls_open() returns a handle only after the certificate chain, the
 *     validity dates and the host name have all been verified. There is no
 *     argument, environment variable or build flag that skips a check. The one
 *     thing a caller may choose is *which* trust roots to verify against.
 *   - no byte passed to mcbot_tls_write() can reach a peer that failed that
 *     verification, because without a handle there is nothing to write to.
 *   - every call is bounded: by its own timeout, and by the deadline the
 *     connection was opened with.
 *   - libssl's own buffers are cleared when plaintext leaves them and when the
 *     connection is freed. The buffers passed in stay the caller's to clear.
 *
 * What it does not do: consult OCSP or CRLs, use the macOS Keychain, honour
 * SSL_CERT_FILE/SSL_CERT_DIR or a proxy variable, or resume sessions.
 *
 * ABI rules are the ones in mcbot_crypto.h: fixed-width integers and (pointer,
 * length) pairs only, a handle is an index into this process's table, and a
 * negative result is one of the small codes below.
 */

#include <stdint.h>

/* Bumped whenever an existing symbol changes meaning or signature. */
#define MCBOT_TLS_ABI_VERSION 1

#define MCBOT_TLS_OK 0
/* There is no usable libssl; mcbot_tls_refusal() says why. */
#define MCBOT_TLS_UNAVAILABLE (-1)
/* The handle is closed or was never a handle. */
#define MCBOT_TLS_BAD_HANDLE (-2)
/* A host, port, length or timeout was refused before anything was sent. */
#define MCBOT_TLS_BAD_ARGUMENT (-3)
/* The library or the system refused an operation it should not have. */
#define MCBOT_TLS_FAILED (-4)
/* No trust roots were found, or the chosen file holds none that load. */
#define MCBOT_TLS_NO_TRUST_ROOTS (-5)
/* The host name did not resolve. */
#define MCBOT_TLS_UNRESOLVED (-6)
/* No address of the host accepted a connection. */
#define MCBOT_TLS_UNREACHABLE (-7)
/* The call's timeout or the connection's deadline passed. */
#define MCBOT_TLS_TIMEOUT (-8)
/* The certificate is expired or not valid yet. */
#define MCBOT_TLS_CERT_DATES (-9)
/* The certificate is valid, but for another name. */
#define MCBOT_TLS_CERT_NAME (-10)
/* The chain does not end in a trust root, or is otherwise not acceptable. */
#define MCBOT_TLS_CERT_UNTRUSTED (-11)
/* The handshake failed for another reason, such as no common TLS version. */
#define MCBOT_TLS_HANDSHAKE (-12)
/* The connection ended without the peer saying so. */
#define MCBOT_TLS_CLOSED (-13)

/* Why there is no usable libssl, as mcbot_tls_refusal() reports it. */
#define MCBOT_TLS_READY 0
/* mcbot_crypto has no libcrypto, so there is nothing to match a libssl to. */
#define MCBOT_TLS_NO_LIBCRYPTO 1
/* The libcrypto is older than OpenSSL 3.0, or is LibreSSL. */
#define MCBOT_TLS_OLD_LIBCRYPTO 2
/* No libssl lies next to the bound libcrypto. */
#define MCBOT_TLS_NO_LIBSSL 3
/* The libssl there uses a different copy of libcrypto. */
#define MCBOT_TLS_FOREIGN_LIBSSL 4
/* The libssl there lacks a symbol this ABI needs. */
#define MCBOT_TLS_INCOMPLETE_LIBSSL 5

/* The longest host name (RFC 1035), and the longest trust-root path. */
#define MCBOT_TLS_MAX_HOST_BYTES 253
#define MCBOT_TLS_MAX_PATH_BYTES 1023
/* The largest timeout or deadline accepted, in milliseconds. */
#define MCBOT_TLS_MAX_WAIT_MS 600000u

/*
 * Binds libssl on first use and reports the outcome: MCBOT_TLS_READY, or one of
 * the reasons above. Repeated calls reuse the first answer. Nothing else in the
 * process depends on it, so a machine without libssl loses only the login.
 */
int32_t mcbot_tls_refusal(void);

/*
 * Connects to `host`:`port`, performs a TLS 1.2 or 1.3 handshake and verifies
 * the peer. Returns a positive handle, or a negative code.
 *
 * `host` is a DNS name: letters, digits, '-' and '.', with no empty label and
 * no trailing dot. An IP address is refused. The same name is sent as SNI and
 * compared with the certificate's subjectAltName; the subject's common name is
 * never consulted.
 *
 * `ca_file` names a PEM file whose certificates replace the platform's trust
 * roots for this connection. When it is empty the first of these that exists is
 * used, and it is the only one used:
 *   the bound OpenSSL's own default file, then
 *   /etc/ssl/certs/ca-certificates.crt   Debian, Ubuntu, Alpine, Arch
 *   /etc/pki/tls/certs/ca-bundle.crt     Fedora, RHEL
 *   /etc/ssl/ca-bundle.pem               openSUSE
 *   /etc/ssl/cert.pem                    macOS, Alpine
 * The roots are loaded before the name is even resolved, so without any the
 * answer is MCBOT_TLS_NO_TRUST_ROOTS and no packet is sent.
 *
 * `setup_ms` bounds resolving, connecting and the handshake together, and
 * `total_ms` bounds the whole life of the connection, counted from this call.
 */
int64_t mcbot_tls_open(const uint8_t *host, uint64_t host_len, uint32_t port, const uint8_t *ca_file,
                       uint64_t ca_file_len, uint64_t setup_ms, uint64_t total_ms);

/*
 * Sends all of `bytes`, or fails. After a failure how much of it arrived is
 * unknown and the connection can only be closed.
 */
int32_t mcbot_tls_write(int64_t handle, const uint8_t *bytes, uint64_t len, uint64_t timeout_ms);

/*
 * Reads what is there, at least one byte and at most `capacity`, waiting up to
 * `timeout_ms` for it. Returns the count, 0 when the peer ended the stream
 * properly, or a negative code. A connection that was simply cut answers
 * MCBOT_TLS_CLOSED, so a truncated stream never looks like a finished one.
 */
int64_t mcbot_tls_read(int64_t handle, uint8_t *out, uint64_t capacity, uint64_t timeout_ms);

/*
 * Ends the connection and frees it, exactly once. A handle has one owner: using
 * one from two threads at once is not supported.
 */
int32_t mcbot_tls_close(int64_t handle);

#endif /* MCBOT_TLS_H */

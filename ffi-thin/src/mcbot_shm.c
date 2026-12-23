/*
 * mcbot_shm: the whole implementation of ffi-thin/include/mcbot_shm.h.
 *
 * Only POSIX symbols are used (shm_open, shm_unlink, ftruncate, fstat, mmap,
 * munmap, close, clock_gettime, nanosleep) and the handle table is static, so
 * this file allocates nothing and cannot leak. Every access to shared state
 * goes through the C11 atomics documented in the header.
 *
 * Trust model, since the segment is shared with another process:
 *   - the capacities, payload offsets and segment size are validated once at
 *     create()/open() and then cached in the per-process handle. The hot path
 *     never reads them from shared memory again, so a peer rewriting the
 *     header cannot make a slot index run past the end of the ring.
 *   - the head and tail counters are untrusted input on every access: a pair
 *     that is inconsistent (head < tail, or more words in flight than the
 *     cached capacity) is refused with MCBOT_SHM_CORRUPT instead of being
 *     turned into an index, so a corrupted counter can neither wrap the
 *     arithmetic nor divide by zero.
 *   - the magic word is the only field checked atomically on every access; it
 *     is what create() publishes last, so a peer that maps the segment too
 *     early sees 0 and is told MCBOT_SHM_NOT_PUBLISHED rather than garbage.
 */

#if defined(__linux__)
#define _POSIX_C_SOURCE 200809L
#endif

#include "mcbot_shm.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* Handles live in this fixed table; a handle is an index into it, never a
 * pointer, so nothing about this process's memory layout crosses a process. */
#define MCBOT_SHM_MAX_CHANNELS 32
/* macOS limits shared-memory names to 31 bytes including the leading slash. */
#define MCBOT_SHM_NAME_BYTES 32
/* Counters and payloads start on 64-byte lines. */
#define MCBOT_SHM_LINE_BYTES 64

#define MCBOT_SHM_ALIGN_UP(value, align_) \
    ((((uint64_t)(value) + ((uint64_t)(align_) - 1u)) / (uint64_t)(align_)) * (uint64_t)(align_))

/* The worst case segment is exactly MCBOT_SHM_MAX_SEGMENT_BYTES: header plus
 * two full rings, with the act ring aligned to a 64-byte line. */
_Static_assert(MCBOT_SHM_ALIGN_UP((uint64_t)MCBOT_SHM_HEADER_BYTES +
                                      (uint64_t)MCBOT_SHM_MAX_SLOTS * (uint64_t)sizeof(uint64_t),
                                  (uint64_t)MCBOT_SHM_LINE_BYTES) +
                       (uint64_t)MCBOT_SHM_MAX_SLOTS * (uint64_t)sizeof(uint64_t) ==
                   (uint64_t)MCBOT_SHM_MAX_SEGMENT_BYTES,
               "MCBOT_SHM_MAX_SEGMENT_BYTES must be the geometry of two full rings");

struct mcbot_shm_handle {
    int32_t live;
    int32_t owner;        /* 1 when this handle created the segment */
    int32_t obs_producer; /* 1 for the creator, 0 for the peer */
    int32_t fd;
    uint64_t token;
    uint64_t segment_bytes;
    uint64_t obs_slots; /* cached at create/open, never re-read */
    uint64_t act_slots; /* cached at create/open, never re-read */
    uint64_t obs_offset;
    uint64_t act_offset;
    void *base;
};

/* One ring as this handle sees it: the two counters it may touch, the payload
 * it may address and whether it produces or consumes them. */
struct mcbot_shm_ring {
    _Atomic uint64_t *head;
    _Atomic uint64_t *tail;
    uint8_t *payload;
    uint64_t capacity;
    int32_t producer;
};

static struct mcbot_shm_handle mcbot_channels[MCBOT_SHM_MAX_CHANNELS];
static uint64_t mcbot_live_channels;
static int32_t mcbot_last_error = MCBOT_SHM_OK;

/* --- geometry and names ---------------------------------------------------- */

static uint64_t align_up(uint64_t value, uint64_t align) {
    return (value + (align - 1u)) & ~(align - 1u);
}

static uint64_t act_offset_for(uint64_t obs_slots) {
    return align_up((uint64_t)MCBOT_SHM_HEADER_BYTES + obs_slots * (uint64_t)sizeof(uint64_t),
                    (uint64_t)MCBOT_SHM_LINE_BYTES);
}

static uint64_t segment_bytes_for(uint64_t obs_slots, uint64_t act_slots) {
    return act_offset_for(obs_slots) + act_slots * (uint64_t)sizeof(uint64_t);
}

/* macOS reports a shared-memory object rounded up to whole pages, Linux reports
 * the exact size, so a valid object is anywhere in [bytes, round_to_page(bytes)]. */
static uint64_t round_to_page(uint64_t bytes) {
    long page = sysconf(_SC_PAGESIZE);
    return page > 0 ? align_up(bytes, (uint64_t)page) : bytes;
}

/* The name depends on the token only, so the creator and the peer compute the
 * same object name without exchanging a pid or a file path. */
static int32_t name_for(uint64_t token, char *out, size_t capacity) {
    int written = snprintf(out, capacity, "/mcb2_%016llx", (unsigned long long)token);
    if (written <= 0 || (size_t)written >= capacity) {
        return MCBOT_SHM_BAD_ARGUMENT;
    }
    return MCBOT_SHM_OK;
}

uint64_t mcbot_shm_process_token(uint32_t salt) {
    return ((uint64_t)(uint32_t)getpid() << 32) | (uint64_t)salt;
}

/* Reads the creator pid of the named segment. 0 means "cannot tell": the object
 * is missing, not sized yet, or the creator has not recorded itself. */
static uint32_t owner_of(const char *name) {
    int fd = shm_open(name, O_RDWR, 0);
    if (fd < 0) {
        return 0u;
    }
    uint32_t owner = 0u;
    struct stat info;
    if (fstat(fd, &info) == 0 && info.st_size >= (off_t)MCBOT_SHM_HEADER_BYTES) {
        void *base = mmap(NULL, (size_t)MCBOT_SHM_HEADER_BYTES, PROT_READ, MAP_SHARED, fd, 0);
        if (base != MAP_FAILED) {
            owner = ((const struct mcbot_shm_channel *)base)->owner_pid;
            (void)munmap(base, (size_t)MCBOT_SHM_HEADER_BYTES);
        }
    }
    (void)close(fd);
    return owner;
}

/* Only a segment whose recorded creator no longer exists is safe to replace.
 * "Cannot tell" counts as in use: a creator that died before recording its pid
 * leaves a name that mcbot_shm_unlink() clears explicitly. */
static int32_t abandoned(const char *name) {
    uint32_t owner = owner_of(name);
    return owner != 0u && kill((pid_t)owner, 0) != 0 && errno == ESRCH;
}

/* --- handle table ---------------------------------------------------------- */

static void reset_handle(struct mcbot_shm_handle *handle) {
    handle->live = 0;
    handle->owner = 0;
    handle->obs_producer = 0;
    handle->fd = -1;
    handle->token = 0u;
    handle->segment_bytes = 0u;
    handle->obs_slots = 0u;
    handle->act_slots = 0u;
    handle->obs_offset = 0u;
    handle->act_offset = 0u;
    handle->base = NULL;
}

static struct mcbot_shm_handle *handle_of(int64_t channel) {
    if (channel <= 0) {
        return NULL;
    }
    uint64_t index = (uint64_t)channel;
    if (index > (uint64_t)MCBOT_SHM_MAX_CHANNELS) {
        return NULL;
    }
    struct mcbot_shm_handle *handle = &mcbot_channels[index - 1u];
    return handle->live ? handle : NULL;
}

/* Takes a free slot and returns its handle; the caller installs the mapping. */
static int64_t claim_handle(void) {
    for (uint64_t i = 0u; i < (uint64_t)MCBOT_SHM_MAX_CHANNELS; i += 1u) {
        if (!mcbot_channels[i].live) {
            reset_handle(&mcbot_channels[i]);
            mcbot_channels[i].live = 1;
            mcbot_live_channels += 1u;
            return (int64_t)(i + 1u);
        }
    }
    return 0;
}

static struct mcbot_shm_handle *release_handle(int64_t channel) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return NULL;
    }
    if (mcbot_live_channels > 0u) {
        mcbot_live_channels -= 1u;
    }
    return handle;
}

/* --- mapping helpers ------------------------------------------------------- */

static struct mcbot_shm_channel *channel_of(const struct mcbot_shm_handle *handle) {
    return (struct mcbot_shm_channel *)handle->base;
}

/* The magic word is what create() publishes last, with a release store, so an
 * acquire load of it is enough to know the header belongs to this build. */
static int32_t published(struct mcbot_shm_handle *handle) {
    struct mcbot_shm_channel *channel = channel_of(handle);
    uint32_t magic = atomic_load_explicit(&channel->magic, memory_order_acquire);
    if (magic == (uint32_t)MCBOT_SHM_MAGIC) {
        return MCBOT_SHM_OK;
    }
    return magic == 0u ? MCBOT_SHM_NOT_PUBLISHED : MCBOT_SHM_BAD_MAGIC;
}

/* Resolves a ring out of the cached geometry. No shared field is read here. */
static int32_t ring_of(const struct mcbot_shm_handle *handle, int32_t ring, struct mcbot_shm_ring *out) {
    struct mcbot_shm_channel *channel = channel_of(handle);
    if (ring == MCBOT_SHM_RING_OBS) {
        out->head = &channel->obs_head.value;
        out->tail = &channel->obs_tail.value;
        out->payload = (uint8_t *)handle->base + handle->obs_offset;
        out->capacity = handle->obs_slots;
        out->producer = handle->obs_producer;
    } else if (ring == MCBOT_SHM_RING_ACT) {
        out->head = &channel->act_head.value;
        out->tail = &channel->act_tail.value;
        out->payload = (uint8_t *)handle->base + handle->act_offset;
        out->capacity = handle->act_slots;
        out->producer = handle->obs_producer == 0;
    } else {
        return MCBOT_SHM_BAD_ARGUMENT;
    }
    /* Unreachable after create/open validation; kept so the modulo below can
     * never divide by zero even if the table were corrupted from inside. */
    if (out->capacity == 0u) {
        return MCBOT_SHM_BAD_SIZE;
    }
    return MCBOT_SHM_OK;
}

static uint8_t *slot_address(const struct mcbot_shm_ring *ring, uint64_t index) {
    uint64_t offset = (index % ring->capacity) * (uint64_t)sizeof(uint64_t);
    return ring->payload + offset;
}

/* --- counter views --------------------------------------------------------- */

/* Producer view: own head (relaxed) and the peer's tail (acquire). */
static int32_t producer_used(const struct mcbot_shm_ring *ring, uint64_t *head_out, uint64_t *used_out) {
    uint64_t head = atomic_load_explicit(ring->head, memory_order_relaxed);
    uint64_t tail = atomic_load_explicit(ring->tail, memory_order_acquire);
    if (tail > head) {
        return MCBOT_SHM_CORRUPT;
    }
    uint64_t used = head - tail;
    if (used > ring->capacity) {
        return MCBOT_SHM_CORRUPT;
    }
    *head_out = head;
    *used_out = used;
    return MCBOT_SHM_OK;
}

/* Consumer view: the peer's head (acquire) and own tail (relaxed). */
static int32_t consumer_pending(const struct mcbot_shm_ring *ring, uint64_t *tail_out, uint64_t *pending_out) {
    uint64_t head = atomic_load_explicit(ring->head, memory_order_acquire);
    uint64_t tail = atomic_load_explicit(ring->tail, memory_order_relaxed);
    if (head < tail) {
        return MCBOT_SHM_CORRUPT;
    }
    uint64_t pending = head - tail;
    if (pending > ring->capacity) {
        return MCBOT_SHM_CORRUPT;
    }
    *tail_out = tail;
    *pending_out = pending;
    return MCBOT_SHM_OK;
}

static uint64_t monotonic_ms(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return 0u;
    }
    return (uint64_t)now.tv_sec * 1000u + (uint64_t)now.tv_nsec / 1000000u;
}

/* --- create / open / destroy ----------------------------------------------- */

uint64_t mcbot_shm_create(uint64_t token, uint64_t obs_slots, uint64_t act_slots) {
    mcbot_last_error = MCBOT_SHM_OK;
    if (obs_slots == 0u || act_slots == 0u || obs_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS ||
        act_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS) {
        mcbot_last_error = MCBOT_SHM_BAD_ARGUMENT;
        return 0u;
    }
    uint64_t bytes = segment_bytes_for(obs_slots, act_slots);
    if (bytes > (uint64_t)MCBOT_SHM_MAX_SEGMENT_BYTES) {
        mcbot_last_error = MCBOT_SHM_BAD_ARGUMENT;
        return 0u;
    }
    char name[MCBOT_SHM_NAME_BYTES];
    if (name_for(token, name, sizeof(name)) != MCBOT_SHM_OK) {
        mcbot_last_error = MCBOT_SHM_BAD_ARGUMENT;
        return 0u;
    }
    int fd = shm_open(name, O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0 && errno == EEXIST) {
        if (!abandoned(name)) {
            mcbot_last_error = MCBOT_SHM_BUSY;
            return 0u;
        }
        /* The previous creator died before it could unlink its name. */
        (void)shm_unlink(name);
        fd = shm_open(name, O_CREAT | O_EXCL | O_RDWR, 0600);
    }
    if (fd < 0) {
        mcbot_last_error = errno == EEXIST ? MCBOT_SHM_BUSY : MCBOT_SHM_IO;
        return 0u;
    }
    /* macOS sizes a shared-memory object exactly once; this is that once. */
    if (ftruncate(fd, (off_t)bytes) != 0) {
        (void)close(fd);
        (void)shm_unlink(name);
        mcbot_last_error = MCBOT_SHM_IO;
        return 0u;
    }
    void *base = mmap(NULL, (size_t)bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) {
        (void)close(fd);
        (void)shm_unlink(name);
        mcbot_last_error = MCBOT_SHM_IO;
        return 0u;
    }
    int64_t channel = claim_handle();
    if (channel == 0) {
        (void)munmap(base, (size_t)bytes);
        (void)close(fd);
        (void)shm_unlink(name);
        mcbot_last_error = MCBOT_SHM_BAD_ARGUMENT;
        return 0u;
    }
    memset(base, 0, (size_t)bytes);
    struct mcbot_shm_channel *header = (struct mcbot_shm_channel *)base;
    header->owner_pid = (uint32_t)getpid();
    header->abi_version = (uint16_t)MCBOT_SHM_ABI_VERSION;
    header->header_bytes = (uint16_t)MCBOT_SHM_HEADER_BYTES;
    header->obs_slots = (uint32_t)obs_slots;
    header->act_slots = (uint32_t)act_slots;
    header->segment_bytes = bytes;
    header->obs_offset = (uint64_t)MCBOT_SHM_HEADER_BYTES;
    header->act_offset = act_offset_for(obs_slots);
    header->flags = 0u;
    atomic_store_explicit(&header->obs_head.value, 0u, memory_order_relaxed);
    atomic_store_explicit(&header->obs_tail.value, 0u, memory_order_relaxed);
    atomic_store_explicit(&header->act_head.value, 0u, memory_order_relaxed);
    atomic_store_explicit(&header->act_tail.value, 0u, memory_order_relaxed);
    /* Publish last: a peer that maps the segment before this store reads 0 and
     * is told NOT_PUBLISHED instead of a half-written header. */
    atomic_store_explicit(&header->magic, (uint32_t)MCBOT_SHM_MAGIC, memory_order_release);

    struct mcbot_shm_handle *handle = &mcbot_channels[(uint64_t)channel - 1u];
    handle->owner = 1;
    handle->obs_producer = 1;
    handle->fd = fd;
    handle->token = token;
    handle->segment_bytes = bytes;
    handle->obs_slots = obs_slots;
    handle->act_slots = act_slots;
    handle->obs_offset = (uint64_t)MCBOT_SHM_HEADER_BYTES;
    handle->act_offset = act_offset_for(obs_slots);
    handle->base = base;
    return (uint64_t)channel;
}

uint64_t mcbot_shm_open(uint64_t token) {
    mcbot_last_error = MCBOT_SHM_OK;
    char name[MCBOT_SHM_NAME_BYTES];
    if (name_for(token, name, sizeof(name)) != MCBOT_SHM_OK) {
        mcbot_last_error = MCBOT_SHM_BAD_ARGUMENT;
        return 0u;
    }
    int fd = shm_open(name, O_RDWR, 0);
    if (fd < 0) {
        mcbot_last_error = errno == ENOENT ? MCBOT_SHM_NO_SEGMENT : MCBOT_SHM_IO;
        return 0u;
    }
    struct stat info;
    if (fstat(fd, &info) != 0) {
        (void)close(fd);
        mcbot_last_error = MCBOT_SHM_IO;
        return 0u;
    }
    uint64_t mapped_bytes = (uint64_t)info.st_size;
    if (mapped_bytes == 0u) {
        /* Between shm_open and ftruncate in the creator: retry, not an error. */
        (void)close(fd);
        mcbot_last_error = MCBOT_SHM_NOT_PUBLISHED;
        return 0u;
    }
    if (mapped_bytes < (uint64_t)MCBOT_SHM_HEADER_BYTES ||
        mapped_bytes > round_to_page((uint64_t)MCBOT_SHM_MAX_SEGMENT_BYTES)) {
        (void)close(fd);
        mcbot_last_error = MCBOT_SHM_BAD_SIZE;
        return 0u;
    }
    void *base = mmap(NULL, (size_t)mapped_bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) {
        (void)close(fd);
        mcbot_last_error = MCBOT_SHM_IO;
        return 0u;
    }
    struct mcbot_shm_channel *header = (struct mcbot_shm_channel *)base;
    /* The creator wrote every other field before its release store of magic,
     * so this acquire load orders all of the reads below after them. */
    uint32_t magic = atomic_load_explicit(&header->magic, memory_order_acquire);
    int32_t code = MCBOT_SHM_OK;
    if (magic == 0u) {
        code = MCBOT_SHM_NOT_PUBLISHED;
    } else if (magic != (uint32_t)MCBOT_SHM_MAGIC) {
        code = MCBOT_SHM_BAD_MAGIC;
    } else if (header->abi_version != (uint16_t)MCBOT_SHM_ABI_VERSION ||
               header->header_bytes != (uint16_t)MCBOT_SHM_HEADER_BYTES) {
        code = MCBOT_SHM_BAD_VERSION;
    }
    uint64_t obs_slots = header->obs_slots;
    uint64_t act_slots = header->act_slots;
    if (code == MCBOT_SHM_OK) {
        if (obs_slots == 0u || act_slots == 0u || obs_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS ||
            act_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS || header->obs_offset != (uint64_t)MCBOT_SHM_HEADER_BYTES ||
            header->act_offset != act_offset_for(obs_slots) ||
            header->segment_bytes != segment_bytes_for(obs_slots, act_slots) ||
            header->segment_bytes > mapped_bytes || mapped_bytes > round_to_page(header->segment_bytes)) {
            code = MCBOT_SHM_BAD_SIZE;
        }
    }
    if (code == MCBOT_SHM_OK) {
        uint64_t head = atomic_load_explicit(&header->obs_head.value, memory_order_acquire);
        uint64_t tail = atomic_load_explicit(&header->obs_tail.value, memory_order_acquire);
        if (head < tail || head - tail > obs_slots) {
            code = MCBOT_SHM_CORRUPT;
        }
        head = atomic_load_explicit(&header->act_head.value, memory_order_acquire);
        tail = atomic_load_explicit(&header->act_tail.value, memory_order_acquire);
        if (code == MCBOT_SHM_OK && (head < tail || head - tail > act_slots)) {
            code = MCBOT_SHM_CORRUPT;
        }
    }
    if (code != MCBOT_SHM_OK) {
        (void)munmap(base, (size_t)mapped_bytes);
        (void)close(fd);
        mcbot_last_error = code;
        return 0u;
    }
    int64_t channel = claim_handle();
    if (channel == 0) {
        (void)munmap(base, (size_t)mapped_bytes);
        (void)close(fd);
        mcbot_last_error = MCBOT_SHM_BAD_ARGUMENT;
        return 0u;
    }
    struct mcbot_shm_handle *handle = &mcbot_channels[(uint64_t)channel - 1u];
    handle->owner = 0;
    handle->obs_producer = 0;
    handle->fd = fd;
    handle->token = token;
    handle->segment_bytes = mapped_bytes;
    handle->obs_slots = obs_slots;
    handle->act_slots = act_slots;
    handle->obs_offset = (uint64_t)MCBOT_SHM_HEADER_BYTES;
    handle->act_offset = act_offset_for(obs_slots);
    handle->base = base;
    return (uint64_t)channel;
}

int32_t mcbot_shm_destroy(int64_t channel) {
    struct mcbot_shm_handle *handle = release_handle(channel);
    if (handle == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    int32_t code = MCBOT_SHM_OK;
    if (handle->base != NULL) {
        if (munmap(handle->base, (size_t)handle->segment_bytes) != 0) {
            code = MCBOT_SHM_IO;
        }
    }
    if (handle->fd >= 0 && close(handle->fd) != 0) {
        code = MCBOT_SHM_IO;
    }
    if (handle->owner) {
        char name[MCBOT_SHM_NAME_BYTES];
        /* The name may have been unlinked and reused since; leave another
         * process's segment alone. */
        if (name_for(handle->token, name, sizeof(name)) == MCBOT_SHM_OK &&
            owner_of(name) == (uint32_t)getpid() && shm_unlink(name) != 0 && errno != ENOENT) {
            code = MCBOT_SHM_IO;
        }
    }
    reset_handle(handle);
    return code;
}

int32_t mcbot_shm_unlink(uint64_t token) {
    char name[MCBOT_SHM_NAME_BYTES];
    if (name_for(token, name, sizeof(name)) != MCBOT_SHM_OK) {
        return MCBOT_SHM_BAD_ARGUMENT;
    }
    if (shm_unlink(name) != 0) {
        return errno == ENOENT ? MCBOT_SHM_NO_SEGMENT : MCBOT_SHM_IO;
    }
    return MCBOT_SHM_OK;
}

int32_t mcbot_shm_last_error(void) {
    return mcbot_last_error;
}

/* --- data path ------------------------------------------------------------- */

int32_t mcbot_shm_push(int64_t channel, int32_t ring, uint64_t value) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    int32_t code = published(handle);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_ring view;
    code = ring_of(handle, ring, &view);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    if (!view.producer) {
        return MCBOT_SHM_WRONG_ROLE;
    }
    if (value == 0u) {
        return MCBOT_SHM_BAD_ARGUMENT; /* 0 is the empty sentinel pop() returns */
    }
    uint64_t head = 0u;
    uint64_t used = 0u;
    code = producer_used(&view, &head, &used);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    if (used == view.capacity) {
        return MCBOT_SHM_FULL;
    }
    _Atomic uint64_t *slot = (_Atomic uint64_t *)slot_address(&view, head);
    atomic_store_explicit(slot, value, memory_order_relaxed);
    /* The release store publishes the body written above; a consumer that
     * acquire-loads this head observes that body. */
    atomic_store_explicit(view.head, head + 1u, memory_order_release);
    return MCBOT_SHM_OK;
}

uint64_t mcbot_shm_reserve(int64_t channel, int32_t ring) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL || published(handle) != MCBOT_SHM_OK) {
        return 0u;
    }
    struct mcbot_shm_ring view;
    if (ring_of(handle, ring, &view) != MCBOT_SHM_OK || !view.producer) {
        return 0u;
    }
    uint64_t head = 0u;
    uint64_t used = 0u;
    if (producer_used(&view, &head, &used) != MCBOT_SHM_OK || used == view.capacity) {
        return 0u;
    }
    return (uint64_t)(uintptr_t)slot_address(&view, head);
}

int32_t mcbot_shm_commit(int64_t channel, int32_t ring) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    int32_t code = published(handle);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_ring view;
    code = ring_of(handle, ring, &view);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    if (!view.producer) {
        return MCBOT_SHM_WRONG_ROLE;
    }
    uint64_t head = 0u;
    uint64_t used = 0u;
    code = producer_used(&view, &head, &used);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    atomic_store_explicit(view.head, head + 1u, memory_order_release);
    return MCBOT_SHM_OK;
}

uint64_t mcbot_shm_next(int64_t channel, int32_t ring) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL || published(handle) != MCBOT_SHM_OK) {
        return 0u;
    }
    struct mcbot_shm_ring view;
    if (ring_of(handle, ring, &view) != MCBOT_SHM_OK || view.producer) {
        return 0u;
    }
    uint64_t tail = 0u;
    uint64_t pending = 0u;
    if (consumer_pending(&view, &tail, &pending) != MCBOT_SHM_OK || pending == 0u) {
        return 0u;
    }
    return (uint64_t)(uintptr_t)slot_address(&view, tail);
}

int32_t mcbot_shm_consume(int64_t channel, int32_t ring) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    int32_t code = published(handle);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_ring view;
    code = ring_of(handle, ring, &view);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    if (view.producer) {
        return MCBOT_SHM_WRONG_ROLE;
    }
    uint64_t tail = 0u;
    uint64_t pending = 0u;
    code = consumer_pending(&view, &tail, &pending);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    if (pending == 0u) {
        return MCBOT_SHM_EMPTY;
    }
    atomic_store_explicit(view.tail, tail + 1u, memory_order_release);
    return MCBOT_SHM_OK;
}

uint64_t mcbot_shm_pop(int64_t channel, int32_t ring) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL || published(handle) != MCBOT_SHM_OK) {
        return 0u;
    }
    struct mcbot_shm_ring view;
    if (ring_of(handle, ring, &view) != MCBOT_SHM_OK || view.producer) {
        return 0u;
    }
    uint64_t tail = 0u;
    uint64_t pending = 0u;
    if (consumer_pending(&view, &tail, &pending) != MCBOT_SHM_OK || pending == 0u) {
        return 0u;
    }
    _Atomic uint64_t *slot = (_Atomic uint64_t *)slot_address(&view, tail);
    uint64_t word = atomic_load_explicit(slot, memory_order_relaxed);
    atomic_store_explicit(view.tail, tail + 1u, memory_order_release);
    return word;
}

int32_t mcbot_shm_ready(int64_t channel, int32_t ring) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    int32_t code = published(handle);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_ring view;
    code = ring_of(handle, ring, &view);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    if (view.producer) {
        return MCBOT_SHM_WRONG_ROLE;
    }
    uint64_t tail = 0u;
    uint64_t pending = 0u;
    code = consumer_pending(&view, &tail, &pending);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    return pending > 0u ? 1 : 0;
}

int32_t mcbot_shm_wait(int64_t channel, int32_t ring, int32_t what, uint64_t timeout_ms) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    if (what != MCBOT_SHM_WAIT_READY && what != MCBOT_SHM_WAIT_SPACE) {
        return MCBOT_SHM_BAD_ARGUMENT;
    }
    int32_t code = published(handle);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_ring view;
    code = ring_of(handle, ring, &view);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    int32_t wants_ready = what == MCBOT_SHM_WAIT_READY;
    if (view.producer == (wants_ready != 0)) {
        return MCBOT_SHM_WRONG_ROLE;
    }
    uint64_t started = monotonic_ms();
    uint64_t spins = 0u;
    /* If the monotonic clock were unavailable the elapsed time would read as 0
     * forever, so the sleep count is a second, independent bound: 5 sleeps of
     * 200 us per millisecond of timeout. */
    uint64_t sleeps = 0u;
    uint64_t sleep_budget = timeout_ms * 5u;
    for (;;) {
        uint64_t counter = 0u;
        uint64_t outstanding = 0u;
        if (wants_ready) {
            code = consumer_pending(&view, &counter, &outstanding);
        } else {
            code = producer_used(&view, &counter, &outstanding);
        }
        if (code != MCBOT_SHM_OK) {
            return code;
        }
        int32_t satisfied = wants_ready ? outstanding > 0u : outstanding < view.capacity;
        if (satisfied) {
            return 1;
        }
        uint64_t elapsed = monotonic_ms() - started;
        if (elapsed >= timeout_ms || sleeps >= sleep_budget) {
            return 0;
        }
        /* The peer is usually microseconds away, so poll briefly before paying
         * for a timer: a 200 us sleep per word would dominate a 100k run. */
        if (spins < 1024u) {
            spins += 1u;
            continue;
        }
        sleeps += 1u;
        struct timespec pause;
        pause.tv_sec = 0;
        pause.tv_nsec = 200000L; /* 200 us: a bounded, cheap poll */
        (void)nanosleep(&pause, NULL);
    }
}

/* --- introspection --------------------------------------------------------- */

uint64_t mcbot_shm_capacity(int64_t channel, int32_t ring) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return 0u;
    }
    struct mcbot_shm_ring view;
    if (ring_of(handle, ring, &view) != MCBOT_SHM_OK) {
        return 0u;
    }
    return view.capacity;
}

uint64_t mcbot_shm_live_channels(void) {
    return mcbot_live_channels;
}

int32_t mcbot_shm_status(int64_t channel) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    if (handle == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    return published(handle);
}

uint64_t mcbot_shm_base_address(int64_t channel) {
    struct mcbot_shm_handle *handle = handle_of(channel);
    return handle == NULL ? 0u : (uint64_t)(uintptr_t)handle->base;
}

uint32_t mcbot_shm_magic(void) {
    return (uint32_t)MCBOT_SHM_MAGIC;
}

uint32_t mcbot_shm_channel_abi_version(void) {
    return (uint32_t)MCBOT_SHM_ABI_VERSION;
}

uint64_t mcbot_shm_header_bytes(void) {
    return (uint64_t)MCBOT_SHM_HEADER_BYTES;
}

uint64_t mcbot_shm_channel_size(void) {
    return (uint64_t)sizeof(struct mcbot_shm_channel);
}

int64_t mcbot_shm_offset(int32_t field) {
    switch (field) {
        case MCBOT_SHM_FIELD_MAGIC:
            return (int64_t)offsetof(struct mcbot_shm_channel, magic);
        case MCBOT_SHM_FIELD_ABI_VERSION:
            return (int64_t)offsetof(struct mcbot_shm_channel, abi_version);
        case MCBOT_SHM_FIELD_HEADER_BYTES:
            return (int64_t)offsetof(struct mcbot_shm_channel, header_bytes);
        case MCBOT_SHM_FIELD_OBS_SLOTS:
            return (int64_t)offsetof(struct mcbot_shm_channel, obs_slots);
        case MCBOT_SHM_FIELD_ACT_SLOTS:
            return (int64_t)offsetof(struct mcbot_shm_channel, act_slots);
        case MCBOT_SHM_FIELD_SEGMENT_BYTES:
            return (int64_t)offsetof(struct mcbot_shm_channel, segment_bytes);
        case MCBOT_SHM_FIELD_OBS_OFFSET:
            return (int64_t)offsetof(struct mcbot_shm_channel, obs_offset);
        case MCBOT_SHM_FIELD_ACT_OFFSET:
            return (int64_t)offsetof(struct mcbot_shm_channel, act_offset);
        case MCBOT_SHM_FIELD_FLAGS:
            return (int64_t)offsetof(struct mcbot_shm_channel, flags);
        case MCBOT_SHM_FIELD_OBS_HEAD:
            return (int64_t)offsetof(struct mcbot_shm_channel, obs_head);
        case MCBOT_SHM_FIELD_OBS_TAIL:
            return (int64_t)offsetof(struct mcbot_shm_channel, obs_tail);
        case MCBOT_SHM_FIELD_ACT_HEAD:
            return (int64_t)offsetof(struct mcbot_shm_channel, act_head);
        case MCBOT_SHM_FIELD_ACT_TAIL:
            return (int64_t)offsetof(struct mcbot_shm_channel, act_tail);
        default:
            return -1;
    }
}

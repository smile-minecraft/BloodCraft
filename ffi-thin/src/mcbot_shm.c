/*
 * mcbot_shm: the versioned shared-memory channel described in mcbot_shm.h.
 *
 * This file holds the layout, the two SPSC rings, the sequence-locked control
 * block, and the OS calls behind them. It knows nothing about packets,
 * sessions, goals or gameplay: every decision about what a frame means
 * belongs to the Blood side (or, for the policy, to the Python peer).
 */

/* The Makefile compiles this file with -std=c11, which on glibc hides
 * shm_open, clock_gettime, nanosleep, ftruncate and kill unless a POSIX
 * feature-test macro is defined. 200809L covers all of them and macOS exposes
 * the same symbols with or without it. */
#ifndef _POSIX_C_SOURCE
#define _POSIX_C_SOURCE 200809L
#endif

#include "mcbot.h"
#include "mcbot_shm.h"

#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

/* Handles are slots 1..MCBOT_SHM_MAX_HANDLES in this process's table. */
#define MCBOT_SHM_MAX_HANDLES 32

enum {
    MCBOT_SHM_SLOT_FREE = 0,
    MCBOT_SHM_SLOT_LIVE = 1,
    MCBOT_SHM_SLOT_CLOSING = 2
};

/* create() retries when another process wins the name while we are claiming
 * a stale segment; it never loops without a limit. */
#define MCBOT_SHM_CREATE_TRIES 8

/* A sequence-lock reader retries at most this many times before giving up. */
#define MCBOT_SHM_SEQLOCK_TRIES 4096u

/* wait() sleeps between samples, backing off up to the cap. */
#define MCBOT_SHM_POLL_US 200u
#define MCBOT_SHM_POLL_MAX_US 20000u

struct mcbot_shm_ring {
    _Atomic uint64_t *head;
    _Atomic uint64_t *tail;
    uint8_t *payload;
    uint64_t capacity;
    uint64_t slot_bytes;
    uint32_t words;
    int32_t producer; /* 1 when this handle is the ring's producer */
};

struct mcbot_shm_handle {
    int32_t live;
    int32_t creator;
    int32_t fd;
    uint64_t token;
    uint64_t segment_bytes;
    uint8_t *base;
    struct mcbot_shm_channel *header;
    struct mcbot_shm_ring obs;
    struct mcbot_shm_ring act;
    int32_t reserving;       /* ring with a reserved slot, or -1 */
    uint64_t reserved_index; /* absolute slot index of that reservation */
    int32_t control_open;    /* a control-block update is open */
};

struct mcbot_shm_slot {
    _Alignas(64) pthread_mutex_t mu;
    pthread_cond_t cv;
    int32_t state;
    uint32_t active;
    _Atomic int32_t closing;
    struct mcbot_shm_handle handle;
};

static pthread_once_t g_slots_once = PTHREAD_ONCE_INIT;
static struct mcbot_shm_slot g_slots[MCBOT_SHM_MAX_HANDLES];
static _Thread_local int32_t g_last_error = MCBOT_SHM_OK;

static void mcbot_shm_init_slots(void) {
    for (int32_t i = 0; i < MCBOT_SHM_MAX_HANDLES; i += 1) {
        (void)pthread_mutex_init(&g_slots[i].mu, NULL);
        (void)pthread_cond_init(&g_slots[i].cv, NULL);
    }
}

static void mcbot_shm_ensure_init(void) {
    (void)pthread_once(&g_slots_once, mcbot_shm_init_slots);
}

static int32_t fail(int32_t code) {
    g_last_error = code;
    return code;
}

int32_t mcbot_shm_last_error(void) {
    return g_last_error;
}

/* ---- small helpers -------------------------------------------------------- */

/* Only a positive int32 pid may be handed to kill(): kill(-n, 0) addresses a
 * process group and kill(0, 0) our own. Anything else in the shared header is
 * a corrupted or hostile value and must stay un-signalled. */
static int32_t mcbot_shm_pid_is_valid(uint32_t pid) {
    return pid != 0u && pid <= (uint32_t)INT32_MAX;
}

/* A pid whose process may still run counts as alive; only ESRCH proves a
 * process is gone. EPERM means it exists and belongs to someone else. */
static int32_t mcbot_shm_pid_alive(uint32_t pid) {
    if (!mcbot_shm_pid_is_valid(pid)) {
        return 1;
    }
    if (kill((pid_t)pid, 0) == 0) {
        return 1;
    }
    return errno != ESRCH;
}

uint64_t mcbot_shm_monotonic_ms(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return 0u;
    }
    return (uint64_t)now.tv_sec * 1000u + (uint64_t)(now.tv_nsec / 1000000L);
}

static void mcbot_shm_sleep_us(uint64_t micros) {
    struct timespec nap;
    nap.tv_sec = (time_t)(micros / 1000000u);
    nap.tv_nsec = (long)((micros % 1000000u) * 1000u);
    (void)nanosleep(&nap, NULL);
}

static uint64_t mcbot_shm_align_up(uint64_t value, uint64_t alignment) {
    return (value + alignment - 1u) / alignment * alignment;
}

static int32_t mcbot_shm_frame_bytes(int32_t ring) {
    switch (ring) {
    case MCBOT_SHM_RING_OBS:
        return (int32_t)sizeof(struct mcbot_shm_observation);
    case MCBOT_SHM_RING_ACT:
        return (int32_t)sizeof(struct mcbot_shm_action);
    default:
        return 0;
    }
}

/* The name is derived from the token alone so both processes compute it
 * without sharing a pid. 22 bytes plus the NUL fits macOS's 31-byte limit. */
static int32_t mcbot_shm_name(uint64_t token, char *out, size_t cap) {
    int written = snprintf(out, cap, "/mcb2_%016llx", (unsigned long long)token);
    if (written < 0 || (size_t)written >= cap) {
        return fail(MCBOT_SHM_BAD_ARGUMENT);
    }
    return MCBOT_SHM_OK;
}

/* Geometry is a pure function of the two slot counts: obs payload at the end
 * of the fixed header, act payload 64-byte aligned after the obs payload. */
static void mcbot_shm_geometry(uint64_t obs_slots, uint64_t act_slots, uint64_t *obs_offset, uint64_t *act_offset,
                               uint64_t *segment_bytes) {
    uint64_t obs = (uint64_t)MCBOT_SHM_HEADER_BYTES;
    uint64_t act = mcbot_shm_align_up(obs + obs_slots * (uint64_t)sizeof(struct mcbot_shm_observation), 64u);
    *obs_offset = obs;
    *act_offset = act;
    *segment_bytes = act + act_slots * (uint64_t)sizeof(struct mcbot_shm_action);
}

/* ---- handles -------------------------------------------------------------- */

/* Acquires the slot's per-handle mutex and verifies it is LIVE.
 * Returns the locked slot, or NULL (unlocked) if the channel is invalid or closing. */
static struct mcbot_shm_slot *mcbot_shm_lock_live(int64_t channel) {
    mcbot_shm_ensure_init();
    if (channel < 1 || channel > MCBOT_SHM_MAX_HANDLES) {
        return NULL;
    }
    struct mcbot_shm_slot *slot = &g_slots[channel - 1];
    (void)pthread_mutex_lock(&slot->mu);
    if (slot->state != MCBOT_SHM_SLOT_LIVE) {
        (void)pthread_mutex_unlock(&slot->mu);
        return NULL;
    }
    return slot;
}

static struct mcbot_shm_ring *mcbot_shm_ring_of(struct mcbot_shm_handle *handle, int32_t ring) {
    switch (ring) {
    case MCBOT_SHM_RING_OBS:
        return &handle->obs;
    case MCBOT_SHM_RING_ACT:
        return &handle->act;
    default:
        return NULL;
    }
}

/* Every access re-checks the published magic: an unpublished or rewritten
 * header is refused instead of trusted. */
static int32_t mcbot_shm_published(const struct mcbot_shm_handle *handle) {
    uint32_t magic = atomic_load_explicit(&handle->header->magic, memory_order_acquire);
    if (magic == 0u) {
        return fail(MCBOT_SHM_NOT_PUBLISHED);
    }
    if (magic != MCBOT_SHM_MAGIC) {
        return fail(MCBOT_SHM_BAD_MAGIC);
    }
    return MCBOT_SHM_OK;
}

/* The largest object any platform reports for one segment: the geometry cap
 * rounded up to a whole page, which is as far as macOS rounds an object. An
 * object above that cannot hold a legal geometry, so every path that reads a
 * size from fstat() refuses it. */
static uint64_t mcbot_shm_object_limit(void) {
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0) {
        return (uint64_t)MCBOT_SHM_MAX_SEGMENT_BYTES;
    }
    return mcbot_shm_align_up((uint64_t)MCBOT_SHM_MAX_SEGMENT_BYTES, (uint64_t)page);
}

/* macOS reports a POSIX shm object rounded up to whole pages, so the object may
 * be larger than the geometry, but only by less than one page. */
static int32_t mcbot_shm_object_holds(uint64_t object_bytes, uint64_t segment_bytes) {
    long page = sysconf(_SC_PAGESIZE);
    if (page <= 0 || object_bytes < segment_bytes) {
        return 0;
    }
    uint64_t rounded = (segment_bytes + (uint64_t)page - 1u) / (uint64_t)page * (uint64_t)page;
    return object_bytes <= rounded;
}

/* What validation proved about the header: the slot counts and offsets that
 * fit the mapped object. init_ring() takes every capacity and payload address
 * from here, never from a second read of the shared header. */
struct mcbot_shm_layout {
    uint64_t obs_slots;
    uint64_t act_slots;
    uint64_t obs_offset;
    uint64_t act_offset;
    uint64_t segment_bytes;
};

/* Validates a mapped header against this build and against the cached size.
 * On MCBOT_SHM_OK the verified geometry is copied to out (when it is not
 * NULL), so the caller caches exactly the values it checked. */
static int32_t mcbot_shm_validate(const struct mcbot_shm_handle *handle, struct mcbot_shm_layout *out) {
    const struct mcbot_shm_channel *header = handle->header;
    uint32_t magic = atomic_load_explicit(&header->magic, memory_order_acquire);
    if (magic == 0u) {
        return fail(MCBOT_SHM_NOT_PUBLISHED);
    }
    if (magic != MCBOT_SHM_MAGIC) {
        return fail(MCBOT_SHM_BAD_MAGIC);
    }
    if (header->abi_version != (uint16_t)MCBOT_SHM_ABI_VERSION ||
        header->header_bytes != (uint16_t)MCBOT_SHM_HEADER_BYTES) {
        return fail(MCBOT_SHM_BAD_VERSION);
    }
    uint64_t obs_slots = (uint64_t)header->obs_slots;
    uint64_t act_slots = (uint64_t)header->act_slots;
    if (obs_slots == 0u || obs_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS || act_slots == 0u ||
        act_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS) {
        return fail(MCBOT_SHM_BAD_SIZE);
    }
    uint64_t obs_offset = 0u;
    uint64_t act_offset = 0u;
    uint64_t segment_bytes = 0u;
    mcbot_shm_geometry(obs_slots, act_slots, &obs_offset, &act_offset, &segment_bytes);
    if (header->obs_offset != obs_offset || header->act_offset != act_offset ||
        header->segment_bytes != segment_bytes || !mcbot_shm_object_holds(handle->segment_bytes, segment_bytes)) {
        return fail(MCBOT_SHM_BAD_SIZE);
    }
    uint64_t obs_bytes = obs_slots * (uint64_t)sizeof(struct mcbot_shm_observation);
    uint64_t act_bytes = act_slots * (uint64_t)sizeof(struct mcbot_shm_action);
    if (segment_bytes != act_offset + act_bytes || act_offset < obs_offset + obs_bytes) {
        return fail(MCBOT_SHM_BAD_SIZE);
    }
    /* The geometry above was read without the writer's cooperation, so the
     * publish marker is loaded again after those reads: a header rewritten
     * underneath this check is refused instead of being cached. */
    if (atomic_load_explicit(&header->magic, memory_order_acquire) != MCBOT_SHM_MAGIC) {
        return fail(MCBOT_SHM_BAD_MAGIC);
    }
    if (out != NULL) {
        out->obs_slots = obs_slots;
        out->act_slots = act_slots;
        out->obs_offset = obs_offset;
        out->act_offset = act_offset;
        out->segment_bytes = segment_bytes;
    }
    return MCBOT_SHM_OK;
}

/* Builds one ring from the geometry the caller already verified. The capacity
 * and the payload address come from that local copy, so nothing the header
 * says after validation can move the ring out of the mapping. */
static int32_t mcbot_shm_init_ring(struct mcbot_shm_handle *handle, struct mcbot_shm_ring *ring, int32_t which,
                                   int32_t producer, const struct mcbot_shm_layout *layout) {
    uint64_t frame = (uint64_t)mcbot_shm_frame_bytes(which);
    if (frame == 0u) {
        return MCBOT_SHM_BAD_ARGUMENT;
    }
    if (layout->segment_bytes > handle->segment_bytes) {
        return MCBOT_SHM_BAD_SIZE;
    }
    ring->slot_bytes = frame;
    ring->words = (uint32_t)(frame / 8u);
    ring->producer = producer;
    if (which == MCBOT_SHM_RING_OBS) {
        ring->head = &handle->header->obs_head.value;
        ring->tail = &handle->header->obs_tail.value;
        ring->capacity = layout->obs_slots;
        ring->payload = handle->base + layout->obs_offset;
    } else {
        ring->head = &handle->header->act_head.value;
        ring->tail = &handle->header->act_tail.value;
        ring->capacity = layout->act_slots;
        ring->payload = handle->base + layout->act_offset;
    }
    return MCBOT_SHM_OK;
}

static int32_t mcbot_shm_attach(struct mcbot_shm_handle *handle, int32_t fd, int32_t creator, uint8_t *base,
                                uint64_t segment_bytes, const struct mcbot_shm_layout *layout) {
    handle->base = base;
    handle->header = (struct mcbot_shm_channel *)(void *)base;
    handle->fd = fd;
    handle->creator = creator;
    handle->segment_bytes = segment_bytes;
    handle->reserving = -1;
    handle->control_open = 0;
    handle->reserved_index = 0u;
    int32_t code = mcbot_shm_init_ring(handle, &handle->obs, MCBOT_SHM_RING_OBS, creator, layout);
    if (code == MCBOT_SHM_OK) {
        code = mcbot_shm_init_ring(handle, &handle->act, MCBOT_SHM_RING_ACT, !creator, layout);
    }
    if (code != MCBOT_SHM_OK) {
        return fail(code);
    }
    return MCBOT_SHM_OK;
}

static int64_t mcbot_shm_install(struct mcbot_shm_handle *handle, uint64_t token) {
    mcbot_shm_ensure_init();
    for (int32_t i = 0; i < MCBOT_SHM_MAX_HANDLES; i += 1) {
        struct mcbot_shm_slot *slot = &g_slots[i];
        (void)pthread_mutex_lock(&slot->mu);
        if (slot->state == MCBOT_SHM_SLOT_FREE) {
            slot->handle = *handle;
            slot->handle.live = 1;
            slot->handle.token = token;
            slot->active = 0u;
            atomic_store_explicit(&slot->closing, 0, memory_order_relaxed);
            slot->state = MCBOT_SHM_SLOT_LIVE;
            (void)pthread_mutex_unlock(&slot->mu);
            return (int64_t)i + 1;
        }
        (void)pthread_mutex_unlock(&slot->mu);
    }
    return 0;
}

/* ---- ownership ------------------------------------------------------------ */

uint64_t mcbot_shm_process_token(uint32_t salt) {
    return ((uint64_t)(uint32_t)getpid() << 32) | (uint64_t)salt;
}

/* Maps the header of whatever object the name resolves to right now, after the
 * size checks every owner probe needs: an absent name, an object shorter than a
 * header or one past the platform cap is not a segment anyone may act on.
 * `writable` asks for the mapping the claim's compare-exchange writes through.
 * Returns 1 and fills fd/base, or 0 when the name cannot be inspected. */
static int32_t mcbot_shm_map_header(const char *name, int32_t writable, int32_t *out_fd, void **out_base) {
    int fd = shm_open(name, O_RDWR, 0);
    if (fd < 0) {
        return 0;
    }
    struct stat info;
    if (fstat(fd, &info) != 0 || info.st_size < (off_t)MCBOT_SHM_HEADER_BYTES ||
        (uint64_t)info.st_size > mcbot_shm_object_limit()) {
        (void)close(fd);
        return 0;
    }
    void *base = mmap(NULL, (size_t)MCBOT_SHM_HEADER_BYTES, writable ? (PROT_READ | PROT_WRITE) : PROT_READ,
                      MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) {
        (void)close(fd);
        return 0;
    }
    *out_fd = fd;
    *out_base = base;
    return 1;
}

static void mcbot_shm_unmap_header(int32_t fd, void *base) {
    (void)munmap(base, (size_t)MCBOT_SHM_HEADER_BYTES);
    (void)close(fd);
}

/*
 * Claims a segment whose creator is provably gone, so create() may unlink it
 * and build a fresh one. The claim is one atomic compare-and-exchange of
 * owner_pid from the dead pid to this process's pid: exactly one creator can
 * win it, and any other creator sees a live owner (the claimer) or, after the
 * unlink, a name that is absent or owned by the winner.
 *
 * The marker is a real pid on purpose rather than 0. It is what makes the
 * claim an ownership record a third creator has to respect, it makes the
 * marker an identity for the object that was claimed (see
 * mcbot_shm_claim_holds), and it keeps the name reclaimable: a claimer that
 * dies between the claim and the unlink leaves the dead pid of the claimer
 * behind, which the next creator claims in turn, instead of the unknown 0 that
 * no creator may touch.
 */
static int32_t mcbot_shm_claim_dead(const char *name) {
    int32_t fd = -1;
    void *base = NULL;
    if (!mcbot_shm_map_header(name, 1, &fd, &base)) {
        return 0;
    }
    struct mcbot_shm_channel *header = (struct mcbot_shm_channel *)base;
    uint32_t owner = atomic_load_explicit(&header->owner_pid, memory_order_acquire);
    int32_t claimed = 0;
    if (mcbot_shm_pid_is_valid(owner) && !mcbot_shm_pid_alive(owner)) {
        uint32_t expected = owner;
        if (atomic_compare_exchange_strong_explicit(&header->owner_pid, &expected, (uint32_t)getpid(),
                                                    memory_order_acq_rel, memory_order_acquire)) {
            claimed = 1;
        }
    }
    mcbot_shm_unmap_header(fd, base);
    return claimed;
}

/* True when the name still resolves to the object that carries this process's
 * claim marker. The claim is a compare-exchange in a mapped header while the
 * unlink is a name operation, so the two are not one step: reading the name
 * again is what keeps the unlink from removing a successor. A segment any
 * creator published under the same name after the claim records its own pid
 * there and is left alone. */
static int32_t mcbot_shm_claim_holds(const char *name) {
    int32_t fd = -1;
    void *base = NULL;
    if (!mcbot_shm_map_header(name, 0, &fd, &base)) {
        return 0;
    }
    const struct mcbot_shm_channel *header = (const struct mcbot_shm_channel *)base;
    uint32_t owner = atomic_load_explicit(&header->owner_pid, memory_order_acquire);
    mcbot_shm_unmap_header(fd, base);
    return owner == (uint32_t)getpid();
}

/* The recorded creator pid of a named segment, or 0 when the object is absent,
 * too small to hold a header, or records something that is not a valid pid. */
static uint32_t mcbot_shm_owner_of(const char *name) {
    int32_t fd = -1;
    void *base = NULL;
    if (!mcbot_shm_map_header(name, 0, &fd, &base)) {
        return 0u;
    }
    const struct mcbot_shm_channel *header = (const struct mcbot_shm_channel *)base;
    uint32_t owner = atomic_load_explicit(&header->owner_pid, memory_order_acquire);
    mcbot_shm_unmap_header(fd, base);
    return mcbot_shm_pid_is_valid(owner) ? owner : 0u;
}

/* ---- lifecycle ------------------------------------------------------------ */

/* Rolls back a half-built segment: the name is ours (we created it), so losing
 * it too is the only clean failure. */
static void mcbot_shm_discard(const char *name, int32_t fd, void *base, uint64_t bytes) {
    if (base != NULL) {
        (void)munmap(base, (size_t)bytes);
    }
    if (fd >= 0) {
        (void)close(fd);
    }
    (void)shm_unlink(name);
}

uint64_t mcbot_shm_create(uint64_t token, uint64_t obs_slots, uint64_t act_slots) {
    g_last_error = MCBOT_SHM_OK;
    if (obs_slots == 0u || obs_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS || act_slots == 0u ||
        act_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS) {
        (void)fail(MCBOT_SHM_BAD_ARGUMENT);
        return 0u;
    }
    uint64_t obs_offset = 0u;
    uint64_t act_offset = 0u;
    uint64_t segment_bytes = 0u;
    mcbot_shm_geometry(obs_slots, act_slots, &obs_offset, &act_offset, &segment_bytes);
    if (segment_bytes > (uint64_t)MCBOT_SHM_MAX_SEGMENT_BYTES) {
        (void)fail(MCBOT_SHM_BAD_SIZE);
        return 0u;
    }
    char name[64];
    if (mcbot_shm_name(token, name, sizeof name) != MCBOT_SHM_OK) {
        return 0u;
    }
    int32_t fd = -1;
    for (int32_t attempt = 0; attempt < MCBOT_SHM_CREATE_TRIES; attempt += 1) {
        fd = shm_open(name, O_CREAT | O_EXCL | O_RDWR, 0600);
        if (fd >= 0) {
            break;
        }
        if (errno != EEXIST) {
            (void)fail(MCBOT_SHM_IO);
            return 0u;
        }
        /* The name exists. Reclaim it only when its creator is provably gone
         * and we win the atomic claim on owner_pid; otherwise this name is
         * busy and we leave it exactly as it is. */
        if (!mcbot_shm_claim_dead(name)) {
            (void)fail(MCBOT_SHM_BUSY);
            return 0u;
        }
        /* The claim was taken on the object mapped above, but the unlink runs
         * against the name, which is not the same thing: only a name that
         * still answers with our claim marker is the object we are entitled
         * to remove. A successor published under the same name in the
         * meantime is left where it is and the retry below meets a live
         * owner, which is MCBOT_SHM_BUSY and not a second creator. */
        if (!mcbot_shm_claim_holds(name)) {
            continue;
        }
        if (shm_unlink(name) != 0 && errno != ENOENT) {
            (void)fail(MCBOT_SHM_IO);
            return 0u;
        }
    }
    if (fd < 0) {
        (void)fail(MCBOT_SHM_BUSY);
        return 0u;
    }
    if (ftruncate(fd, (off_t)segment_bytes) != 0) {
        mcbot_shm_discard(name, fd, NULL, 0u);
        (void)fail(MCBOT_SHM_IO);
        return 0u;
    }
    void *base = mmap(NULL, (size_t)segment_bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) {
        mcbot_shm_discard(name, fd, NULL, 0u);
        (void)fail(MCBOT_SHM_IO);
        return 0u;
    }
    memset(base, 0, (size_t)MCBOT_SHM_HEADER_BYTES);
    struct mcbot_shm_channel *header = (struct mcbot_shm_channel *)base;
    header->abi_version = (uint16_t)MCBOT_SHM_ABI_VERSION;
    header->header_bytes = (uint16_t)MCBOT_SHM_HEADER_BYTES;
    header->obs_slots = (uint32_t)obs_slots;
    header->act_slots = (uint32_t)act_slots;
    header->segment_bytes = segment_bytes;
    header->obs_offset = obs_offset;
    header->act_offset = act_offset;
    header->flags = 0u;
    atomic_store_explicit(&header->owner_pid, (uint32_t)getpid(), memory_order_relaxed);
    /* Published last: a peer that acquire-loads the magic also sees the
     * geometry, the owner and the zeroed counters above. */
    atomic_store_explicit(&header->magic, MCBOT_SHM_MAGIC, memory_order_release);
    /* The geometry this call just computed is the geometry the rings use; the
     * header is never read back for capacities or offsets. */
    struct mcbot_shm_layout layout;
    memset(&layout, 0, sizeof layout);
    layout.obs_slots = obs_slots;
    layout.act_slots = act_slots;
    layout.obs_offset = obs_offset;
    layout.act_offset = act_offset;
    layout.segment_bytes = segment_bytes;
    struct mcbot_shm_handle handle;
    memset(&handle, 0, sizeof handle);
    if (mcbot_shm_attach(&handle, fd, 1, (uint8_t *)base, segment_bytes, &layout) != MCBOT_SHM_OK) {
        mcbot_shm_discard(name, fd, base, segment_bytes);
        return 0u;
    }
    int64_t channel = mcbot_shm_install(&handle, token);
    if (channel == 0) {
        mcbot_shm_discard(name, fd, base, segment_bytes);
        (void)fail(MCBOT_SHM_FULL);
        return 0u;
    }
    return (uint64_t)channel;
}

uint64_t mcbot_shm_open(uint64_t token) {
    g_last_error = MCBOT_SHM_OK;
    char name[64];
    if (mcbot_shm_name(token, name, sizeof name) != MCBOT_SHM_OK) {
        return 0u;
    }
    int32_t fd = shm_open(name, O_RDWR, 0);
    if (fd < 0) {
        (void)fail(errno == ENOENT ? MCBOT_SHM_NO_SEGMENT : MCBOT_SHM_IO);
        return 0u;
    }
    struct stat info;
    if (fstat(fd, &info) != 0) {
        (void)close(fd);
        (void)fail(MCBOT_SHM_IO);
        return 0u;
    }
    if (info.st_size == 0) {
        (void)close(fd);
        (void)fail(MCBOT_SHM_NOT_PUBLISHED);
        return 0u;
    }
    if (info.st_size < (off_t)MCBOT_SHM_HEADER_BYTES || (uint64_t)info.st_size > mcbot_shm_object_limit()) {
        (void)close(fd);
        (void)fail(MCBOT_SHM_BAD_SIZE);
        return 0u;
    }
    uint64_t segment_bytes = (uint64_t)info.st_size;
    void *base = mmap(NULL, (size_t)segment_bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) {
        (void)close(fd);
        (void)fail(MCBOT_SHM_IO);
        return 0u;
    }
    struct mcbot_shm_handle handle;
    memset(&handle, 0, sizeof handle);
    handle.base = (uint8_t *)base;
    handle.header = (struct mcbot_shm_channel *)base;
    handle.segment_bytes = segment_bytes;
    struct mcbot_shm_layout layout;
    memset(&layout, 0, sizeof layout);
    if (mcbot_shm_validate(&handle, &layout) != MCBOT_SHM_OK) {
        (void)munmap(base, (size_t)segment_bytes);
        (void)close(fd);
        return 0u;
    }
    if (mcbot_shm_attach(&handle, fd, 0, (uint8_t *)base, segment_bytes, &layout) != MCBOT_SHM_OK) {
        (void)munmap(base, (size_t)segment_bytes);
        (void)close(fd);
        return 0u;
    }
    int64_t channel = mcbot_shm_install(&handle, token);
    if (channel == 0) {
        (void)munmap(base, (size_t)segment_bytes);
        (void)close(fd);
        (void)fail(MCBOT_SHM_FULL);
        return 0u;
    }
    return (uint64_t)channel;
}

int32_t mcbot_shm_destroy(int64_t channel) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    /* Transition to CLOSING under the slot mutex so no new operations or
     * concurrent destroy() calls can enter, and wait until any in-flight
     * mcbot_shm_wait() drops its active reference before munmap(). */
    slot->state = MCBOT_SHM_SLOT_CLOSING;
    atomic_store_explicit(&slot->closing, 1, memory_order_release);
    while (slot->active > 0u) {
        (void)pthread_cond_wait(&slot->cv, &slot->mu);
    }
    int32_t creator = slot->handle.creator;
    uint64_t token = slot->handle.token;
    uint8_t *base = slot->handle.base;
    uint64_t segment_bytes = slot->handle.segment_bytes;
    int32_t fd = slot->handle.fd;
    (void)pthread_mutex_unlock(&slot->mu);

    int32_t code = MCBOT_SHM_OK;
    if (creator) {
        char name[64];
        if (mcbot_shm_name(token, name, sizeof name) == MCBOT_SHM_OK) {
            /* Unlink only a segment that still records us as its owner, so a
             * stale handle can never remove a successor's segment. */
            if (mcbot_shm_owner_of(name) == (uint32_t)getpid()) {
                if (shm_unlink(name) != 0 && errno != ENOENT) {
                    code = fail(MCBOT_SHM_IO);
                }
            }
        }
    }
    (void)munmap(base, (size_t)segment_bytes);
    (void)close(fd);

    (void)pthread_mutex_lock(&slot->mu);
    memset(&slot->handle, 0, sizeof slot->handle);
    atomic_store_explicit(&slot->closing, 0, memory_order_relaxed);
    slot->state = MCBOT_SHM_SLOT_FREE;
    (void)pthread_mutex_unlock(&slot->mu);
    return code;
}

int32_t mcbot_shm_unlink(uint64_t token) {
    char name[64];
    if (mcbot_shm_name(token, name, sizeof name) != MCBOT_SHM_OK) {
        return g_last_error;
    }
    if (shm_unlink(name) != 0) {
        return fail(errno == ENOENT ? MCBOT_SHM_NO_SEGMENT : MCBOT_SHM_IO);
    }
    return MCBOT_SHM_OK;
}

/* ---- ring access ---------------------------------------------------------- */

/* Payload address of absolute slot index, wrapped by the ring capacity. The
 * capacity and slot size were validated or fixed before the handle went live,
 * so this cannot leave the mapping. */
static _Atomic uint64_t *mcbot_shm_slot(const struct mcbot_shm_ring *ring, uint64_t index) {
    uint64_t offset = (index % ring->capacity) * ring->slot_bytes;
    return (_Atomic uint64_t *)(void *)(ring->payload + offset);
}

/* Locks the slot and validates the header and ring selection.
 * On MCBOT_SHM_OK, (*out_slot)->mu remains locked and the caller must unlock it. */
static int32_t mcbot_shm_ring_for(int64_t channel, int32_t ring, struct mcbot_shm_slot **out_slot,
                                  struct mcbot_shm_ring **out_ring) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    int32_t ok = mcbot_shm_published(&slot->handle);
    if (ok != MCBOT_SHM_OK) {
        (void)pthread_mutex_unlock(&slot->mu);
        return ok;
    }
    struct mcbot_shm_ring *selected = mcbot_shm_ring_of(&slot->handle, ring);
    if (selected == NULL || selected->capacity == 0u) {
        (void)pthread_mutex_unlock(&slot->mu);
        return fail(MCBOT_SHM_BAD_ARGUMENT);
    }
    *out_slot = slot;
    *out_ring = selected;
    return MCBOT_SHM_OK;
}

int32_t mcbot_shm_produce_reserve(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    int32_t code = mcbot_shm_ring_for(channel, ring, &slot, &selected);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = MCBOT_SHM_OK;
    if (!selected->producer) {
        result = fail(MCBOT_SHM_WRONG_ROLE);
    } else if (handle->reserving >= 0) {
        result = fail(MCBOT_SHM_BAD_ARGUMENT);
    } else {
        uint64_t head = atomic_load_explicit(selected->head, memory_order_acquire);
        uint64_t tail = atomic_load_explicit(selected->tail, memory_order_acquire);
        if (head < tail) {
            result = fail(MCBOT_SHM_CORRUPT);
        } else if (head - tail >= selected->capacity) {
            result = fail(MCBOT_SHM_FULL);
        } else {
            handle->reserving = ring;
            handle->reserved_index = head;
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

uint64_t mcbot_shm_produce_address(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    if (mcbot_shm_ring_for(channel, ring, &slot, &selected) != MCBOT_SHM_OK) {
        return 0u;
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    uint64_t address = 0u;
    if (selected->producer && handle->reserving == ring) {
        address = (uint64_t)(uintptr_t)mcbot_shm_slot(selected, handle->reserved_index);
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return address;
}

int32_t mcbot_shm_produce_put(int64_t channel, int32_t ring, uint32_t word, uint64_t value) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    int32_t code = mcbot_shm_ring_for(channel, ring, &slot, &selected);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = MCBOT_SHM_OK;
    if (!selected->producer || handle->reserving != ring || word >= selected->words) {
        result = fail(MCBOT_SHM_BAD_ARGUMENT);
    } else {
        _Atomic uint64_t *frame = mcbot_shm_slot(selected, handle->reserved_index);
        atomic_store_explicit(&frame[word], value, memory_order_relaxed);
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_produce_commit(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    int32_t code = mcbot_shm_ring_for(channel, ring, &slot, &selected);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = MCBOT_SHM_OK;
    if (!selected->producer || handle->reserving != ring) {
        result = fail(MCBOT_SHM_BAD_ARGUMENT);
    } else {
        /* Release store: every relaxed word store of the slot happens before a
         * consumer's acquire load of this head can see the new value. */
        atomic_store_explicit(selected->head, handle->reserved_index + 1u, memory_order_release);
        handle->reserving = -1;
        handle->reserved_index = 0u;
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_produce_abort(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    int32_t code = mcbot_shm_ring_for(channel, ring, &slot, &selected);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = MCBOT_SHM_OK;
    if (!selected->producer || handle->reserving != ring) {
        result = fail(MCBOT_SHM_BAD_ARGUMENT);
    } else {
        handle->reserving = -1;
        handle->reserved_index = 0u;
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_consume_ready(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    int32_t code = mcbot_shm_ring_for(channel, ring, &slot, &selected);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    int32_t result;
    if (selected->producer) {
        result = fail(MCBOT_SHM_WRONG_ROLE);
    } else {
        uint64_t head = atomic_load_explicit(selected->head, memory_order_acquire);
        uint64_t tail = atomic_load_explicit(selected->tail, memory_order_acquire);
        if (head < tail) {
            result = fail(MCBOT_SHM_CORRUPT);
        } else {
            result = head > tail ? 1 : 0;
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

uint64_t mcbot_shm_consume_address(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    if (mcbot_shm_ring_for(channel, ring, &slot, &selected) != MCBOT_SHM_OK) {
        return 0u;
    }
    uint64_t address = 0u;
    if (selected->producer) {
        (void)fail(MCBOT_SHM_WRONG_ROLE);
    } else {
        uint64_t head = atomic_load_explicit(selected->head, memory_order_acquire);
        uint64_t tail = atomic_load_explicit(selected->tail, memory_order_acquire);
        if (head > tail) {
            address = (uint64_t)(uintptr_t)mcbot_shm_slot(selected, tail);
        } else if (head < tail) {
            (void)fail(MCBOT_SHM_CORRUPT);
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return address;
}

uint64_t mcbot_shm_consume_get(int64_t channel, int32_t ring, uint32_t word) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    if (mcbot_shm_ring_for(channel, ring, &slot, &selected) != MCBOT_SHM_OK) {
        return 0u;
    }
    uint64_t value = 0u;
    if (selected->producer) {
        (void)fail(MCBOT_SHM_WRONG_ROLE);
    } else if (word < selected->words) {
        uint64_t head = atomic_load_explicit(selected->head, memory_order_acquire);
        uint64_t tail = atomic_load_explicit(selected->tail, memory_order_acquire);
        if (head > tail) {
            _Atomic uint64_t *frame = mcbot_shm_slot(selected, tail);
            value = atomic_load_explicit(&frame[word], memory_order_relaxed);
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return value;
}

int32_t mcbot_shm_consume_release(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    int32_t code = mcbot_shm_ring_for(channel, ring, &slot, &selected);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    int32_t result = MCBOT_SHM_OK;
    if (selected->producer) {
        result = fail(MCBOT_SHM_WRONG_ROLE);
    } else {
        uint64_t head = atomic_load_explicit(selected->head, memory_order_acquire);
        uint64_t tail = atomic_load_explicit(selected->tail, memory_order_acquire);
        if (head < tail) {
            result = fail(MCBOT_SHM_CORRUPT);
        } else if (head == tail) {
            result = fail(MCBOT_SHM_EMPTY);
        } else {
            /* Release store: the next slot this frees for the producer cannot be
             * reused before our reads of it are complete. */
            atomic_store_explicit(selected->tail, tail + 1u, memory_order_release);
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_wait(int64_t channel, int32_t ring, int32_t what, uint64_t timeout_ms) {
    struct mcbot_shm_slot *slot = NULL;
    struct mcbot_shm_ring *selected = NULL;
    int32_t code = mcbot_shm_ring_for(channel, ring, &slot, &selected);
    if (code != MCBOT_SHM_OK) {
        return code;
    }
    if (what != MCBOT_SHM_WAIT_READY && what != MCBOT_SHM_WAIT_SPACE) {
        (void)pthread_mutex_unlock(&slot->mu);
        return fail(MCBOT_SHM_BAD_ARGUMENT);
    }
    if (what == MCBOT_SHM_WAIT_READY && selected->producer) {
        (void)pthread_mutex_unlock(&slot->mu);
        return fail(MCBOT_SHM_WRONG_ROLE);
    }
    if (what == MCBOT_SHM_WAIT_SPACE && !selected->producer) {
        (void)pthread_mutex_unlock(&slot->mu);
        return fail(MCBOT_SHM_WRONG_ROLE);
    }
    /* Pin the mapping across the sleep loop via active refcount, then release
     * slot->mu so other calls and concurrent destroy() are never blocked. */
    struct mcbot_shm_ring ring_copy = *selected;
    slot->active += 1u;
    (void)pthread_mutex_unlock(&slot->mu);

    uint64_t started = mcbot_shm_monotonic_ms();
    uint64_t delay = MCBOT_SHM_POLL_US;
    int32_t result = 0;
    for (;;) {
        if (atomic_load_explicit(&slot->closing, memory_order_acquire) != 0) {
            result = fail(MCBOT_SHM_BAD_HANDLE);
            break;
        }
        uint64_t head = atomic_load_explicit(ring_copy.head, memory_order_acquire);
        uint64_t tail = atomic_load_explicit(ring_copy.tail, memory_order_acquire);
        if (head < tail) {
            result = fail(MCBOT_SHM_CORRUPT);
            break;
        }
        uint64_t pending = head - tail;
        if (what == MCBOT_SHM_WAIT_READY ? pending > 0u : pending < ring_copy.capacity) {
            result = 1;
            break;
        }
        if (mcbot_shm_monotonic_ms() - started >= timeout_ms) {
            result = 0;
            break;
        }
        mcbot_shm_sleep_us(delay);
        if (delay < (uint64_t)MCBOT_SHM_POLL_MAX_US) {
            delay *= 2u;
        }
    }

    (void)pthread_mutex_lock(&slot->mu);
    slot->active -= 1u;
    if (slot->active == 0u && slot->state == MCBOT_SHM_SLOT_CLOSING) {
        (void)pthread_cond_broadcast(&slot->cv);
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_status(int64_t channel) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    int32_t result = mcbot_shm_validate(&slot->handle, NULL);
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

uint64_t mcbot_shm_live_channels(void) {
    mcbot_shm_ensure_init();
    uint64_t live = 0u;
    for (int32_t i = 0; i < MCBOT_SHM_MAX_HANDLES; i += 1) {
        (void)pthread_mutex_lock(&g_slots[i].mu);
        if (g_slots[i].state == MCBOT_SHM_SLOT_LIVE) {
            live += 1u;
        }
        (void)pthread_mutex_unlock(&g_slots[i].mu);
    }
    return live;
}

uint64_t mcbot_shm_capacity(int64_t channel, int32_t ring) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return 0u;
    }
    struct mcbot_shm_ring *selected = mcbot_shm_ring_of(&slot->handle, ring);
    uint64_t cap = selected != NULL ? selected->capacity : 0u;
    (void)pthread_mutex_unlock(&slot->mu);
    return cap;
}

uint64_t mcbot_shm_base_address(int64_t channel) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return 0u;
    }
    uint64_t addr = (uint64_t)(uintptr_t)slot->handle.base;
    (void)pthread_mutex_unlock(&slot->mu);
    return addr;
}

/* ---- the sequence-locked control block ------------------------------------ */

static _Atomic uint64_t *mcbot_shm_control_field(struct mcbot_shm_control *control, uint32_t field) {
    switch (field) {
    case MCBOT_SHM_CONTROL_HEARTBEAT:
        return &control->heartbeat;
    case MCBOT_SHM_CONTROL_HEARTBEAT_MS:
        return &control->heartbeat_ms;
    case MCBOT_SHM_CONTROL_POLICY_SEQ:
        return &control->policy_seq;
    case MCBOT_SHM_CONTROL_POLICY_MS:
        return &control->policy_ms;
    case MCBOT_SHM_CONTROL_POLICY_COUNT:
        return &control->policy_count;
    case MCBOT_SHM_CONTROL_DEFAULT_COUNT:
        return &control->default_count;
    case MCBOT_SHM_CONTROL_STALE_COUNT:
        return &control->stale_count;
    default:
        return NULL;
    }
}

/* The sequence becomes odd before any field store, and a release fence keeps
 * those stores after it, so no reader can see a half-written control block as
 * even. A sequence left odd by a writer that died is stepped past. */
static void mcbot_shm_sequence_open(struct mcbot_shm_control *control) {
    uint64_t sequence = atomic_load_explicit(&control->seq, memory_order_relaxed);
    if ((sequence & 1u) != 0u) {
        sequence += 1u;
    }
    atomic_store_explicit(&control->seq, sequence + 1u, memory_order_relaxed);
    atomic_thread_fence(memory_order_release);
}

static void mcbot_shm_sequence_close(struct mcbot_shm_control *control) {
    uint64_t sequence = atomic_load_explicit(&control->seq, memory_order_relaxed);
    atomic_store_explicit(&control->seq, (sequence | 1u) + 1u, memory_order_release);
}

int32_t mcbot_shm_control_begin(int64_t channel) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = mcbot_shm_published(handle);
    if (result == MCBOT_SHM_OK) {
        if (!handle->creator) {
            result = fail(MCBOT_SHM_WRONG_ROLE);
        } else if (handle->control_open) {
            result = fail(MCBOT_SHM_BAD_ARGUMENT);
        } else {
            mcbot_shm_sequence_open(&handle->header->control);
            handle->control_open = 1;
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_control_put(int64_t channel, uint32_t field, uint64_t value) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = mcbot_shm_published(handle);
    if (result == MCBOT_SHM_OK) {
        if (!handle->creator || !handle->control_open) {
            result = fail(MCBOT_SHM_BAD_ARGUMENT);
        } else {
            _Atomic uint64_t *target = mcbot_shm_control_field(&handle->header->control, field);
            if (target == NULL) {
                result = fail(MCBOT_SHM_BAD_ARGUMENT);
            } else {
                atomic_store_explicit(target, value, memory_order_relaxed);
            }
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_control_commit(int64_t channel) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = mcbot_shm_published(handle);
    if (result == MCBOT_SHM_OK) {
        if (!handle->creator || !handle->control_open) {
            result = fail(MCBOT_SHM_BAD_ARGUMENT);
        } else {
            mcbot_shm_sequence_close(&handle->header->control);
            handle->control_open = 0;
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

int32_t mcbot_shm_heartbeat(int64_t channel, uint64_t tick) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = mcbot_shm_published(handle);
    if (result == MCBOT_SHM_OK) {
        if (!handle->creator) {
            result = fail(MCBOT_SHM_WRONG_ROLE);
        } else if (handle->control_open) {
            result = fail(MCBOT_SHM_BAD_ARGUMENT);
        } else {
            struct mcbot_shm_control *control = &handle->header->control;
            mcbot_shm_sequence_open(control);
            atomic_store_explicit(&control->heartbeat, tick, memory_order_relaxed);
            atomic_store_explicit(&control->heartbeat_ms, mcbot_shm_monotonic_ms(), memory_order_relaxed);
            mcbot_shm_sequence_close(control);
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

uint64_t mcbot_shm_control_get(int64_t channel, uint32_t field) {
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return 0u;
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    uint64_t out_value = 0u;
    if (mcbot_shm_published(handle) == MCBOT_SHM_OK) {
        struct mcbot_shm_control *control = &handle->header->control;
        _Atomic uint64_t *target = mcbot_shm_control_field(control, field);
        if (target != NULL) {
            for (uint32_t attempt = 0; attempt < MCBOT_SHM_SEQLOCK_TRIES; attempt += 1) {
                uint64_t first = atomic_load_explicit(&control->seq, memory_order_acquire);
                if ((first & 1u) != 0u) {
                    continue;
                }
                uint64_t value = atomic_load_explicit(target, memory_order_relaxed);
                atomic_thread_fence(memory_order_acquire);
                uint64_t second = atomic_load_explicit(&control->seq, memory_order_relaxed);
                if (first == second) {
                    out_value = value;
                    break;
                }
            }
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return out_value;
}

int32_t mcbot_shm_control_snapshot(int64_t channel, uint64_t *out) {
    if (out == NULL) {
        return fail(MCBOT_SHM_BAD_ARGUMENT);
    }
    struct mcbot_shm_slot *slot = mcbot_shm_lock_live(channel);
    if (slot == NULL) {
        return fail(MCBOT_SHM_BAD_HANDLE);
    }
    struct mcbot_shm_handle *handle = &slot->handle;
    int32_t result = mcbot_shm_published(handle);
    if (result == MCBOT_SHM_OK) {
        struct mcbot_shm_control *control = &handle->header->control;
        result = fail(MCBOT_SHM_CORRUPT);
        for (uint32_t attempt = 0; attempt < MCBOT_SHM_SEQLOCK_TRIES; attempt += 1) {
            uint64_t first = atomic_load_explicit(&control->seq, memory_order_acquire);
            if ((first & 1u) != 0u) {
                continue;
            }
            uint64_t snapshot[MCBOT_SHM_CONTROL_WORDS];
            snapshot[MCBOT_SHM_CONTROL_SEQ] = first;
            snapshot[MCBOT_SHM_CONTROL_HEARTBEAT] = atomic_load_explicit(&control->heartbeat, memory_order_relaxed);
            snapshot[MCBOT_SHM_CONTROL_HEARTBEAT_MS] =
                atomic_load_explicit(&control->heartbeat_ms, memory_order_relaxed);
            snapshot[MCBOT_SHM_CONTROL_POLICY_SEQ] = atomic_load_explicit(&control->policy_seq, memory_order_relaxed);
            snapshot[MCBOT_SHM_CONTROL_POLICY_MS] = atomic_load_explicit(&control->policy_ms, memory_order_relaxed);
            snapshot[MCBOT_SHM_CONTROL_POLICY_COUNT] =
                atomic_load_explicit(&control->policy_count, memory_order_relaxed);
            snapshot[MCBOT_SHM_CONTROL_DEFAULT_COUNT] =
                atomic_load_explicit(&control->default_count, memory_order_relaxed);
            snapshot[MCBOT_SHM_CONTROL_STALE_COUNT] = atomic_load_explicit(&control->stale_count, memory_order_relaxed);
            atomic_thread_fence(memory_order_acquire);
            uint64_t second = atomic_load_explicit(&control->seq, memory_order_relaxed);
            if (first == second) {
                memcpy(out, snapshot, sizeof snapshot);
                result = MCBOT_SHM_OK;
                break;
            }
        }
    }
    (void)pthread_mutex_unlock(&slot->mu);
    return result;
}

/* ---- introspection -------------------------------------------------------- */

static const int64_t g_channel_offsets[24] = {
    (int64_t)offsetof(struct mcbot_shm_channel, magic),
    (int64_t)offsetof(struct mcbot_shm_channel, abi_version),
    (int64_t)offsetof(struct mcbot_shm_channel, header_bytes),
    (int64_t)offsetof(struct mcbot_shm_channel, obs_slots),
    (int64_t)offsetof(struct mcbot_shm_channel, act_slots),
    (int64_t)offsetof(struct mcbot_shm_channel, segment_bytes),
    (int64_t)offsetof(struct mcbot_shm_channel, obs_offset),
    (int64_t)offsetof(struct mcbot_shm_channel, act_offset),
    (int64_t)offsetof(struct mcbot_shm_channel, flags),
    (int64_t)offsetof(struct mcbot_shm_channel, obs_head),
    (int64_t)offsetof(struct mcbot_shm_channel, obs_tail),
    (int64_t)offsetof(struct mcbot_shm_channel, act_head),
    (int64_t)offsetof(struct mcbot_shm_channel, act_tail),
    (int64_t)offsetof(struct mcbot_shm_channel, owner_pid),
    (int64_t)offsetof(struct mcbot_shm_channel, reserved1),
    (int64_t)offsetof(struct mcbot_shm_channel, reserved2),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, seq)),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, heartbeat)),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, heartbeat_ms)),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, policy_seq)),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, policy_ms)),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, policy_count)),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, default_count)),
    (int64_t)(offsetof(struct mcbot_shm_channel, control) + offsetof(struct mcbot_shm_control, stale_count)),
};

static const int64_t g_observation_offsets[24] = {
    (int64_t)offsetof(struct mcbot_shm_observation, seq),
    (int64_t)offsetof(struct mcbot_shm_observation, tick_ms),
    (int64_t)offsetof(struct mcbot_shm_observation, pos_x),
    (int64_t)offsetof(struct mcbot_shm_observation, pos_y),
    (int64_t)offsetof(struct mcbot_shm_observation, pos_z),
    (int64_t)offsetof(struct mcbot_shm_observation, yaw_milli),
    (int64_t)offsetof(struct mcbot_shm_observation, pitch_milli),
    (int64_t)offsetof(struct mcbot_shm_observation, vel_x),
    (int64_t)offsetof(struct mcbot_shm_observation, vel_y),
    (int64_t)offsetof(struct mcbot_shm_observation, vel_z),
    (int64_t)offsetof(struct mcbot_shm_observation, health_milli),
    (int64_t)offsetof(struct mcbot_shm_observation, hunger_milli),
    (int64_t)offsetof(struct mcbot_shm_observation, own_flags),
    (int64_t)offsetof(struct mcbot_shm_observation, dimension),
    (int64_t)offsetof(struct mcbot_shm_observation, entity_count),
    (int64_t)offsetof(struct mcbot_shm_observation, cluster_count),
    (int64_t)offsetof(struct mcbot_shm_observation, goal_dims),
    (int64_t)offsetof(struct mcbot_shm_observation, goal_hash),
    (int64_t)offsetof(struct mcbot_shm_observation, goal_embedding),
    (int64_t)offsetof(struct mcbot_shm_observation, entities),
    (int64_t)offsetof(struct mcbot_shm_observation, clusters),
    (int64_t)offsetof(struct mcbot_shm_observation, reserved),
    (int64_t)sizeof(struct mcbot_shm_entity),
    (int64_t)sizeof(struct mcbot_shm_cluster),
};

static const int64_t g_action_offsets[15] = {
    (int64_t)offsetof(struct mcbot_shm_action, seq),
    (int64_t)offsetof(struct mcbot_shm_action, tick_ms),
    (int64_t)offsetof(struct mcbot_shm_action, move_forward_milli),
    (int64_t)offsetof(struct mcbot_shm_action, move_strafe_milli),
    (int64_t)offsetof(struct mcbot_shm_action, look_yaw_milli),
    (int64_t)offsetof(struct mcbot_shm_action, look_pitch_milli),
    (int64_t)offsetof(struct mcbot_shm_action, buttons),
    (int64_t)offsetof(struct mcbot_shm_action, action_code),
    (int64_t)offsetof(struct mcbot_shm_action, flags),
    (int64_t)offsetof(struct mcbot_shm_action, hotbar_slot),
    (int64_t)offsetof(struct mcbot_shm_action, target_entity),
    (int64_t)offsetof(struct mcbot_shm_action, target_x),
    (int64_t)offsetof(struct mcbot_shm_action, target_y),
    (int64_t)offsetof(struct mcbot_shm_action, target_z),
    (int64_t)offsetof(struct mcbot_shm_action, reserved),
};

uint32_t mcbot_shm_magic(void) {
    return MCBOT_SHM_MAGIC;
}

uint32_t mcbot_shm_channel_abi_version(void) {
    return MCBOT_SHM_ABI_VERSION;
}

uint64_t mcbot_shm_header_bytes(void) {
    return (uint64_t)MCBOT_SHM_HEADER_BYTES;
}

uint64_t mcbot_shm_max_object_bytes(void) {
    return mcbot_shm_object_limit();
}

uint64_t mcbot_shm_channel_size(void) {
    return (uint64_t)sizeof(struct mcbot_shm_channel);
}

uint64_t mcbot_shm_observation_size(void) {
    return (uint64_t)sizeof(struct mcbot_shm_observation);
}

uint64_t mcbot_shm_action_size(void) {
    return (uint64_t)sizeof(struct mcbot_shm_action);
}

uint64_t mcbot_shm_observation_words(void) {
    return (uint64_t)MCBOT_SHM_OBS_WORDS;
}

uint64_t mcbot_shm_action_words(void) {
    return (uint64_t)MCBOT_SHM_ACT_WORDS;
}

uint64_t mcbot_shm_control_words(void) {
    return (uint64_t)MCBOT_SHM_CONTROL_WORDS;
}

int64_t mcbot_shm_offset(int32_t field) {
    if (field < 0 || field >= (int32_t)(sizeof g_channel_offsets / sizeof g_channel_offsets[0])) {
        return -1;
    }
    return g_channel_offsets[field];
}

int64_t mcbot_shm_observation_offset(uint32_t field) {
    if (field >= (uint32_t)(sizeof g_observation_offsets / sizeof g_observation_offsets[0])) {
        return -1;
    }
    return g_observation_offsets[field];
}

int64_t mcbot_shm_action_offset(uint32_t field) {
    if (field >= (uint32_t)(sizeof g_action_offsets / sizeof g_action_offsets[0])) {
        return -1;
    }
    return g_action_offsets[field];
}

int64_t mcbot_shm_control_offset(uint32_t field) {
    if (field >= (uint32_t)MCBOT_SHM_CONTROL_WORDS) {
        return -1;
    }
    return (int64_t)offsetof(struct mcbot_shm_channel, control) + (int64_t)field * 8;
}

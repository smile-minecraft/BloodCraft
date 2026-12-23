/*
 * See ffi-thin/include/mcbot_shm.h for the contract. Only POSIX symbols are
 * used (shm_open, shm_unlink, ftruncate, fstat, mmap, munmap, close, getpid,
 * snprintf, memset) and the handle table is static, so this file allocates
 * nothing.
 */

#if defined(__linux__)
#define _POSIX_C_SOURCE 200809L
#endif

#include "mcbot_shm.h"

#include <fcntl.h>
#include <stdio.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

#define MCBOT_SHM_MAX_RINGS 32
/* macOS limits shared-memory names to 31 bytes including the leading slash. */
#define MCBOT_SHM_NAME_BYTES 32

struct mcbot_shm_header {
    uint32_t abi_version;
    uint32_t capacity_slots;
    uint64_t head;
    uint64_t tail;
    uint64_t pushed;
    uint64_t popped;
    uint64_t empty_pops;
};

struct mcbot_shm_ring {
    int32_t live;
    int32_t fd;
    uint64_t bytes;
    void *base;
    char name[MCBOT_SHM_NAME_BYTES];
};

static struct mcbot_shm_ring mcbot_rings[MCBOT_SHM_MAX_RINGS];
static uint64_t mcbot_live_rings;

static struct mcbot_shm_ring *ring_of(uint64_t handle) {
    if (handle == 0u || handle > (uint64_t)MCBOT_SHM_MAX_RINGS) {
        return NULL;
    }
    struct mcbot_shm_ring *ring = &mcbot_rings[handle - 1u];
    if (!ring->live) {
        return NULL;
    }
    return ring;
}

static struct mcbot_shm_header *header_of(struct mcbot_shm_ring *ring) {
    return (struct mcbot_shm_header *)ring->base;
}

static uint64_t *slots_of(struct mcbot_shm_ring *ring) {
    unsigned char *base = (unsigned char *)ring->base;
    return (uint64_t *)(void *)(base + sizeof(struct mcbot_shm_header));
}

static int32_t name_of(uint64_t id, char *out, size_t capacity) {
    int written = snprintf(out, capacity, "/mcb_%lx_%llx", (unsigned long)getpid(),
                           (unsigned long long)id);
    if (written <= 0 || (size_t)written >= capacity) {
        return MCBOT_SHM_BAD_ARGUMENT;
    }
    return MCBOT_SHM_OK;
}

static int32_t claim_slot(uint64_t *out_handle) {
    for (uint64_t i = 0u; i < (uint64_t)MCBOT_SHM_MAX_RINGS; i += 1u) {
        if (!mcbot_rings[i].live) {
            *out_handle = i + 1u;
            return MCBOT_SHM_OK;
        }
    }
    return MCBOT_SHM_BAD_ARGUMENT;
}

static void reset_ring(struct mcbot_shm_ring *ring) {
    ring->live = 0;
    ring->fd = -1;
    ring->bytes = 0u;
    ring->base = NULL;
    ring->name[0] = '\0';
}

static uint64_t segment_bytes(uint64_t capacity_slots) {
    return (uint64_t)sizeof(struct mcbot_shm_header) + capacity_slots * (uint64_t)sizeof(uint64_t);
}

static int32_t map_ring(struct mcbot_shm_ring *ring, int fd, uint64_t bytes, const char *name) {
    void *base = mmap(NULL, (size_t)bytes, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (base == MAP_FAILED) {
        return MCBOT_SHM_BAD_ARGUMENT;
    }
    ring->fd = fd;
    ring->bytes = bytes;
    ring->base = base;
    ring->live = 1;
    memcpy(ring->name, name, strlen(name) + 1u);
    mcbot_live_rings += 1u;
    return MCBOT_SHM_OK;
}

uint64_t mcbot_shm_create(uint64_t id, uint64_t capacity_slots) {
    if (capacity_slots == 0u || capacity_slots > (uint64_t)MCBOT_SHM_MAX_SLOTS) {
        return 0u;
    }
    char name[MCBOT_SHM_NAME_BYTES];
    uint64_t handle = 0u;
    if (name_of(id, name, sizeof(name)) != MCBOT_SHM_OK || claim_slot(&handle) != MCBOT_SHM_OK) {
        return 0u;
    }
    /* A stale segment from a recycled pid would otherwise be reused. */
    (void)shm_unlink(name);
    int fd = shm_open(name, O_CREAT | O_EXCL | O_RDWR, 0600);
    if (fd < 0) {
        return 0u;
    }
    uint64_t bytes = segment_bytes(capacity_slots);
    struct mcbot_shm_ring *ring = &mcbot_rings[handle - 1u];
    reset_ring(ring);
    if (ftruncate(fd, (off_t)bytes) != 0 || map_ring(ring, fd, bytes, name) != MCBOT_SHM_OK) {
        (void)close(fd);
        (void)shm_unlink(name);
        return 0u;
    }
    memset(ring->base, 0, (size_t)bytes);
    struct mcbot_shm_header *header = header_of(ring);
    header->abi_version = (uint32_t)MCBOT_SHM_ABI_VERSION;
    header->capacity_slots = (uint32_t)capacity_slots;
    return handle;
}

uint64_t mcbot_shm_open(uint64_t id) {
    char name[MCBOT_SHM_NAME_BYTES];
    uint64_t handle = 0u;
    if (name_of(id, name, sizeof(name)) != MCBOT_SHM_OK || claim_slot(&handle) != MCBOT_SHM_OK) {
        return 0u;
    }
    int fd = shm_open(name, O_RDWR, 0600);
    if (fd < 0) {
        return 0u;
    }
    /* macOS shared-memory descriptors do not support read(), so the header is
     * inspected through a mapping after checking the object is large enough. */
    struct stat info;
    if (fstat(fd, &info) != 0 || info.st_size < (off_t)sizeof(struct mcbot_shm_header)) {
        (void)close(fd);
        return 0u;
    }
    void *probe = mmap(NULL, sizeof(struct mcbot_shm_header), PROT_READ, MAP_SHARED, fd, 0);
    if (probe == MAP_FAILED) {
        (void)close(fd);
        return 0u;
    }
    const struct mcbot_shm_header seen = *(const struct mcbot_shm_header *)probe;
    (void)munmap(probe, sizeof(struct mcbot_shm_header));
    uint64_t bytes = segment_bytes((uint64_t)seen.capacity_slots);
    struct mcbot_shm_ring *ring = &mcbot_rings[handle - 1u];
    reset_ring(ring);
    if (seen.abi_version != (uint32_t)MCBOT_SHM_ABI_VERSION || seen.capacity_slots == 0u ||
        seen.capacity_slots > (uint32_t)MCBOT_SHM_MAX_SLOTS || (uint64_t)info.st_size < bytes ||
        map_ring(ring, fd, bytes, name) != MCBOT_SHM_OK) {
        (void)close(fd);
        return 0u;
    }
    return handle;
}

int32_t mcbot_shm_destroy(uint64_t ring_handle) {
    struct mcbot_shm_ring *ring = ring_of(ring_handle);
    if (ring == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    (void)munmap(ring->base, (size_t)ring->bytes);
    (void)close(ring->fd);
    (void)shm_unlink(ring->name);
    reset_ring(ring);
    if (mcbot_live_rings > 0u) {
        mcbot_live_rings -= 1u;
    }
    return MCBOT_SHM_OK;
}

uint64_t mcbot_shm_capacity(uint64_t ring_handle) {
    struct mcbot_shm_ring *ring = ring_of(ring_handle);
    if (ring == NULL) {
        return 0u;
    }
    return (uint64_t)header_of(ring)->capacity_slots;
}

int32_t mcbot_shm_push_u64(uint64_t ring_handle, uint64_t value) {
    struct mcbot_shm_ring *ring = ring_of(ring_handle);
    if (ring == NULL) {
        return MCBOT_SHM_BAD_HANDLE;
    }
    struct mcbot_shm_header *header = header_of(ring);
    if (header->head - header->tail >= (uint64_t)header->capacity_slots) {
        return MCBOT_SHM_FULL;
    }
    uint64_t index = header->head % (uint64_t)header->capacity_slots;
    slots_of(ring)[index] = value;
    header->head += 1u;
    header->pushed += 1u;
    return MCBOT_SHM_OK;
}

uint64_t mcbot_shm_pop_u64(uint64_t ring_handle) {
    struct mcbot_shm_ring *ring = ring_of(ring_handle);
    if (ring == NULL) {
        return 0u;
    }
    struct mcbot_shm_header *header = header_of(ring);
    if (header->head == header->tail) {
        header->empty_pops += 1u;
        return 0u;
    }
    uint64_t index = header->tail % (uint64_t)header->capacity_slots;
    uint64_t value = slots_of(ring)[index];
    slots_of(ring)[index] = 0u;
    header->tail += 1u;
    header->popped += 1u;
    return value;
}

uint64_t mcbot_shm_pushed(uint64_t ring_handle) {
    struct mcbot_shm_ring *ring = ring_of(ring_handle);
    return ring == NULL ? 0u : header_of(ring)->pushed;
}

uint64_t mcbot_shm_popped(uint64_t ring_handle) {
    struct mcbot_shm_ring *ring = ring_of(ring_handle);
    return ring == NULL ? 0u : header_of(ring)->popped;
}

uint64_t mcbot_shm_empty_pops(uint64_t ring_handle) {
    struct mcbot_shm_ring *ring = ring_of(ring_handle);
    return ring == NULL ? 0u : header_of(ring)->empty_pops;
}

uint64_t mcbot_shm_live_rings(void) {
    return mcbot_live_rings;
}

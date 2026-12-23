#ifndef MCBOT_SHM_H
#define MCBOT_SHM_H

/*
 * mcbot_shm: a fixed-size ring of u64 words in shared memory.
 *
 * Phase 0 only proves that the toolchain can drive real OS shared memory
 * without a C-side allocator. Ordering between two live processes, wakeups
 * and the observation/action layout arrive in later phases; today a ring is
 * a single-producer/single-consumer FIFO of 8-byte words and the counters in
 * the header are plain reads.
 *
 * Backing: a POSIX shared-memory object named /mcb_<pid hex>_<id hex>
 * (shm_open + mmap(MAP_SHARED)). On Linux with glibc older than 2.34 the final
 * link also needs -lrt.
 *
 * Handles are indexes into a fixed table inside this process and never cross
 * a process boundary.
 */

#include <stdint.h>

#define MCBOT_SHM_ABI_VERSION 1

/* Largest accepted ring, in 8-byte slots (8 MiB of payload). */
#define MCBOT_SHM_MAX_SLOTS 1048576

/* Result codes shared with the Blood side. */
#define MCBOT_SHM_OK 0
#define MCBOT_SHM_FULL (-1)
#define MCBOT_SHM_EMPTY (-2)
#define MCBOT_SHM_BAD_HANDLE (-3)
#define MCBOT_SHM_BAD_ARGUMENT (-4)

/* Creates a fresh segment for (pid, id). Returns 0 on failure. */
uint64_t mcbot_shm_create(uint64_t id, uint64_t capacity_slots);

/* Maps an existing segment created by this process. Returns 0 on failure. */
uint64_t mcbot_shm_open(uint64_t id);

/* Unmaps, closes and unlinks the segment. Returns MCBOT_SHM_OK or a negative code. */
int32_t mcbot_shm_destroy(uint64_t ring);

uint64_t mcbot_shm_capacity(uint64_t ring);

/* Appends one word; MCBOT_SHM_FULL when the ring cannot hold it. */
int32_t mcbot_shm_push_u64(uint64_t ring, uint64_t value);

/* Removes one word in FIFO order, or 0 when empty (see mcbot_shm_empty_pops). */
uint64_t mcbot_shm_pop_u64(uint64_t ring);

uint64_t mcbot_shm_pushed(uint64_t ring);
uint64_t mcbot_shm_popped(uint64_t ring);
uint64_t mcbot_shm_empty_pops(uint64_t ring);
uint64_t mcbot_shm_live_rings(void);

#endif /* MCBOT_SHM_H */

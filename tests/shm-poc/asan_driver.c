/*
 * AddressSanitizer driver for ffi-thin's shared-memory channel.
 *
 * The Blood <-> Python round trip proves the protocol; this proves the memory.
 * It runs the same code under -fsanitize=address, including the tampering cases
 * that a hostile peer can reach: an out-of-bounds write past a ring, or an
 * index computed from a counter pair that does not add up, is a hard ASan
 * report here instead of a silent corruption.
 *
 * Both handles live in one process on purpose: the point is memory safety, not
 * concurrency, and one process keeps the report attributable.
 */

#include <stdint.h>
#include <stdio.h>

#include "mcbot_shm.h"

static int failures;

static void check(int condition, const char *what) {
    if (!condition) {
        printf("shm-asan: FAIL %s\n", what);
        failures += 1;
    }
}

static uint8_t *base_of(int64_t channel) {
    return (uint8_t *)(uintptr_t)mcbot_shm_base_address(channel);
}

static void poke_u32(int64_t channel, size_t offset, uint32_t value) {
    uint32_t *hole = (uint32_t *)(void *)(base_of(channel) + offset);
    *hole = value;
}

static void poke_u64(int64_t channel, size_t offset, uint64_t value) {
    uint64_t *hole = (uint64_t *)(void *)(base_of(channel) + offset);
    *hole = value;
}

static uint64_t peek_u64(uint64_t address) {
    uint64_t value = 0u;
    __builtin_memcpy(&value, (void *)(uintptr_t)address, sizeof(value));
    return value;
}

static void fill_obs(int64_t creator, uint64_t slots) {
    for (uint64_t i = 1u; i <= slots; i += 1u) {
        check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, i) == MCBOT_SHM_OK, "fill push");
    }
}

int main(void) {
    const uint64_t token = mcbot_shm_process_token(0x6D63627Au); /* a token of its own, not the round trip's */
    const uint64_t slots = 8u;

    (void)mcbot_shm_unlink(token);
    uint64_t before = mcbot_shm_live_channels();
    int64_t creator = (int64_t)mcbot_shm_create(token, slots, slots);
    int32_t create_error = mcbot_shm_last_error();
    check(creator > 0, "create");
    if (creator <= 0) {
        /* No fallback path on purpose: without a real segment there is nothing
         * to sanitise, so say so and stop. A sandbox that refuses shm_open
         * lands here instead of pretending to have run. */
        printf("shm-asan: create failed with code %d\n", (int)create_error);
        return 2;
    }
    int64_t peer = (int64_t)mcbot_shm_open(token);
    if (peer <= 0) {
        printf("shm-asan: open failed with code %d\n", (int)mcbot_shm_last_error());
        (void)mcbot_shm_destroy(creator);
        return 2;
    }
    check(mcbot_shm_live_channels() == before + 2u, "two live handles");
    check(base_of(creator) != NULL && base_of(peer) != NULL, "base addresses");

    /* --- plain path ------------------------------------------------------- */
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 42u) == MCBOT_SHM_OK, "push");
    check(mcbot_shm_ready(peer, MCBOT_SHM_RING_OBS) == 1, "ready");
    check(mcbot_shm_pop(peer, MCBOT_SHM_RING_OBS) == 42u, "pop");
    check(mcbot_shm_pop(peer, MCBOT_SHM_RING_OBS) == 0u, "pop empty");
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_ACT, 1u) == MCBOT_SHM_WRONG_ROLE, "wrong role");
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 0u) == MCBOT_SHM_BAD_ARGUMENT, "zero word");

    /* --- a zeroed capacity must not divide by zero ------------------------- */
    fill_obs(creator, slots);
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 1u) == MCBOT_SHM_FULL, "ring full");
    poke_u32(creator, offsetof(struct mcbot_shm_channel, obs_slots), 0u);
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 1u) == MCBOT_SHM_FULL, "push with a zeroed capacity");
    check(mcbot_shm_capacity(creator, MCBOT_SHM_RING_OBS) == slots, "cached capacity survives");
    for (uint64_t i = 1u; i <= slots; i += 1u) {
        check(mcbot_shm_pop(peer, MCBOT_SHM_RING_OBS) == i, "drain after a zeroed capacity");
    }

    /* --- a raised capacity must not write into the act ring ---------------- */
    uint64_t canary_address = mcbot_shm_reserve(peer, MCBOT_SHM_RING_ACT);
    check(canary_address != 0u, "reserve the canary slot");
    uint64_t canary = 0x0C0FFEE0DEADBEEFu;
    __builtin_memcpy((void *)(uintptr_t)canary_address, &canary, sizeof(canary));
    fill_obs(creator, slots);
    poke_u32(creator, offsetof(struct mcbot_shm_channel, obs_slots), 0xFFFFFFFFu);
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 1u) == MCBOT_SHM_FULL, "push with a raised capacity");
    check(peek_u64((uint64_t)mcbot_shm_reserve(peer, MCBOT_SHM_RING_ACT)) == canary, "act-ring canary intact");
    for (uint64_t i = 1u; i <= slots; i += 1u) {
        check(mcbot_shm_pop(peer, MCBOT_SHM_RING_OBS) == i, "drain after a raised capacity");
    }

    /* --- garbage counters are refused, not indexed ------------------------- */
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_head), 0u);
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_tail), 0u);
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_head), 0xFFFFFFFFFFFFFFFFu);
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 1u) == MCBOT_SHM_CORRUPT, "push with a garbage head");
    check(mcbot_shm_ready(peer, MCBOT_SHM_RING_OBS) == MCBOT_SHM_CORRUPT, "ready with a garbage head");
    check(mcbot_shm_next(peer, MCBOT_SHM_RING_OBS) == 0u, "next with a garbage head");
    check(mcbot_shm_pop(peer, MCBOT_SHM_RING_OBS) == 0u, "pop with a garbage head");

    /* head to tail gap larger than the ring, then tail ahead of head */
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_head), 100u);
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_tail), 0u);
    check(mcbot_shm_ready(peer, MCBOT_SHM_RING_OBS) == MCBOT_SHM_CORRUPT, "ready across an oversized gap");
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_head), 1u);
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_tail), 5u);
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 1u) == MCBOT_SHM_CORRUPT, "push with the tail ahead");
    check(mcbot_shm_ready(peer, MCBOT_SHM_RING_OBS) == MCBOT_SHM_CORRUPT, "ready with the tail ahead");

    /* --- a rewritten magic stops everything ------------------------------- */
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_head), 0u);
    poke_u64(creator, offsetof(struct mcbot_shm_channel, obs_tail), 0u);
    poke_u32(creator, offsetof(struct mcbot_shm_channel, magic), 0xDEADBEEFu);
    check(mcbot_shm_push(creator, MCBOT_SHM_RING_OBS, 1u) == MCBOT_SHM_BAD_MAGIC, "push after a rewritten magic");
    check(mcbot_shm_status(creator) == MCBOT_SHM_BAD_MAGIC, "status after a rewritten magic");
    int64_t refused = (int64_t)mcbot_shm_open(token);
    check(refused == 0 && mcbot_shm_last_error() == MCBOT_SHM_BAD_MAGIC, "open after a rewritten magic");

    /* --- close, and the segment must be gone ------------------------------ */
    poke_u32(creator, offsetof(struct mcbot_shm_channel, magic), (uint32_t)MCBOT_SHM_MAGIC);
    check(mcbot_shm_destroy(peer) == MCBOT_SHM_OK, "destroy peer");
    check(mcbot_shm_destroy(creator) == MCBOT_SHM_OK, "destroy creator");
    check(mcbot_shm_live_channels() == before, "handles released");
    int64_t gone = (int64_t)mcbot_shm_open(token);
    check(gone == 0 && mcbot_shm_last_error() == MCBOT_SHM_NO_SEGMENT, "segment unlinked");
    check(mcbot_shm_destroy(creator) == MCBOT_SHM_BAD_HANDLE, "destroy twice");

    if (failures != 0) {
        printf("shm-asan: %d check(s) failed\n", failures);
        return 1;
    }
    printf("shm-asan: 0 failures under AddressSanitizer\n");
    return 0;
}

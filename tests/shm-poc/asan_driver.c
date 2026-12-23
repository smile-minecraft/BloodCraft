/* AddressSanitizer driver for ffi-thin's shared-memory channel.
 *
 * Built and run by 'make shm-asan': the same mcbot_shm.c the Blood core links,
 * under -fsanitize=address, driven through the public header only. The layout
 * block always runs; the channel battery needs a host that permits shm_open
 * and says so loudly when the host refuses it.
 */

#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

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

static void poke_u16(int64_t channel, size_t offset, uint16_t value) {
    uint16_t *hole = (uint16_t *)(void *)(base_of(channel) + offset);
    *hole = value;
}

static void poke_u64(int64_t channel, size_t offset, uint64_t value) {
    uint64_t *hole = (uint64_t *)(void *)(base_of(channel) + offset);
    *hole = value;
}

static void layout(void) {
    check(mcbot_shm_magic() == MCBOT_SHM_MAGIC, "magic");
    check(mcbot_shm_channel_abi_version() == MCBOT_SHM_ABI_VERSION, "abi version");
    check(mcbot_shm_header_bytes() == MCBOT_SHM_HEADER_BYTES, "header bytes");
    check(mcbot_shm_channel_size() == sizeof(struct mcbot_shm_channel), "channel size");
    check(mcbot_shm_observation_size() == sizeof(struct mcbot_shm_observation), "observation size");
    check(mcbot_shm_action_size() == sizeof(struct mcbot_shm_action), "action size");
    check(mcbot_shm_observation_words() == MCBOT_SHM_OBS_WORDS, "observation words");
    check(mcbot_shm_action_words() == MCBOT_SHM_ACT_WORDS, "action words");
    check(mcbot_shm_control_words() == MCBOT_SHM_CONTROL_WORDS, "control words");
    check(mcbot_shm_offset(MCBOT_SHM_FIELD_MAGIC) == (int64_t)offsetof(struct mcbot_shm_channel, magic),
          "offset magic");
    check(mcbot_shm_offset(MCBOT_SHM_FIELD_CONTROL_SEQ) == 320, "offset control");
    check(mcbot_shm_offset(9999) == -1, "offset out of range");
    check(mcbot_shm_observation_offset(MCBOT_SHM_OBS_FIELD_ENTITIES) ==
              (int64_t)(MCBOT_SHM_OBS_WORD_ENTITIES * 8u),
          "observation offset entities");
    check(mcbot_shm_observation_offset(MCBOT_SHM_OBS_FIELD_ENTITY_STRIDE) == (int64_t)sizeof(struct mcbot_shm_entity),
          "observation entity stride");
    check(mcbot_shm_observation_offset(MCBOT_SHM_OBS_FIELD_CLUSTER_STRIDE) ==
              (int64_t)sizeof(struct mcbot_shm_cluster),
          "observation cluster stride");
    check(mcbot_shm_observation_offset(9999) == -1, "observation offset out of range");
    check(mcbot_shm_action_offset(MCBOT_SHM_ACT_FIELD_ACTION_CODE) ==
              (int64_t)(MCBOT_SHM_ACT_WORD_ACTION_CODE * 8u),
          "action offset action_code");
    check(mcbot_shm_action_offset(9999) == -1, "action offset out of range");
    check(mcbot_shm_control_offset(MCBOT_SHM_CONTROL_STALE_COUNT) == 320 + 8 * 7, "control offset stale_count");
    check(mcbot_shm_control_offset(9999) == -1, "control offset out of range");
}

static void rings(int64_t creator, int64_t peer, uint64_t slots) {
    check(mcbot_shm_capacity(creator, MCBOT_SHM_RING_OBS) == slots, "obs capacity");
    check(mcbot_shm_capacity(peer, MCBOT_SHM_RING_ACT) == slots, "act capacity");
    /* A canary word in the neighbouring ring: the capacity is cached at open, so
     * a header claiming a larger ring must not make the writer run past its
     * own slots and land on this word. */
    const uint64_t act_offset = ((const struct mcbot_shm_channel *)(void *)base_of(creator))->act_offset;
    uint64_t *canary = (uint64_t *)(void *)(base_of(creator) + act_offset);
    const uint64_t canary_value = 0xA5A5A5A5A5A5A5A5ull;
    *canary = canary_value;
    poke_u32(creator, offsetof(struct mcbot_shm_channel, obs_slots), (uint32_t)(slots * 128u));
    /* Fill the producer ring and check that one more reservation is refused. */
    for (uint64_t i = 0u; i < slots; i += 1u) {
        check(mcbot_shm_produce_reserve(creator, MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "reserve");
        check(mcbot_shm_produce_put(creator, MCBOT_SHM_RING_OBS, MCBOT_SHM_OBS_WORD_SEQ, i + 1u) == MCBOT_SHM_OK,
              "put");
        check(mcbot_shm_produce_put(creator, MCBOT_SHM_RING_OBS, MCBOT_SHM_OBS_WORD_RESERVED, 0u) == MCBOT_SHM_OK,
              "put reserved");
        check(mcbot_shm_produce_commit(creator, MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "commit");
    }
    check(mcbot_shm_produce_reserve(creator, MCBOT_SHM_RING_OBS) == MCBOT_SHM_FULL, "full ring refused");
    check(*canary == canary_value, "the ring end did not touch the neighbouring ring");
    poke_u32(creator, offsetof(struct mcbot_shm_channel, obs_slots), (uint32_t)slots);
    check(mcbot_shm_wait(creator, MCBOT_SHM_RING_OBS, MCBOT_SHM_WAIT_SPACE, 0u) == 0, "no space to wait for");
    check(mcbot_shm_consume_ready(peer, MCBOT_SHM_RING_OBS) == 1, "data ready");
    for (uint64_t i = 0u; i < slots; i += 1u) {
        uint64_t address = mcbot_shm_consume_address(peer, MCBOT_SHM_RING_OBS);
        check(address != 0u, "consume address");
        check(mcbot_shm_consume_get(peer, MCBOT_SHM_RING_OBS, MCBOT_SHM_OBS_WORD_SEQ) == i + 1u, "consume seq");
        if (address != 0u) {
            const uint64_t *frame = (const uint64_t *)(uintptr_t)address;
            check(frame[MCBOT_SHM_OBS_WORD_SEQ] == i + 1u, "mapped frame seq");
        }
        check(mcbot_shm_consume_release(peer, MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "release");
    }
    check(mcbot_shm_consume_ready(peer, MCBOT_SHM_RING_OBS) == 0, "ring drained");
    check(mcbot_shm_consume_release(peer, MCBOT_SHM_RING_OBS) == MCBOT_SHM_EMPTY, "empty release refused");
    /* An aborted reservation must leave the ring untouched. */
    int32_t before = mcbot_shm_consume_ready(creator, MCBOT_SHM_RING_ACT);
    check(mcbot_shm_produce_reserve(peer, MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "reserve act");
    check(mcbot_shm_produce_put(peer, MCBOT_SHM_RING_ACT, MCBOT_SHM_ACT_WORDS, 1u) == MCBOT_SHM_BAD_ARGUMENT,
          "word out of range refused");
    check(mcbot_shm_produce_put(peer, MCBOT_SHM_RING_ACT, MCBOT_SHM_ACT_WORD_SEQ, 5u) == MCBOT_SHM_OK, "put act");
    check(mcbot_shm_produce_abort(peer, MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "abort");
    check(mcbot_shm_consume_ready(creator, MCBOT_SHM_RING_ACT) == before, "abort published nothing");
    check(mcbot_shm_produce_reserve(creator, MCBOT_SHM_RING_ACT) == MCBOT_SHM_WRONG_ROLE, "wrong role reserve");
    check(mcbot_shm_consume_ready(creator, MCBOT_SHM_RING_OBS) == MCBOT_SHM_WRONG_ROLE, "wrong role ready");
}

static void control(int64_t creator, int64_t peer) {
    check(mcbot_shm_heartbeat(creator, 11u) == MCBOT_SHM_OK, "heartbeat");
    check(mcbot_shm_heartbeat(peer, 11u) == MCBOT_SHM_WRONG_ROLE, "peer cannot heartbeat");
    check(mcbot_shm_control_get(peer, MCBOT_SHM_CONTROL_HEARTBEAT) == 11u, "peer reads heartbeat");
    uint64_t words[MCBOT_SHM_CONTROL_WORDS];
    check(mcbot_shm_control_begin(creator) == MCBOT_SHM_OK, "control begin");
    check(mcbot_shm_heartbeat(creator, 12u) == MCBOT_SHM_BAD_ARGUMENT, "heartbeat inside a control block");
    check(mcbot_shm_control_put(creator, MCBOT_SHM_CONTROL_DEFAULT_COUNT, 3u) == MCBOT_SHM_OK, "control put");
    check(mcbot_shm_control_put(creator, MCBOT_SHM_CONTROL_SEQ, 1u) == MCBOT_SHM_BAD_ARGUMENT, "seq is not writable");
    check(mcbot_shm_control_commit(creator) == MCBOT_SHM_OK, "control commit");
    check(mcbot_shm_control_snapshot(peer, words) == MCBOT_SHM_OK, "snapshot");
    check(words[MCBOT_SHM_CONTROL_HEARTBEAT] == 11u, "snapshot heartbeat");
    check(words[MCBOT_SHM_CONTROL_DEFAULT_COUNT] == 3u, "snapshot default_count");
    check((words[MCBOT_SHM_CONTROL_SEQ] & 1u) == 0u, "snapshot seq is even");
    check(mcbot_shm_control_snapshot(peer, NULL) == MCBOT_SHM_BAD_ARGUMENT, "snapshot needs a buffer");
}

static void tampers(int64_t creator) {
    poke_u32(creator, offsetof(struct mcbot_shm_channel, magic), 0xDEADBEEFu);
    check(mcbot_shm_status(creator) == MCBOT_SHM_BAD_MAGIC, "bad magic refused");
    poke_u32(creator, offsetof(struct mcbot_shm_channel, magic), MCBOT_SHM_MAGIC);
    check(mcbot_shm_status(creator) == MCBOT_SHM_OK, "magic restored");
    poke_u16(creator, offsetof(struct mcbot_shm_channel, abi_version), (uint16_t)(MCBOT_SHM_ABI_VERSION + 1u));
    check(mcbot_shm_status(creator) == MCBOT_SHM_BAD_VERSION, "bad abi version refused");
    poke_u16(creator, offsetof(struct mcbot_shm_channel, abi_version), (uint16_t)MCBOT_SHM_ABI_VERSION);
    poke_u16(creator, offsetof(struct mcbot_shm_channel, header_bytes), (uint16_t)(MCBOT_SHM_HEADER_BYTES - 64u));
    check(mcbot_shm_status(creator) == MCBOT_SHM_BAD_VERSION, "bad header_bytes refused");
    poke_u16(creator, offsetof(struct mcbot_shm_channel, header_bytes), (uint16_t)MCBOT_SHM_HEADER_BYTES);
    poke_u64(creator, offsetof(struct mcbot_shm_channel, act_offset),
             *(uint64_t *)(void *)(base_of(creator) + offsetof(struct mcbot_shm_channel, act_offset)) + 64u);
    check(mcbot_shm_status(creator) == MCBOT_SHM_BAD_SIZE, "shifted act_offset refused");
    check(mcbot_shm_status(creator) == MCBOT_SHM_BAD_SIZE, "still refused");
}

int main(void) {
    layout();
    if (failures != 0) {
        printf("shm-asan: %d layout check(s) failed\n", failures);
        return 1;
    }
    const uint64_t token = mcbot_shm_process_token(1u);
    const uint64_t slots = 8u;
    (void)mcbot_shm_unlink(token);
    const uint64_t before = mcbot_shm_live_channels();
    int64_t creator = (int64_t)mcbot_shm_create(token, slots, slots);
    if (creator <= 0) {
        const int32_t code = mcbot_shm_last_error();
        if (code == MCBOT_SHM_IO) {
            printf("shm-asan: layout checks passed, but the host refuses shm_open (%d);"
                   " channel cases SKIPPED\n",
                   code);
            return 0;
        }
        printf("shm-asan: create failed with %d\n", (int)code);
        return 2;
    }
    int64_t peer = (int64_t)mcbot_shm_open(token);
    if (peer <= 0) {
        printf("shm-asan: open failed with %d\n", (int)mcbot_shm_last_error());
        (void)mcbot_shm_destroy(creator);
        return 2;
    }
    check(mcbot_shm_live_channels() == before + 2u, "two live handles");
    check(base_of(creator) != NULL && base_of(peer) != NULL, "base addresses");
    rings(creator, peer, slots);
    control(creator, peer);
    tampers(creator);
    check(mcbot_shm_destroy(peer) == MCBOT_SHM_OK, "destroy peer");
    check(mcbot_shm_destroy(peer) == MCBOT_SHM_BAD_HANDLE, "destroy peer twice refused");
    check(mcbot_shm_destroy(creator) == MCBOT_SHM_OK, "destroy creator");
    check(mcbot_shm_live_channels() == before, "handles released");
    check(mcbot_shm_unlink(token) == MCBOT_SHM_NO_SEGMENT, "creator left nothing to unlink");
    if (failures != 0) {
        printf("shm-asan: %d check(s) failed\n", failures);
        return 1;
    }
    printf("shm-asan: full channel battery clean under AddressSanitizer\n");
    return 0;
}

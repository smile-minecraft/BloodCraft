/* Multi-threaded safety gate for ffi-thin's shared-memory handle table.
 *
 * Verifies under normal builds, ASan, and ThreadSanitizer:
 *   1. At least 16 simultaneous channels (32 handles: 16 creators + 16 peers)
 *      can coexist in one process, and a 33rd handle reports MCBOT_SHM_FULL.
 *   2. Multiple worker threads concurrently creating, opening, publishing obs,
 *      polling actions, heartbeating, snapshotting control, and destroying
 *      distinct channels experience zero data races and keep thread-local
 *      mcbot_shm_last_error() isolated.
 *   3. Concurrent mcbot_shm_destroy() against in-flight mcbot_shm_wait() and
 *      heartbeat/ring calls on the same handle never unmaps out from under a
 *      live caller.
 */

#include <pthread.h>
#include <sched.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

#include "mcbot_shm.h"

#define CONCURRENT_THREADS 4
#define WORKER_ROUNDS 25
#define SIMULTANEOUS_PAIRS 16
#define DESTROY_RACE_ROUNDS 12

static _Atomic int32_t g_failures = 0;

static void check(int condition, const char *what) {
    if (!condition) {
        fprintf(stderr, "shm-thread-safety: FAIL %s\n", what);
        atomic_fetch_add_explicit(&g_failures, 1, memory_order_relaxed);
    }
}

static void sleep_us(uint64_t micros) {
    struct timespec nap;
    nap.tv_sec = (time_t)(micros / 1000000u);
    nap.tv_nsec = (long)((micros % 1000000u) * 1000u);
    (void)nanosleep(&nap, NULL);
}

/* ---- 1. 16 simultaneous channels (32 handles) ----------------------------- */

static void test_capacity_16_channels(void) {
    uint64_t tokens[SIMULTANEOUS_PAIRS];
    int64_t creators[SIMULTANEOUS_PAIRS];
    int64_t peers[SIMULTANEOUS_PAIRS];
    memset(creators, 0, sizeof creators);
    memset(peers, 0, sizeof peers);

    const uint64_t before = mcbot_shm_live_channels();
    check(before == 0u, "initial live channels is 0");

    for (int32_t i = 0; i < SIMULTANEOUS_PAIRS; i += 1) {
        tokens[i] = mcbot_shm_process_token(0x1000u + (uint32_t)i);
        (void)mcbot_shm_unlink(tokens[i]);
        creators[i] = (int64_t)mcbot_shm_create(tokens[i], 4u, 4u);
        check(creators[i] > 0, "create one of 16 simultaneous channels");
        peers[i] = (int64_t)mcbot_shm_open(tokens[i]);
        check(peers[i] > 0, "open peer for one of 16 simultaneous channels");
    }

    check(mcbot_shm_live_channels() == (uint64_t)(SIMULTANEOUS_PAIRS * 2), "32 handles live simultaneously");

    /* Table has 32 slots: a 33rd handle must report MCBOT_SHM_FULL without leaking. */
    uint64_t overflow_token = mcbot_shm_process_token(0x1FFFu);
    (void)mcbot_shm_unlink(overflow_token);
    uint64_t overflow = mcbot_shm_create(overflow_token, 4u, 4u);
    check(overflow == 0u, "33rd handle refused");
    check(mcbot_shm_last_error() == MCBOT_SHM_FULL, "33rd handle reports MCBOT_SHM_FULL");
    check(mcbot_shm_unlink(overflow_token) == MCBOT_SHM_NO_SEGMENT, "refused 33rd handle left no shm segment");

    /* Exercise obs + act roundtrip on every pair while all 32 handles are open. */
    for (int32_t i = 0; i < SIMULTANEOUS_PAIRS; i += 1) {
        uint64_t seq = (uint64_t)(i + 1);
        check(mcbot_shm_produce_reserve(creators[i], MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "16ch reserve obs");
        check(mcbot_shm_produce_put(creators[i], MCBOT_SHM_RING_OBS, MCBOT_SHM_OBS_WORD_SEQ, seq) == MCBOT_SHM_OK,
              "16ch put obs");
        check(mcbot_shm_produce_commit(creators[i], MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "16ch commit obs");

        check(mcbot_shm_consume_ready(peers[i], MCBOT_SHM_RING_OBS) == 1, "16ch obs ready");
        check(mcbot_shm_consume_get(peers[i], MCBOT_SHM_RING_OBS, MCBOT_SHM_OBS_WORD_SEQ) == seq, "16ch obs seq");
        check(mcbot_shm_consume_release(peers[i], MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "16ch obs release");

        check(mcbot_shm_produce_reserve(peers[i], MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "16ch reserve act");
        check(mcbot_shm_produce_put(peers[i], MCBOT_SHM_RING_ACT, MCBOT_SHM_ACT_WORD_SEQ, seq) == MCBOT_SHM_OK,
              "16ch put act");
        check(mcbot_shm_produce_commit(peers[i], MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "16ch commit act");

        check(mcbot_shm_consume_ready(creators[i], MCBOT_SHM_RING_ACT) == 1, "16ch act ready");
        check(mcbot_shm_consume_get(creators[i], MCBOT_SHM_RING_ACT, MCBOT_SHM_ACT_WORD_SEQ) == seq, "16ch act seq");
        check(mcbot_shm_consume_release(creators[i], MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "16ch act release");
    }

    for (int32_t i = 0; i < SIMULTANEOUS_PAIRS; i += 1) {
        if (peers[i] > 0) {
            check(mcbot_shm_destroy(peers[i]) == MCBOT_SHM_OK, "16ch destroy peer");
        }
        if (creators[i] > 0) {
            check(mcbot_shm_destroy(creators[i]) == MCBOT_SHM_OK, "16ch destroy creator");
        }
    }
    check(mcbot_shm_live_channels() == 0u, "all 32 handles released");
}

/* ---- 2. Multi-threaded create/obs/act/heartbeat/destroy + TLS error ------- */

struct worker_args {
    int32_t id;
    _Atomic int32_t *ready;
    _Atomic int32_t *go;
};

static void *worker_main(void *raw) {
    struct worker_args *args = (struct worker_args *)raw;
    atomic_fetch_add_explicit(args->ready, 1, memory_order_release);
    while (atomic_load_explicit(args->go, memory_order_acquire) == 0) {
        sched_yield();
    }

    for (int32_t round = 0; round < WORKER_ROUNDS; round += 1) {
        uint32_t salt = 0x2000u + (uint32_t)args->id * 256u + (uint32_t)round;
        uint64_t token = mcbot_shm_process_token(salt);
        (void)mcbot_shm_unlink(token);

        /* Each thread triggers a distinct error and confirms thread-local last_error is preserved. */
        if (args->id == 0) {
            check(mcbot_shm_create(token, 0u, 4u) == 0u, "worker0 invalid slots refused");
            check(mcbot_shm_last_error() == MCBOT_SHM_BAD_ARGUMENT, "worker0 TLS BAD_ARGUMENT");
        } else if (args->id == 1) {
            check(mcbot_shm_open(token) == 0u, "worker1 missing segment refused");
            check(mcbot_shm_last_error() == MCBOT_SHM_NO_SEGMENT, "worker1 TLS NO_SEGMENT");
        } else if (args->id == 2) {
            check(mcbot_shm_destroy(999) == MCBOT_SHM_BAD_HANDLE, "worker2 bad handle refused");
            check(mcbot_shm_last_error() == MCBOT_SHM_BAD_HANDLE, "worker2 TLS BAD_HANDLE");
        }

        int64_t creator = (int64_t)mcbot_shm_create(token, 8u, 8u);
        check(creator > 0, "worker create");
        if (creator <= 0) {
            continue;
        }
        int64_t peer = (int64_t)mcbot_shm_open(token);
        check(peer > 0, "worker open");
        if (peer <= 0) {
            (void)mcbot_shm_destroy(creator);
            continue;
        }

        if (args->id == 3) {
            check(mcbot_shm_produce_reserve(creator, MCBOT_SHM_RING_ACT) == MCBOT_SHM_WRONG_ROLE,
                  "worker3 wrong role refused");
            check(mcbot_shm_last_error() == MCBOT_SHM_WRONG_ROLE, "worker3 TLS WRONG_ROLE");
        }

        for (uint64_t step = 1u; step <= 4u; step += 1u) {
            uint64_t tag = ((uint64_t)(uint32_t)args->id << 32) | ((uint64_t)(uint32_t)round << 8) | step;
            check(mcbot_shm_heartbeat(creator, step) == MCBOT_SHM_OK, "worker heartbeat");
            check(mcbot_shm_produce_reserve(creator, MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "worker reserve obs");
            check(mcbot_shm_produce_put(creator, MCBOT_SHM_RING_OBS, MCBOT_SHM_OBS_WORD_SEQ, tag) == MCBOT_SHM_OK,
                  "worker put obs");
            check(mcbot_shm_produce_commit(creator, MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "worker commit obs");

            check(mcbot_shm_wait(peer, MCBOT_SHM_RING_OBS, MCBOT_SHM_WAIT_READY, 50u) == 1, "worker wait obs");
            check(mcbot_shm_consume_get(peer, MCBOT_SHM_RING_OBS, MCBOT_SHM_OBS_WORD_SEQ) == tag, "worker get obs");
            check(mcbot_shm_consume_release(peer, MCBOT_SHM_RING_OBS) == MCBOT_SHM_OK, "worker release obs");

            check(mcbot_shm_produce_reserve(peer, MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "worker reserve act");
            check(mcbot_shm_produce_put(peer, MCBOT_SHM_RING_ACT, MCBOT_SHM_ACT_WORD_SEQ, tag) == MCBOT_SHM_OK,
                  "worker put act");
            check(mcbot_shm_produce_commit(peer, MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "worker commit act");

            check(mcbot_shm_wait(creator, MCBOT_SHM_RING_ACT, MCBOT_SHM_WAIT_READY, 50u) == 1, "worker wait act");
            check(mcbot_shm_consume_get(creator, MCBOT_SHM_RING_ACT, MCBOT_SHM_ACT_WORD_SEQ) == tag, "worker get act");
            check(mcbot_shm_consume_release(creator, MCBOT_SHM_RING_ACT) == MCBOT_SHM_OK, "worker release act");

            uint64_t snap[MCBOT_SHM_CONTROL_WORDS];
            check(mcbot_shm_control_snapshot(peer, snap) == MCBOT_SHM_OK, "worker control snapshot");
            check(snap[MCBOT_SHM_CONTROL_HEARTBEAT] == step, "worker snapshot heartbeat matches");
        }

        check(mcbot_shm_destroy(peer) == MCBOT_SHM_OK, "worker destroy peer");
        check(mcbot_shm_destroy(creator) == MCBOT_SHM_OK, "worker destroy creator");
    }
    return NULL;
}

static void test_concurrent_workers(void) {
    pthread_t threads[CONCURRENT_THREADS];
    struct worker_args args[CONCURRENT_THREADS];
    _Atomic int32_t ready = 0;
    _Atomic int32_t go = 0;

    for (int32_t i = 0; i < CONCURRENT_THREADS; i += 1) {
        args[i].id = i;
        args[i].ready = &ready;
        args[i].go = &go;
        check(pthread_create(&threads[i], NULL, worker_main, &args[i]) == 0, "spawn worker thread");
    }
    while (atomic_load_explicit(&ready, memory_order_acquire) < CONCURRENT_THREADS) {
        sched_yield();
    }
    atomic_store_explicit(&go, 1, memory_order_release);

    for (int32_t i = 0; i < CONCURRENT_THREADS; i += 1) {
        (void)pthread_join(threads[i], NULL);
    }
    check(mcbot_shm_live_channels() == 0u, "no leaked handles after concurrent workers");
}

/* ---- 3. Concurrent destroy() vs in-flight wait() and heartbeat() ---------- */

struct destroy_race_ctx {
    int64_t creator;
    _Atomic int32_t started;
    _Atomic int32_t wait_result;
};

static void *waiter_thread(void *raw) {
    struct destroy_race_ctx *ctx = (struct destroy_race_ctx *)raw;
    atomic_fetch_add_explicit(&ctx->started, 1, memory_order_release);
    int32_t res = mcbot_shm_wait(ctx->creator, MCBOT_SHM_RING_ACT, MCBOT_SHM_WAIT_READY, 250u);
    atomic_store_explicit(&ctx->wait_result, res, memory_order_release);
    return NULL;
}

static void *beater_thread(void *raw) {
    struct destroy_race_ctx *ctx = (struct destroy_race_ctx *)raw;
    atomic_fetch_add_explicit(&ctx->started, 1, memory_order_release);
    for (uint64_t tick = 1u; tick <= 5000u; tick += 1u) {
        int32_t hb = mcbot_shm_heartbeat(ctx->creator, tick);
        if (hb == MCBOT_SHM_BAD_HANDLE) {
            break;
        }
        check(hb == MCBOT_SHM_OK, "heartbeat before destroy is OK or BAD_HANDLE");
        int32_t rd = mcbot_shm_consume_ready(ctx->creator, MCBOT_SHM_RING_ACT);
        if (rd == MCBOT_SHM_BAD_HANDLE) {
            break;
        }
        check(rd == 0, "consume_ready before destroy is 0 or BAD_HANDLE");
    }
    return NULL;
}

static void test_destroy_vs_active_ops(void) {
    for (int32_t round = 0; round < DESTROY_RACE_ROUNDS; round += 1) {
        uint64_t token = mcbot_shm_process_token(0x4000u + (uint32_t)round);
        (void)mcbot_shm_unlink(token);
        int64_t creator = (int64_t)mcbot_shm_create(token, 4u, 4u);
        check(creator > 0, "destroy-race create");
        if (creator <= 0) {
            continue;
        }

        struct destroy_race_ctx ctx;
        ctx.creator = creator;
        atomic_store_explicit(&ctx.started, 0, memory_order_relaxed);
        atomic_store_explicit(&ctx.wait_result, 99, memory_order_relaxed);

        pthread_t t_wait;
        pthread_t t_beat;
        check(pthread_create(&t_wait, NULL, waiter_thread, &ctx) == 0, "spawn waiter");
        check(pthread_create(&t_beat, NULL, beater_thread, &ctx) == 0, "spawn beater");

        while (atomic_load_explicit(&ctx.started, memory_order_acquire) < 2) {
            sched_yield();
        }
        sleep_us(1000u);

        check(mcbot_shm_destroy(creator) == MCBOT_SHM_OK, "destroy while wait+heartbeat active");
        check(mcbot_shm_destroy(creator) == MCBOT_SHM_BAD_HANDLE, "second destroy returns BAD_HANDLE");

        (void)pthread_join(t_wait, NULL);
        (void)pthread_join(t_beat, NULL);

        int32_t wr = atomic_load_explicit(&ctx.wait_result, memory_order_acquire);
        check(wr == MCBOT_SHM_BAD_HANDLE || wr == 0, "waiter exited cleanly with BAD_HANDLE or timeout");
    }
    check(mcbot_shm_live_channels() == 0u, "no leaked handles after destroy-race");
}

int main(void) {
    uint64_t probe_token = mcbot_shm_process_token(0x0FFFu);
    (void)mcbot_shm_unlink(probe_token);
    int64_t probe = (int64_t)mcbot_shm_create(probe_token, 4u, 4u);
    if (probe <= 0) {
        int32_t code = mcbot_shm_last_error();
        if (code == MCBOT_SHM_IO) {
            printf("shm-thread-safety: host refuses shm_open (%d); SKIPPED\n", (int)code);
            return 0;
        }
        fprintf(stderr, "shm-thread-safety: probe create failed (%d)\n", (int)code);
        return 2;
    }
    (void)mcbot_shm_destroy(probe);

    test_capacity_16_channels();
    test_concurrent_workers();
    test_destroy_vs_active_ops();

    int32_t failed = atomic_load_explicit(&g_failures, memory_order_acquire);
    if (failed != 0) {
        fprintf(stderr, "shm-thread-safety: %d check(s) failed\n", (int)failed);
        return 1;
    }
    printf("shm-thread-safety: 16 simultaneous channels, %d-thread concurrent ops, and destroy-vs-wait clean\n",
           CONCURRENT_THREADS);
    return 0;
}

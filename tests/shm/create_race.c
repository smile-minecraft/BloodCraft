/* Concurrent mcbot_shm_create() stress gate for ffi-thin's shared-memory
 * channel.
 *
 * Each round leaves one segment behind whose creator has exited (a child that
 * creates the channel and _exit()s without destroying it) and then starts N
 * creators on one shared atomic barrier, so all of them call create() for that
 * single name at the same instant. Exactly one of them may come back with a
 * channel: the claim on the dead owner is one compare-exchange of owner_pid,
 * and a creator that stays alive is a live owner every other creator is
 * refused with MCBOT_SHM_BUSY.
 *
 * The creators hold their channel until the round has been decided. A creator
 * that exits first hands its segment back as an abandoned name, so a creator
 * arriving later reclaims it and reports success as well; that is one creator
 * after another, not two at once, and --exit-mode reproduces that shape (the
 * reported flake) instead of asserting against it. --stagger-us spreads the
 * creators over time so the same question is asked of creators arriving while
 * an earlier winner is still alive.
 */

#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#include "mcbot_shm.h"

#define MAX_RACERS 16

static uint64_t monotonic_us(void) {
    struct timespec now;
    if (clock_gettime(CLOCK_MONOTONIC, &now) != 0) {
        return 0u;
    }
    return (uint64_t)now.tv_sec * 1000000u + (uint64_t)(now.tv_nsec / 1000L);
}

struct creator_result {
    int32_t pid;
    int32_t code;
    uint64_t channel;
};

struct shared_barrier {
    _Atomic int32_t go;
    _Atomic int32_t reported;
    _Atomic int32_t release;
    struct creator_result results[MAX_RACERS];
};

static int failures;

static void fail(const char *what) {
    printf("create-race: FAIL %s\n", what);
    failures += 1;
}

/* One creator: waits for the barrier, creates once, records what create()
 * returned, and then keeps the channel (and itself) alive until the parent
 * has seen every answer in the round. `stagger_us` spreads the arrivals so a
 * creator can reach the name while an earlier winner is still alive, which is
 * what a round of separate creator processes actually looks like. */
static void racer(struct shared_barrier *barrier, uint64_t token, int32_t index, int32_t hold,
                  uint64_t stagger_us) {
    while (atomic_load_explicit(&barrier->go, memory_order_acquire) == 0) {
        sched_yield();
    }
    uint64_t start_us = monotonic_us();
    uint64_t due_us = (uint64_t)index * stagger_us;
    while (monotonic_us() - start_us < due_us) {
        sched_yield();
    }
    int64_t channel = (int64_t)mcbot_shm_create(token, 4u, 4u);
    int32_t code = mcbot_shm_last_error();
    struct creator_result *slot = &barrier->results[index];
    slot->pid = (int32_t)getpid();
    slot->code = code;
    slot->channel = (uint64_t)channel;
    atomic_fetch_add_explicit(&barrier->reported, 1, memory_order_release);
    if (hold) {
        while (atomic_load_explicit(&barrier->release, memory_order_acquire) == 0) {
            sched_yield();
        }
    }
    _exit(0);
}

/* A child that creates the channel and dies without destroying it: the name it
 * leaves behind records a creator pid that is gone. */
static pid_t leave_abandoned_segment(uint64_t token) {
    pid_t child = fork();
    if (child == 0) {
        (void)mcbot_shm_create(token, 4u, 4u);
        _exit(0);
    }
    if (child < 0) {
        return -1;
    }
    int status = 0;
    if (waitpid(child, &status, 0) != child || !WIFEXITED(status)) {
        return -1;
    }
    return child;
}

/* The recorded owner of the segment the name resolves to, read through the
 * public offset: the winner's own pid is what a published segment must carry. */
static uint32_t owner_of_name(uint64_t token, int32_t *opened) {
    int64_t peer = (int64_t)mcbot_shm_open(token);
    *opened = peer != 0;
    if (peer == 0) {
        return 0u;
    }
    const uint8_t *base = (const uint8_t *)(uintptr_t)mcbot_shm_base_address(peer);
    uint32_t owner = 0u;
    if (base != NULL) {
        memcpy(&owner, base + mcbot_shm_offset(MCBOT_SHM_FIELD_OWNER_PID), sizeof owner);
    }
    (void)mcbot_shm_destroy(peer);
    return owner;
}

struct round_report {
    int32_t winners;
    int32_t round;
    int32_t winner_pid;
    int32_t codes[MAX_RACERS];
};

static void print_round(const struct round_report *report, int32_t racers) {
    printf("create-race: round %d: %d winner(s), codes ", report->round, (int)report->winners);
    for (int32_t i = 0; i < racers; i += 1) {
        printf("%s%d", i == 0 ? "" : ",", (int)report->codes[i]);
    }
    printf("\n");
}

int main(int argc, char **argv) {
    int32_t rounds = 100;
    int32_t racers = 8;
    int32_t hold = 1;
    uint64_t stagger_us = 0u;
    for (int32_t i = 1; i < argc; i += 1) {
        if (strcmp(argv[i], "--rounds") == 0 && i + 1 < argc) {
            rounds = (int32_t)strtol(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--racers") == 0 && i + 1 < argc) {
            racers = (int32_t)strtol(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--stagger-us") == 0 && i + 1 < argc) {
            stagger_us = (uint64_t)strtoll(argv[++i], NULL, 10);
        } else if (strcmp(argv[i], "--exit-mode") == 0) {
            hold = 0;
        } else {
            printf("create-race: usage: %s [--rounds N] [--racers N] [--stagger-us N] [--exit-mode]\n", argv[0]);
            return 2;
        }
    }
    if (rounds <= 0 || racers <= 1 || racers > MAX_RACERS) {
        printf("create-race: rounds must be positive and racers within 2..%d\n", MAX_RACERS);
        return 2;
    }
    void *memory = mmap(NULL, sizeof(struct shared_barrier), PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (memory == MAP_FAILED) {
        printf("create-race: cannot map the shared barrier\n");
        return 2;
    }
    struct shared_barrier *barrier = (struct shared_barrier *)memory;
    const uint64_t token = mcbot_shm_process_token(0x5A17u);
    (void)mcbot_shm_unlink(token);
    int32_t bad_rounds = 0;
    int32_t multi_rounds = 0;
    int32_t printed = 0;
    for (int32_t round = 0; round < rounds; round += 1) {
        memset(barrier, 0, sizeof *barrier);
        if (leave_abandoned_segment(token) < 0) {
            printf("create-race: the abandoned-segment child failed\n");
            return 2;
        }
        pid_t racer_pids[MAX_RACERS];
        for (int32_t i = 0; i < racers; i += 1) {
            pid_t child = fork();
            if (child == 0) {
                racer(barrier, token, i, hold, stagger_us);
                _exit(0); /* not reached: racer() exits */
            }
            if (child < 0) {
                printf("create-race: cannot fork a creator\n");
                return 2;
            }
            racer_pids[i] = child;
        }
        atomic_store_explicit(&barrier->go, 1, memory_order_release);
        if (hold) {
            while (atomic_load_explicit(&barrier->reported, memory_order_acquire) < racers) {
                sched_yield();
            }
        } else {
            /* Exit-mode reproduction: reap the creators one at a time in the
             * order they were started, which is what a harness that waits on
             * each racer in turn does. The winner is gone before the later
             * creators have even called create(). */
            for (int32_t i = 0; i < racers; i += 1) {
                int status = 0;
                (void)waitpid(racer_pids[i], &status, 0);
            }
        }
        struct round_report report;
        memset(&report, 0, sizeof report);
        report.round = round;
        for (int32_t i = 0; i < racers; i += 1) {
            report.codes[i] = barrier->results[i].code;
            if (barrier->results[i].channel != 0u) {
                report.winners += 1;
                report.winner_pid = barrier->results[i].pid;
            }
        }
        if (hold) {
            /* While the creators are still alive: the one winner owns the name
             * the round left behind, and every other creator was refused. */
            int32_t opened = 0;
            uint32_t owner = owner_of_name(token, &opened);
            if (!opened) {
                fail("the winner's segment is not openable");
            } else if (owner != (uint32_t)report.winner_pid) {
                fail("the published owner_pid is not the winner");
            }
            for (int32_t i = 0; i < racers; i += 1) {
                if (barrier->results[i].channel == 0u && barrier->results[i].code != MCBOT_SHM_BUSY) {
                    fail("a refused creator did not report MCBOT_SHM_BUSY");
                }
            }
        }
        if (report.winners != 1) {
            bad_rounds += 1;
            if (report.winners > 1) {
                multi_rounds += 1;
            }
            if (printed < 3) {
                print_round(&report, racers);
                printed += 1;
            }
        }
        atomic_store_explicit(&barrier->release, 1, memory_order_release);
        if (hold) {
            for (int32_t i = 0; i < racers; i += 1) {
                int status = 0;
                (void)waitpid(racer_pids[i], &status, 0);
            }
        }
        (void)mcbot_shm_unlink(token);
    }
    if (!hold) {
        printf("create-race: exit-mode reproduction: %d/%d rounds ended with more than one creator"
               " (creators that exit hand their segment back)\n",
               (int)multi_rounds, (int)rounds);
        return failures == 0 ? 0 : 1;
    }
    if (bad_rounds != 0) {
        printf("create-race: %d/%d rounds did not end with exactly one creator\n", (int)bad_rounds, (int)rounds);
        return 1;
    }
    if (failures != 0) {
        return 1;
    }
    printf("create-race: %d rounds of %d concurrent creators, exactly one creator per round,"
           " dead owners reclaimed\n",
           (int)rounds, (int)racers);
    return 0;
}

#ifndef MCBOT_SHM_H
#define MCBOT_SHM_H

/*
 * mcbot_shm: one versioned channel (McShmChannel) in a POSIX shared-memory
 * segment, mapped by two OS processes.
 *
 * The channel is bidirectional and single-producer/single-consumer per
 * direction: the obs ring carries observations from the creator to the peer,
 * the act ring carries actions back. Every field is fixed width and the layout
 * is proven here with _Static_assert; the Python peer mirrors the same numbers
 * and compares them against the compiled build (tests/shm-poc).
 *
 *   offset  bytes  field
 *        0      4  magic           _Atomic uint32_t, published last, "MCBC"
 *        4      2  abi_version     MCBOT_SHM_ABI_VERSION
 *        6      2  header_bytes    MCBOT_SHM_HEADER_BYTES
 *        8      4  obs_slots       obs ring capacity in 8-byte slots
 *       12      4  act_slots       act ring capacity in 8-byte slots
 *       16      8  segment_bytes   whole mapping, header included
 *       24      8  obs_offset      byte offset of the obs payload
 *       32      8  act_offset      byte offset of the act payload
 *       40      4  flags           reserved for later phases, 0 today
 *       44      4  owner_pid
 *       48      8  reserved1
 *       56      8  reserved2
 *       64     64  obs_head        _Atomic uint64_t, obs producer (creator)
 *      128     64  obs_tail        _Atomic uint64_t, obs consumer (peer)
 *      192     64  act_head        _Atomic uint64_t, act producer (peer)
 *      256     64  act_tail        _Atomic uint64_t, act consumer (creator)
 *      320          payload: obs ring, then the act ring at act_offset
 *
 * Every counter owns a full 64-byte line, so a producer bumping its head can
 * never false-share with the consumer advancing its tail.
 *
 * --- Ordering contract (this is the part that must not be hand-waved) ---
 *
 * C peers use C11 atomics. A producer writes the payload slot with a relaxed
 * 64-bit store and then publishes the slot with a memory_order_release store
 * to its head counter. A consumer reads that head counter with a
 * memory_order_acquire load before touching the payload, and advances its tail
 * counter with a memory_order_release store. Relaxed body + release publish +
 * acquire observe is the whole SPSC hand-off: a consumer that sees the new
 * head also sees the body the producer wrote before it.
 *
 * arm64 is weakly ordered and Python has no atomics. A Python peer therefore
 * never loads or stores a counter itself. It uses mcbot_shm_ready(),
 * mcbot_shm_wait(), mcbot_shm_next() + mcbot_shm_consume() to receive and
 * mcbot_shm_reserve() + mcbot_shm_commit() to send: the acquire and release
 * happen inside this C code, on the same counters, with the same orderings the
 * C peers use. Only the payload body is touched from Python, through the
 * address mcbot_shm_next()/mcbot_shm_reserve() returns, so the body stays
 * zero-copy: no buffer, no serialisation, no pipe, no syscall per word. An
 * aligned 64-bit load or store is single-copy atomic on arm64 and x86-64, and
 * the C call boundary is the compiler and CPU barrier on both sides of it.
 *
 * Guaranteed:
 *   - one producer and one consumer per direction; no torn 64-bit value; a
 *     slot is never read before the counter that publishes it is visible;
 *   - zero-copy: both processes read and write the same mapped bytes;
 *   - bounded waiting: every wait takes a millisecond timeout and returns 0
 *     when it expires, so no caller has to busy-loop without a limit;
 *   - the creator owns the name: it unlinks on destroy, and create() clears a
 *     stale segment left by an aborted run before mapping a fresh one.
 *
 * NOT guaranteed:
 *   - more than one producer or one consumer per direction: the counters are
 *     plain SPSC exchange, not multi-writer safe;
 *   - crash atomicity: a peer dying mid-write leaves whatever it wrote; there
 *     is no transaction, no journal and no checksum;
 *   - liveness at the memory level: the header carries no heartbeat, so
 *     "peer is gone" is only ever a caller timeout;
 *   - durability across reboot: the segment lives in RAM;
 *   - trust in the shared header: the capacities, offsets and segment size are
 *     validated once at create/open and then cached per process, and the head
 *     and tail counters are treated as untrusted input on every access (a
 *     counter pair that is inconsistent yields MCBOT_SHM_CORRUPT instead of an
 *     out-of-bounds access). Caching and validation make a corrupted header an
 *     error, not a security boundary: a third process that maps the segment
 *     and ignores the protocol can still corrupt the payload bytes;
 *   - fairness or ordering between the two rings: obs and act are independent.
 *
 * Naming: the object is /mcb2_<16 hex digits of the token>, derived from the
 * token alone, so creator and peer compute the same name without sharing a
 * pid. macOS limits shared-memory names to 31 bytes; the longest form here is
 * 22 bytes plus the NUL.
 *
 * Backing is shm_open + mmap(MAP_SHARED). macOS specifics: ftruncate sizes an
 * object exactly once (done at create, before the header is published) and
 * read() does not work on the descriptor, so everything is inspected through
 * the mapping. On Linux with glibc older than 2.34 the final link also needs
 * -lrt.
 *
 * Handles are indexes into a fixed, per-process table and never cross a
 * process boundary. 0 means "no handle"; a negative result is one of the
 * MCBOT_SHM_* codes below, never a raw OS errno.
 */

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>

/* Identifies a BloodCraft channel: 'M' 'C' 'B' 'C'. The Phase 0 skeleton ring
 * had no magic, so an old segment can never be mistaken for this one. */
#define MCBOT_SHM_MAGIC 0x4D434243u

/* Sharing ABI revision of the channel layout below. */
#define MCBOT_SHM_ABI_VERSION 1

/* Fixed header size in bytes; the payload starts here. */
#define MCBOT_SHM_HEADER_BYTES 320

/* Largest accepted ring, in 8-byte slots (8 MiB per ring). */
#define MCBOT_SHM_MAX_SLOTS 1048576

/* Sanity cap on one segment (header plus both rings). */
#define MCBOT_SHM_MAX_SEGMENT_BYTES 16777536

/* Ring selection. */
#define MCBOT_SHM_RING_OBS 0
#define MCBOT_SHM_RING_ACT 1

/* What a wait is waiting for. */
#define MCBOT_SHM_WAIT_READY 0
#define MCBOT_SHM_WAIT_SPACE 1

/* Field selectors for mcbot_shm_offset(). */
#define MCBOT_SHM_FIELD_MAGIC 0
#define MCBOT_SHM_FIELD_ABI_VERSION 1
#define MCBOT_SHM_FIELD_HEADER_BYTES 2
#define MCBOT_SHM_FIELD_OBS_SLOTS 3
#define MCBOT_SHM_FIELD_ACT_SLOTS 4
#define MCBOT_SHM_FIELD_SEGMENT_BYTES 5
#define MCBOT_SHM_FIELD_OBS_OFFSET 6
#define MCBOT_SHM_FIELD_ACT_OFFSET 7
#define MCBOT_SHM_FIELD_FLAGS 8
#define MCBOT_SHM_FIELD_OBS_HEAD 9
#define MCBOT_SHM_FIELD_OBS_TAIL 10
#define MCBOT_SHM_FIELD_ACT_HEAD 11
#define MCBOT_SHM_FIELD_ACT_TAIL 12

/* Byte offsets, mirrored by the Python peer and checked by _Static_assert. */
#define MCBOT_SHM_OFF_MAGIC 0
#define MCBOT_SHM_OFF_ABI_VERSION 4
#define MCBOT_SHM_OFF_HEADER_BYTES 6
#define MCBOT_SHM_OFF_OBS_SLOTS 8
#define MCBOT_SHM_OFF_ACT_SLOTS 12
#define MCBOT_SHM_OFF_SEGMENT_BYTES 16
#define MCBOT_SHM_OFF_OBS_OFFSET 24
#define MCBOT_SHM_OFF_ACT_OFFSET 32
#define MCBOT_SHM_OFF_FLAGS 40
#define MCBOT_SHM_OFF_OWNER_PID 44
#define MCBOT_SHM_OFF_RESERVED1 48
#define MCBOT_SHM_OFF_RESERVED2 56
#define MCBOT_SHM_OFF_OBS_HEAD 64
#define MCBOT_SHM_OFF_OBS_TAIL 128
#define MCBOT_SHM_OFF_ACT_HEAD 192
#define MCBOT_SHM_OFF_ACT_TAIL 256

/* Result codes shared with the Blood side. */
#define MCBOT_SHM_OK 0
#define MCBOT_SHM_FULL (-1)
#define MCBOT_SHM_EMPTY (-2)
#define MCBOT_SHM_BAD_HANDLE (-3)
#define MCBOT_SHM_BAD_ARGUMENT (-4)
#define MCBOT_SHM_NO_SEGMENT (-5)
#define MCBOT_SHM_BAD_MAGIC (-6)
#define MCBOT_SHM_BAD_VERSION (-7)
#define MCBOT_SHM_BAD_SIZE (-8)
#define MCBOT_SHM_IO (-9)
#define MCBOT_SHM_WRONG_ROLE (-10)
#define MCBOT_SHM_CORRUPT (-11)
#define MCBOT_SHM_NOT_PUBLISHED (-12)
/* create(): the name belongs to a segment whose creator may still be running. */
#define MCBOT_SHM_BUSY (-13)

/* One counter, on its own 64-byte line. */
struct mcbot_shm_counter {
    _Atomic uint64_t value;
    uint8_t pad[56];
};

/* The on-wire header. Only magic and the four counters are ever mutated after
 * create() publishes the segment; everything else is immutable. */
struct mcbot_shm_channel {
    _Atomic uint32_t magic;
    uint16_t abi_version;
    uint16_t header_bytes;
    uint32_t obs_slots;
    uint32_t act_slots;
    uint64_t segment_bytes;
    uint64_t obs_offset;
    uint64_t act_offset;
    uint32_t flags;
    uint32_t owner_pid;
    uint64_t reserved1;
    uint64_t reserved2;
    struct mcbot_shm_counter obs_head;
    struct mcbot_shm_counter obs_tail;
    struct mcbot_shm_counter act_head;
    struct mcbot_shm_counter act_tail;
};

/* The name the specification uses for the channel header. */
typedef struct mcbot_shm_channel McShmChannel;

/* ---- layout contract: C proves it here, Python compares the same numbers --- */
_Static_assert(sizeof(struct mcbot_shm_counter) == 64, "a counter must own one 64-byte line");
_Static_assert(_Alignof(struct mcbot_shm_counter) == 8, "a counter must be 8-byte aligned");
_Static_assert(sizeof(_Atomic uint64_t) == 8, "an atomic u64 counter must be 8 bytes");
_Static_assert(_Alignof(_Atomic uint64_t) == 8, "an atomic u64 counter must be 8-byte aligned");
_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, "64-bit atomics must be lock-free for a cross-process ring");
_Static_assert(ATOMIC_LONG_LOCK_FREE == 2, "64-bit atomics must be lock-free for a cross-process ring");
_Static_assert(sizeof(struct mcbot_shm_channel) == MCBOT_SHM_HEADER_BYTES,
               "McShmChannel must stay exactly MCBOT_SHM_HEADER_BYTES");
_Static_assert(_Alignof(struct mcbot_shm_channel) == 8, "McShmChannel must be 8-byte aligned");
_Static_assert(MCBOT_SHM_HEADER_BYTES % 64 == 0, "the payload must start on a 64-byte line");

_Static_assert(offsetof(struct mcbot_shm_channel, magic) == MCBOT_SHM_OFF_MAGIC, "magic offset");
_Static_assert(offsetof(struct mcbot_shm_channel, abi_version) == MCBOT_SHM_OFF_ABI_VERSION, "abi_version offset");
_Static_assert(offsetof(struct mcbot_shm_channel, header_bytes) == MCBOT_SHM_OFF_HEADER_BYTES, "header_bytes offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_slots) == MCBOT_SHM_OFF_OBS_SLOTS, "obs_slots offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_slots) == MCBOT_SHM_OFF_ACT_SLOTS, "act_slots offset");
_Static_assert(offsetof(struct mcbot_shm_channel, segment_bytes) == MCBOT_SHM_OFF_SEGMENT_BYTES, "segment_bytes offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_offset) == MCBOT_SHM_OFF_OBS_OFFSET, "obs_offset offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_offset) == MCBOT_SHM_OFF_ACT_OFFSET, "act_offset offset");
_Static_assert(offsetof(struct mcbot_shm_channel, flags) == MCBOT_SHM_OFF_FLAGS, "flags offset");
_Static_assert(offsetof(struct mcbot_shm_channel, owner_pid) == MCBOT_SHM_OFF_OWNER_PID, "owner_pid offset");
_Static_assert(offsetof(struct mcbot_shm_channel, reserved1) == MCBOT_SHM_OFF_RESERVED1, "reserved1 offset");
_Static_assert(offsetof(struct mcbot_shm_channel, reserved2) == MCBOT_SHM_OFF_RESERVED2, "reserved2 offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_head) == MCBOT_SHM_OFF_OBS_HEAD, "obs_head offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_tail) == MCBOT_SHM_OFF_OBS_TAIL, "obs_tail offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_head) == MCBOT_SHM_OFF_ACT_HEAD, "act_head offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_tail) == MCBOT_SHM_OFF_ACT_TAIL, "act_tail offset");

/*
 * A token only this process (and whoever it tells) uses: (pid << 32) | salt.
 * create() never replaces a segment whose creator is still alive, so two runs
 * that must not collide need different tokens.
 */
uint64_t mcbot_shm_process_token(uint32_t salt);

/* Creates a segment owned by this process and returns a positive handle, or 0
 * on failure with the reason in mcbot_shm_last_error(). A stale segment left
 * by an aborted run is cleared first. The caller becomes the obs producer and
 * the act consumer. */
uint64_t mcbot_shm_create(uint64_t token, uint64_t obs_slots, uint64_t act_slots);

/* Maps an existing segment and returns a positive handle, or 0 on failure with
 * the reason in mcbot_shm_last_error(): NO_SEGMENT when it is absent,
 * BAD_MAGIC/BAD_VERSION/BAD_SIZE when the header does not match this build.
 * The caller becomes the obs consumer and the act producer. */
uint64_t mcbot_shm_open(uint64_t token);

/* Unmaps the handle; the creator also unlinks the name. Idempotent per handle. */
int32_t mcbot_shm_destroy(int64_t channel);

/* Unlinks a segment by token, for cleanup when no handle is held. */
int32_t mcbot_shm_unlink(uint64_t token);

/* The code of the last create/open failure in this process. */
int32_t mcbot_shm_last_error(void);

/* Pushes one word on a ring this handle produces. MCBOT_SHM_OK, MCBOT_SHM_FULL,
 * MCBOT_SHM_WRONG_ROLE, MCBOT_SHM_CORRUPT or a validation code.
 * 0 is never a valid word: it is what pop() returns for an empty ring. */
int32_t mcbot_shm_push(int64_t channel, int32_t ring, uint64_t value);

/* Pops one word from a ring this handle consumes; 0 when the ring is empty. */
uint64_t mcbot_shm_pop(int64_t channel, int32_t ring);

/* Zero-copy send: the address of the slot the peer will read next, or 0 when
 * the ring is full. The caller writes the word there and then calls
 * mcbot_shm_commit(). */
uint64_t mcbot_shm_reserve(int64_t channel, int32_t ring);

/* Publishes the slot mcbot_shm_reserve() returned: release store of the head. */
int32_t mcbot_shm_commit(int64_t channel, int32_t ring);

/* Zero-copy receive: the address of the next word to consume, or 0 when the
 * ring is empty. The caller reads the word there and then calls
 * mcbot_shm_consume(). */
uint64_t mcbot_shm_next(int64_t channel, int32_t ring);

/* Retires the slot mcbot_shm_next() returned: release store of the tail. */
int32_t mcbot_shm_consume(int64_t channel, int32_t ring);

/* 1 when the consumed ring has a word, 0 when it is empty, <0 on error. */
int32_t mcbot_shm_ready(int64_t channel, int32_t ring);

/* Waits up to timeout_ms for a ring to become ready (MCBOT_SHM_WAIT_READY) or
 * to have room (MCBOT_SHM_WAIT_SPACE). 1 when the condition holds, 0 when the
 * timeout expired, <0 on error. Never waits forever. */
int32_t mcbot_shm_wait(int64_t channel, int32_t ring, int32_t what, uint64_t timeout_ms);

/* Slot count of a ring, from the geometry validated at create/open. */
uint64_t mcbot_shm_capacity(int64_t channel, int32_t ring);

/* Handles live in this process. */
uint64_t mcbot_shm_live_channels(void);

/* Revalidates a handle against its live header: MCBOT_SHM_OK or a code. */
int32_t mcbot_shm_status(int64_t channel);

/* Address of the mapping base, for a peer that has to look at the header
 * itself (the negative tests tamper with a live one through this). 0 on a bad
 * handle. Everything else in this interface works through it, never around it. */
uint64_t mcbot_shm_base_address(int64_t channel);

/* Layout introspection, so a second implementation can compare the numbers
 * this build was compiled with. */
uint32_t mcbot_shm_magic(void);
uint32_t mcbot_shm_channel_abi_version(void);
uint64_t mcbot_shm_header_bytes(void);
uint64_t mcbot_shm_channel_size(void);
int64_t mcbot_shm_offset(int32_t field);

#endif /* MCBOT_SHM_H */

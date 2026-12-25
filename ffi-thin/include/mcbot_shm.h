#ifndef MCBOT_SHM_H
#define MCBOT_SHM_H

/*
 * mcbot_shm: one versioned channel (McShmChannel) in a POSIX shared-memory
 * segment, mapped by two OS processes.
 *
 *   Blood core (creator)                 policy peer (Python)
 *   obs producer  ---- McObservationFrame ---->  obs consumer
 *   act consumer  <---- McActionFrame --------   act producer
 *
 * The channel is two lock-free single-producer/single-consumer rings of
 * fixed-size frames, plus one sequence-locked control block the core writes
 * and both processes read. Every field is a 64-bit word whose meaning and
 * fixed-point scale are stated below; the layout is proven with
 * _Static_assert, and the Python mirror in tests/shm-poc is compared against
 * the numbers this build reports (make shm-contract).
 *
 * ===========================================================================
 * MAGIC, VERSION AND SIZE
 * ===========================================================================
 *
 *   magic          'M' 'C' 'B' '2' - identifies the channel layout family. The
 *                  Legacy v1 word-only format used 'M' 'C' 'B' 'C' and is
 *                  refused with MCBOT_SHM_BAD_MAGIC, never reinterpreted.
 *   abi_version    MCBOT_SHM_ABI_VERSION, the revision of this layout.
 *   header_bytes   MCBOT_SHM_HEADER_BYTES, the offset of the obs payload.
 *
 * A peer whose magic, abi_version or header_bytes disagree with its own build
 * is refused at open() with BAD_MAGIC / BAD_VERSION; geometry that disagrees
 * with segment_bytes is refused with BAD_SIZE. Nothing is guessed or
 * downgraded: a mismatched header is an error, not a compatibility mode.
 *
 * ===========================================================================
 * HEADER LAYOUT (MCBOT_SHM_HEADER_BYTES = 384)
 * ===========================================================================
 *
 *   offset  size  word  field
 *        0     4     -  magic             _Atomic uint32_t, published last
 *        4     2     -  abi_version       MCBOT_SHM_ABI_VERSION
 *        6     2     -  header_bytes      MCBOT_SHM_HEADER_BYTES
 *        8     4     -  obs_slots         obs ring capacity, in frames
 *       12     4     -  act_slots         act ring capacity, in frames
 *       16     8     -  segment_bytes     whole mapping, header included
 *       24     8     -  obs_offset        byte offset of the obs ring payload
 *       32     8     -  act_offset        byte offset of the act ring payload
 *       40     4     -  flags             reserved, 0 today
 *       44     4     -  owner_pid         _Atomic uint32_t, creator pid; a
 *                                           reclaiming create() holds it
 *                                           with its own pid until it unlinks
 *       48     8     -  reserved1
 *       56     8     -  reserved2
 *       64    64     -  obs_head          _Atomic u64 on its own line
 *      128    64     -  obs_tail          _Atomic u64 on its own line
 *      192    64     -  act_head          _Atomic u64 on its own line
 *      256    64     -  act_tail          _Atomic u64 on its own line
 *      320    64     0  control.seq       _Atomic u64, sequence-lock counter
 *      328     8     1  control.heartbeat      core heartbeat tick
 *      336     8     2  control.heartbeat_ms   monotonic ms of that tick
 *      344     8     3  control.policy_seq     last seq answered in time
 *      352     8     4  control.policy_ms      monotonic ms of that answer
 *      360     8     5  control.policy_count   actions accepted in time
 *      368     8     6  control.default_count  ticks that used the safe default
 *      376     8     7  control.stale_count    actions dropped as late
 *      384          -  payload: the obs ring, then the act ring at act_offset
 *
 * Every counter and the control block own their 64-byte lines, so a producer
 * bumping its head can never false-share with the consumer advancing its tail
 * or with the core writing its heartbeat.
 *
 * ===========================================================================
 * RING ORDERING (this is the part that must not be hand-waved)
 * ===========================================================================
 *
 * C peers use C11 atomics. A producer fills every word of the slot it reserved
 * with relaxed 64-bit stores and then publishes the slot with a
 * memory_order_release store to its head counter. A consumer reads that head
 * counter with a memory_order_acquire load before touching the slot, and
 * advances its tail counter with a memory_order_release store. Relaxed body +
 * release publish + acquire observe is the whole SPSC hand-off: a consumer that
 * sees the new head also sees every word the producer wrote before it.
 *
 * arm64 is weakly ordered and Python has no atomics, so a Python peer never
 * loads or stores a counter itself. It calls mcbot_shm_produce_reserve(),
 * mcbot_shm_produce_address(), mcbot_shm_produce_commit(),
 * mcbot_shm_consume_ready(), mcbot_shm_consume_address(),
 * mcbot_shm_consume_release() and mcbot_shm_wait(): the acquire and release
 * happen inside this C code, on the same counters, with the same orderings the
 * C peers use. Only the frame body is touched from Python, through the address
 * those calls return, so the body stays zero-copy: no buffer, no serialisation
 * and no syscall per word. An aligned 64-bit load or store is single-copy
 * atomic on arm64 and x86-64, and the C call boundary is the compiler barrier
 * on both sides of it.
 *
 * ===========================================================================
 * THE SEQUENCE LOCK (control block, words 0..7 at offset 320)
 * ===========================================================================
 *
 * The control block is a single-writer sequence lock ("seqlock"): the creator
 * (the core) is the only writer, the peer only ever reads.
 *
 *   writer                                 reader (mcbot_shm_control_get /
 *                                           mcbot_shm_control_snapshot)
 *   seq <- odd  (relaxed + release fence)  s1 <- seq (acquire load)
 *   write the fields (relaxed stores)      if s1 odd: retry
 *   seq <- even (release store)            read the fields (relaxed loads)
 *                                          acquire fence
 *                                          s2 <- seq (relaxed load)
 *                                          s1 == s2 and even: the snapshot is
 *                                          consistent; otherwise retry
 *
 * A reader never blocks the writer and never retries for ever: the read
 * helpers give up after a bounded number of attempts. The core updates this
 * block through mcbot_shm_heartbeat() and mcbot_shm_control_begin/put/commit,
 * so a heartbeat and the policy counters it belongs with are one consistent
 * snapshot even while the peer reads.
 *
 * ===========================================================================
 * FRAME LAYOUT: every field is one 64-bit word
 * ===========================================================================
 *
 * A frame is an array of u64 words. Word n of a slot lives at byte offset
 * 8 * n inside that slot, which is why C and Blood can address a frame by
 * word index and Python can mirror it with a ctypes Structure of uint64
 * fields: there is no packing, no padding hole and no endianness question for
 * any field narrower than 64 bits. Signed fields carry fixed-point values in
 * milli-units (MCBOT_SHM_UNITS_PER_BLOCK / _PER_DEGREE / _PER_UNIT = 1000), so
 * both sides convert with integer arithmetic only.
 *
 * The word index macros (MCBOT_SHM_OBS_WORD_*, MCBOT_SHM_ACT_WORD_*) are the
 * contract the Blood side uses; mc_core.blood repeats them and
 * tests/shm-poc/test_contract.py refuses drift between the three copies.
 *
 * ---- McObservationFrame (MCBOT_SHM_OBS_WORDS = 152, 1216 bytes) -----------
 *
 *   word  field              type    meaning
 *      0  seq              u64     observation sequence, 1, 2, 3 ... per channel
 *      1  tick_ms          u64     core monotonic ms at this tick
 *                               (mcbot_shm_monotonic_ms, CLOCK_MONOTONIC)
 *   -- own state ------------------------------------------------------------
 *      2  pos_x            i64     feet position, milli-blocks
 *      3  pos_y            i64
 *      4  pos_z            i64
 *      5  yaw_milli        i64     [-180000, 180000], milli-degrees
 *      6  pitch_milli      i64     [-90000, 90000], milli-degrees
 *      7  vel_x            i64     velocity, milli-blocks per tick
 *      8  vel_y            i64
 *      9  vel_z            i64
 *     10  health_milli     i64     0 .. 20000 (20 health points)
 *     11  hunger_milli     i64     0 .. 20000
 *     12  own_flags        u64     MCBOT_SHM_OWN_*
 *     13  dimension        u64     dimension id
 *   -- counts (what the arrays below hold) ----------------------------------
 *     14  entity_count     u64     0 .. MCBOT_SHM_OBS_ENTITIES
 *     15  cluster_count    u64     0 .. MCBOT_SHM_OBS_CLUSTERS
 *     16  goal_dims        u64     0 .. MCBOT_SHM_OBS_EMBEDDING_DIMS
 *     17  goal_hash        u64     hash of the goal spec this embedding is for
 *   -- Top-K goal embedding -------------------------------------------------
 *     18  goal_embedding   i64[16] milli-units, first goal_dims entries valid
 *   -- nearby entities (Top-K nearest, sorted by distance_milli) ------------
 *     34  entities         McEntity[8], 8 words each:
 *                             +0 id             u64
 *                             +1 kind           i64  entity type id
 *                             +2 flags          u64  MCBOT_SHM_ENTITY_*
 *                             +3 pos_x          i64  milli-blocks
 *                             +4 pos_y          i64
 *                             +5 pos_z          i64
 *                             +6 distance_milli i64  horizontal distance to the bot
 *                             +7 health_milli   i64
 *   -- Top-K particle clusters ----------------------------------------------
 *     98  clusters         McCluster[8], 6 words each:
 *                             +0 center_x    i64  milli-blocks
 *                             +1 center_y    i64
 *                             +2 center_z    i64
 *                             +3 weight      u64  particles in the cluster
 *                             +4 kind        u64  dominant particle id
 *                             +5 score_milli i64  0 .. 1000 priority
 *    146  reserved         u64[6], always zero: the core clears all six
 *
 * ---- McActionFrame (MCBOT_SHM_ACT_WORDS = 16, 128 bytes) ------------------
 *
 *   word  field                 type  meaning
 *      0  seq                 u64   the observation seq this action answers
 *      1  tick_ms             u64   policy monotonic clock at decision time
 *   -- movement -------------------------------------------------------------
 *      2  move_forward_milli  i64   [-1000, 1000] of full stride
 *      3  move_strafe_milli   i64   [-1000, 1000] of full stride
 *   -- view -----------------------------------------------------------------
 *      4  look_yaw_milli      i64   relative yaw delta, milli-degrees
 *      5  look_pitch_milli    i64   relative pitch delta, milli-degrees
 *   -- keys and intent ------------------------------------------------------
 *      6  buttons             u64   MCBOT_SHM_BUTTON_* bits
 *      7  action_code         u64   MCBOT_SHM_ACTION_*
 *      8  flags               u64   MCBOT_SHM_ACTION_FLAG_*
 *      9  hotbar_slot         u64   0 .. 8
 *     10  target_entity       u64   entity id, 0 when none
 *     11  target_x            i64   target block, milli-blocks, 0 when none
 *     12  target_y            i64
 *     13  target_z            i64
 *     14  reserved            u64[2], zero today
 *
 * ---- The safe default action ---------------------------------------------
 *
 * When the policy misses its deadline the core applies, instead of a policy
 * action, the safe default: action_code MCBOT_SHM_ACTION_NONE, flags
 * MCBOT_SHM_ACTION_FLAG_SAFE_DEFAULT, zero movement, zero look delta, no
 * buttons held, no target. "Do nothing this tick" is the only action that can
 * never break a block, walk into lava or attack an ally, and the core keeps
 * heartbeating through it: the timeout costs one tick, never liveness.
 *
 * ===========================================================================
 * GUARANTEES AND NON-GUARANTEES
 * ===========================================================================
 *
 * Guaranteed:
 *   - one producer and one consumer per direction; every field is one aligned
 *     64-bit word, so no field is ever torn, and a slot is never read before
 *     the counter that publishes it is visible;
 *   - thread-safe process handle table: distinct channels operate on independent
 *     per-slot locks without cross-channel contention, destroy() waits for any
 *     in-flight wait() before unmapping, and mcbot_shm_last_error() is
 *     thread-local;
 *   - zero-copy: both processes read and write the same mapped bytes;
 *   - bounded waiting: every wait takes a millisecond timeout and returns 0
 *     when it expires, so no caller has to busy-loop without a limit;
 *   - bounded sequence-lock reads: a snapshot gives up rather than spin;
 *   - the creator owns the name: it unlinks on destroy, and create() replaces
 *     a stale segment only when the recorded creator is provably gone, with an
 *     atomic claim on owner_pid so two concurrent create() calls cannot both
 *     win; a live or unknown owner is MCBOT_SHM_BUSY, never a silent takeover.
 *     The claim writes the claimer's own pid into owner_pid, so a claimer that
 *     dies before its unlink leaves a recorded owner a later create() can
 *     claim in turn rather than an unknown value that blocks the name forever;
 *     the unlink itself runs only while the name still carries that claim
 *     marker, so a reclaim can never remove a segment another creator
 *     published under the same name. A creator that created a segment and then
 *     exited has left an abandoned name like any other: the next create()
 *     claims and replaces it, which is one creator after another, not two at
 *     once.
 *     owner_pid is read as untrusted input and used only inside 1..INT32_MAX:
 *     0, a value that would be a negative pid_t, or anything above the range is
 *     treated as a live owner - no kill() is issued for it and the segment is
 *     not reclaimed - so a tampered owner_pid can never signal a process.
 *
 * NOT guaranteed:
 *   - more than one producer or one consumer per direction: the counters are
 *     plain SPSC exchange, not multi-writer safe;
 *   - crash atomicity of a frame body: a peer dying mid-write leaves whatever
 *     it wrote. Its slot is never published, and the counters stay consistent;
 *   - a pid that has been reused by an unrelated process: create() sees a live
 *     owner and returns BUSY, so cleanup needs an explicit mcbot_shm_unlink();
 *   - durability across reboot: the segment lives in RAM;
 *   - trust in the shared header: the capacities, offsets and segment size are
 *     validated once at create/open, cached per process, and the rings take
 *     exactly the geometry that check verified rather than a second read of
 *     the header; the head
 *     and tail counters are treated as untrusted input on every access (a
 *     counter pair that is inconsistent yields MCBOT_SHM_CORRUPT instead of an
 *     out-of-bounds access). Caching and validation make a corrupted header an
 *     error, not a security boundary: a third process that maps the segment
 *     and ignores the protocol can still corrupt the payload bytes.
 *
 * Naming: the object is /mcb2_<16 hex digits of the token>, derived from the
 * token alone, so creator and peer compute the same name without sharing a
 * pid. macOS limits shared-memory names to 31 bytes; the longest form here is
 * 22 bytes plus the NUL.
 *
 * Backing is shm_open + mmap(MAP_SHARED). macOS specifics: ftruncate sizes an
 * object exactly once (done at create, before the header is published) and
 * read() does not work on the descriptor, so everything is inspected through
 * the mapping. On Linux with glibc older than 2.34 shm_open lives in librt, so
 * the final link also needs -lrt.
 */

#include <stdatomic.h>
#include <stddef.h>
#include <stdint.h>

/* Identifies this channel layout family: 'M' 'C' 'B' '2'. The legacy v1
 * word-only skeleton used 'M' 'C' 'B' 'C' and is refused with BAD_MAGIC. */
#define MCBOT_SHM_MAGIC 0x4D434232u

/* Sharing ABI revision of the channel layout below. */
#define MCBOT_SHM_ABI_VERSION 1

/* Fixed header size in bytes; the payload starts here. */
#define MCBOT_SHM_HEADER_BYTES 384

/* Largest accepted ring, in frames. */
#define MCBOT_SHM_MAX_SLOTS 1048576

/* Sanity cap on one segment: header plus two full rings of 1216- and
 * 128-byte frames. _Static_assert proves this is that arithmetic. */
#define MCBOT_SHM_MAX_SEGMENT_BYTES 1409286528u

/* Ring selection. */
#define MCBOT_SHM_RING_OBS 0
#define MCBOT_SHM_RING_ACT 1

/* What a wait is waiting for. */
#define MCBOT_SHM_WAIT_READY 0
#define MCBOT_SHM_WAIT_SPACE 1

/* Fixed-point scales of the frame fields. */
#define MCBOT_SHM_UNITS_PER_BLOCK 1000
#define MCBOT_SHM_UNITS_PER_DEGREE 1000
#define MCBOT_SHM_UNITS_PER_UNIT 1000

/* Top-K sizes of the observation frame. */
#define MCBOT_SHM_OBS_ENTITIES 8u
#define MCBOT_SHM_OBS_CLUSTERS 8u
#define MCBOT_SHM_OBS_EMBEDDING_DIMS 16u
#define MCBOT_SHM_OBS_RESERVED_WORDS 6u
#define MCBOT_SHM_OBS_ENTITY_WORDS 8u
#define MCBOT_SHM_OBS_CLUSTER_WORDS 6u
#define MCBOT_SHM_OBS_WORDS 152u
#define MCBOT_SHM_ACT_RESERVED_WORDS 2u
#define MCBOT_SHM_ACT_WORDS 16u

/* Word indexes of McObservationFrame. */
#define MCBOT_SHM_OBS_WORD_SEQ 0u
#define MCBOT_SHM_OBS_WORD_TICK_MS 1u
#define MCBOT_SHM_OBS_WORD_POS_X 2u
#define MCBOT_SHM_OBS_WORD_POS_Y 3u
#define MCBOT_SHM_OBS_WORD_POS_Z 4u
#define MCBOT_SHM_OBS_WORD_YAW_MILLI 5u
#define MCBOT_SHM_OBS_WORD_PITCH_MILLI 6u
#define MCBOT_SHM_OBS_WORD_VEL_X 7u
#define MCBOT_SHM_OBS_WORD_VEL_Y 8u
#define MCBOT_SHM_OBS_WORD_VEL_Z 9u
#define MCBOT_SHM_OBS_WORD_HEALTH_MILLI 10u
#define MCBOT_SHM_OBS_WORD_HUNGER_MILLI 11u
#define MCBOT_SHM_OBS_WORD_OWN_FLAGS 12u
#define MCBOT_SHM_OBS_WORD_DIMENSION 13u
#define MCBOT_SHM_OBS_WORD_ENTITY_COUNT 14u
#define MCBOT_SHM_OBS_WORD_CLUSTER_COUNT 15u
#define MCBOT_SHM_OBS_WORD_GOAL_DIMS 16u
#define MCBOT_SHM_OBS_WORD_GOAL_HASH 17u
#define MCBOT_SHM_OBS_WORD_GOAL_EMBEDDING 18u
#define MCBOT_SHM_OBS_WORD_ENTITIES 34u
#define MCBOT_SHM_OBS_WORD_CLUSTERS 98u
#define MCBOT_SHM_OBS_WORD_RESERVED 146u

/* Word indexes of McActionFrame. */
#define MCBOT_SHM_ACT_WORD_SEQ 0u
#define MCBOT_SHM_ACT_WORD_TICK_MS 1u
#define MCBOT_SHM_ACT_WORD_MOVE_FORWARD_MILLI 2u
#define MCBOT_SHM_ACT_WORD_MOVE_STRAFE_MILLI 3u
#define MCBOT_SHM_ACT_WORD_LOOK_YAW_MILLI 4u
#define MCBOT_SHM_ACT_WORD_LOOK_PITCH_MILLI 5u
#define MCBOT_SHM_ACT_WORD_BUTTONS 6u
#define MCBOT_SHM_ACT_WORD_ACTION_CODE 7u
#define MCBOT_SHM_ACT_WORD_FLAGS 8u
#define MCBOT_SHM_ACT_WORD_HOTBAR_SLOT 9u
#define MCBOT_SHM_ACT_WORD_TARGET_ENTITY 10u
#define MCBOT_SHM_ACT_WORD_TARGET_X 11u
#define MCBOT_SHM_ACT_WORD_TARGET_Y 12u
#define MCBOT_SHM_ACT_WORD_TARGET_Z 13u
#define MCBOT_SHM_ACT_WORD_RESERVED 14u

/* Own-state bits (McObservationFrame.own_flags). */
#define MCBOT_SHM_OWN_ON_GROUND (1u << 0)
#define MCBOT_SHM_OWN_IN_WATER (1u << 1)
#define MCBOT_SHM_OWN_IN_LAVA (1u << 2)
#define MCBOT_SHM_OWN_SNEAKING (1u << 3)
#define MCBOT_SHM_OWN_SPRINTING (1u << 4)
#define MCBOT_SHM_OWN_DEAD (1u << 5)

/* Entity bits (McEntity.flags). */
#define MCBOT_SHM_ENTITY_HOSTILE (1u << 0)
#define MCBOT_SHM_ENTITY_VISIBLE (1u << 1)
#define MCBOT_SHM_ENTITY_PLAYER (1u << 2)

/* Key bits (McActionFrame.buttons). */
#define MCBOT_SHM_BUTTON_JUMP (1u << 0)
#define MCBOT_SHM_BUTTON_SNEAK (1u << 1)
#define MCBOT_SHM_BUTTON_SPRINT (1u << 2)
#define MCBOT_SHM_BUTTON_ATTACK (1u << 3)
#define MCBOT_SHM_BUTTON_USE (1u << 4)
#define MCBOT_SHM_BUTTON_INVENTORY (1u << 5)
#define MCBOT_SHM_BUTTON_DROP (1u << 6)
#define MCBOT_SHM_BUTTON_SWAP (1u << 7)

/* Action codes (McActionFrame.action_code). */
#define MCBOT_SHM_ACTION_NONE 0u
#define MCBOT_SHM_ACTION_WALK 1u
#define MCBOT_SHM_ACTION_JUMP 2u
#define MCBOT_SHM_ACTION_BREAK 3u
#define MCBOT_SHM_ACTION_PLACE 4u
#define MCBOT_SHM_ACTION_ATTACK 5u
#define MCBOT_SHM_ACTION_USE 6u
#define MCBOT_SHM_ACTION_LOOK 7u
#define MCBOT_SHM_ACTION_SWIM 8u
#define MCBOT_SHM_ACTION_RESPAWN 9u

/* Action flags (McActionFrame.flags). */
#define MCBOT_SHM_ACTION_FLAG_NONE 0u
#define MCBOT_SHM_ACTION_FLAG_SAFE_DEFAULT (1u << 0)

/* Control-block field selectors for mcbot_shm_control_get/put. */
#define MCBOT_SHM_CONTROL_SEQ 0u
#define MCBOT_SHM_CONTROL_HEARTBEAT 1u
#define MCBOT_SHM_CONTROL_HEARTBEAT_MS 2u
#define MCBOT_SHM_CONTROL_POLICY_SEQ 3u
#define MCBOT_SHM_CONTROL_POLICY_MS 4u
#define MCBOT_SHM_CONTROL_POLICY_COUNT 5u
#define MCBOT_SHM_CONTROL_DEFAULT_COUNT 6u
#define MCBOT_SHM_CONTROL_STALE_COUNT 7u
#define MCBOT_SHM_CONTROL_WORDS 8u

/* Field selectors for mcbot_shm_offset() (the channel header). */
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
#define MCBOT_SHM_FIELD_OWNER_PID 13
#define MCBOT_SHM_FIELD_RESERVED1 14
#define MCBOT_SHM_FIELD_RESERVED2 15
#define MCBOT_SHM_FIELD_CONTROL_SEQ 16
#define MCBOT_SHM_FIELD_HEARTBEAT 17
#define MCBOT_SHM_FIELD_HEARTBEAT_MS 18
#define MCBOT_SHM_FIELD_POLICY_SEQ 19
#define MCBOT_SHM_FIELD_POLICY_MS 20
#define MCBOT_SHM_FIELD_POLICY_COUNT 21
#define MCBOT_SHM_FIELD_DEFAULT_COUNT 22
#define MCBOT_SHM_FIELD_STALE_COUNT 23

/* Field selectors for mcbot_shm_observation_offset(). */
#define MCBOT_SHM_OBS_FIELD_SEQ 0u
#define MCBOT_SHM_OBS_FIELD_TICK_MS 1u
#define MCBOT_SHM_OBS_FIELD_POS_X 2u
#define MCBOT_SHM_OBS_FIELD_POS_Y 3u
#define MCBOT_SHM_OBS_FIELD_POS_Z 4u
#define MCBOT_SHM_OBS_FIELD_YAW_MILLI 5u
#define MCBOT_SHM_OBS_FIELD_PITCH_MILLI 6u
#define MCBOT_SHM_OBS_FIELD_VEL_X 7u
#define MCBOT_SHM_OBS_FIELD_VEL_Y 8u
#define MCBOT_SHM_OBS_FIELD_VEL_Z 9u
#define MCBOT_SHM_OBS_FIELD_HEALTH_MILLI 10u
#define MCBOT_SHM_OBS_FIELD_HUNGER_MILLI 11u
#define MCBOT_SHM_OBS_FIELD_OWN_FLAGS 12u
#define MCBOT_SHM_OBS_FIELD_DIMENSION 13u
#define MCBOT_SHM_OBS_FIELD_ENTITY_COUNT 14u
#define MCBOT_SHM_OBS_FIELD_CLUSTER_COUNT 15u
#define MCBOT_SHM_OBS_FIELD_GOAL_DIMS 16u
#define MCBOT_SHM_OBS_FIELD_GOAL_HASH 17u
#define MCBOT_SHM_OBS_FIELD_GOAL_EMBEDDING 18u
#define MCBOT_SHM_OBS_FIELD_ENTITIES 19u
#define MCBOT_SHM_OBS_FIELD_CLUSTERS 20u
#define MCBOT_SHM_OBS_FIELD_RESERVED 21u
#define MCBOT_SHM_OBS_FIELD_ENTITY_STRIDE 22u /* sizeof(McEntity), not an offset in a frame */
#define MCBOT_SHM_OBS_FIELD_CLUSTER_STRIDE 23u /* sizeof(McCluster), not an offset in a frame */

/* Field selectors for mcbot_shm_action_offset(). */
#define MCBOT_SHM_ACT_FIELD_SEQ 0u
#define MCBOT_SHM_ACT_FIELD_TICK_MS 1u
#define MCBOT_SHM_ACT_FIELD_MOVE_FORWARD_MILLI 2u
#define MCBOT_SHM_ACT_FIELD_MOVE_STRAFE_MILLI 3u
#define MCBOT_SHM_ACT_FIELD_LOOK_YAW_MILLI 4u
#define MCBOT_SHM_ACT_FIELD_LOOK_PITCH_MILLI 5u
#define MCBOT_SHM_ACT_FIELD_BUTTONS 6u
#define MCBOT_SHM_ACT_FIELD_ACTION_CODE 7u
#define MCBOT_SHM_ACT_FIELD_FLAGS 8u
#define MCBOT_SHM_ACT_FIELD_HOTBAR_SLOT 9u
#define MCBOT_SHM_ACT_FIELD_TARGET_ENTITY 10u
#define MCBOT_SHM_ACT_FIELD_TARGET_X 11u
#define MCBOT_SHM_ACT_FIELD_TARGET_Y 12u
#define MCBOT_SHM_ACT_FIELD_TARGET_Z 13u
#define MCBOT_SHM_ACT_FIELD_RESERVED 14u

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
/* create(): the name belongs to a segment whose creator may still be running
 * or whose owner cannot be proven gone. */
#define MCBOT_SHM_BUSY (-13)

/* One counter, on its own 64-byte line. */
struct mcbot_shm_counter {
    _Atomic uint64_t value;
    uint8_t pad[56];
};

/* The sequence-locked control block. The creator is its only writer and
 * touches it through mcbot_shm_heartbeat() or mcbot_shm_control_begin/put/
 * commit; every reader goes through mcbot_shm_control_get/snapshot. */
struct mcbot_shm_control {
    _Atomic uint64_t seq;
    _Atomic uint64_t heartbeat;
    _Atomic uint64_t heartbeat_ms;
    _Atomic uint64_t policy_seq;
    _Atomic uint64_t policy_ms;
    _Atomic uint64_t policy_count;
    _Atomic uint64_t default_count;
    _Atomic uint64_t stale_count;
};

/* The on-wire header. Only magic, owner_pid, the four counters and the
 * control block are ever mutated after create() publishes the segment;
 * everything else is immutable. */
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
    _Atomic uint32_t owner_pid;
    uint64_t reserved1;
    uint64_t reserved2;
    struct mcbot_shm_counter obs_head;
    struct mcbot_shm_counter obs_tail;
    struct mcbot_shm_counter act_head;
    struct mcbot_shm_counter act_tail;
    struct mcbot_shm_control control;
};

/* The name the specification uses for the channel header. */
typedef struct mcbot_shm_channel McShmChannel;

/* One nearby entity inside McObservationFrame (8 words). */
struct mcbot_shm_entity {
    uint64_t id;
    int64_t kind;
    uint64_t flags;
    int64_t pos_x;
    int64_t pos_y;
    int64_t pos_z;
    int64_t distance_milli;
    int64_t health_milli;
};

/* One particle cluster inside McObservationFrame (6 words). */
struct mcbot_shm_cluster {
    int64_t center_x;
    int64_t center_y;
    int64_t center_z;
    uint64_t weight;
    uint64_t kind;
    int64_t score_milli;
};

/* The observation frame the core publishes on the obs ring (152 words). */
struct mcbot_shm_observation {
    uint64_t seq;
    uint64_t tick_ms;
    int64_t pos_x;
    int64_t pos_y;
    int64_t pos_z;
    int64_t yaw_milli;
    int64_t pitch_milli;
    int64_t vel_x;
    int64_t vel_y;
    int64_t vel_z;
    int64_t health_milli;
    int64_t hunger_milli;
    uint64_t own_flags;
    uint64_t dimension;
    uint64_t entity_count;
    uint64_t cluster_count;
    uint64_t goal_dims;
    uint64_t goal_hash;
    int64_t goal_embedding[MCBOT_SHM_OBS_EMBEDDING_DIMS];
    struct mcbot_shm_entity entities[MCBOT_SHM_OBS_ENTITIES];
    struct mcbot_shm_cluster clusters[MCBOT_SHM_OBS_CLUSTERS];
    uint64_t reserved[MCBOT_SHM_OBS_RESERVED_WORDS];
};

/* The action frame the policy publishes on the act ring (16 words). */
struct mcbot_shm_action {
    uint64_t seq;
    uint64_t tick_ms;
    int64_t move_forward_milli;
    int64_t move_strafe_milli;
    int64_t look_yaw_milli;
    int64_t look_pitch_milli;
    uint64_t buttons;
    uint64_t action_code;
    uint64_t flags;
    uint64_t hotbar_slot;
    uint64_t target_entity;
    int64_t target_x;
    int64_t target_y;
    int64_t target_z;
    uint64_t reserved[MCBOT_SHM_ACT_RESERVED_WORDS];
};

/* The names the specification uses for the two frames. */
typedef struct mcbot_shm_observation McObservationFrame;
typedef struct mcbot_shm_action McActionFrame;

/* ---- layout contract: C proves it here, Python and Blood mirror it ------- */
_Static_assert(sizeof(struct mcbot_shm_counter) == 64, "a counter must own one 64-byte line");
_Static_assert(_Alignof(struct mcbot_shm_counter) == 8, "a counter must be 8-byte aligned");
_Static_assert(sizeof(_Atomic uint64_t) == 8, "an atomic u64 word must be 8 bytes");
_Static_assert(_Alignof(_Atomic uint64_t) == 8, "an atomic u64 word must be 8-byte aligned");
_Static_assert(sizeof(_Atomic uint32_t) == 4, "an atomic u32 word must be 4 bytes");
_Static_assert(ATOMIC_LLONG_LOCK_FREE == 2, "64-bit atomics must be lock-free for a cross-process ring");
_Static_assert(ATOMIC_LONG_LOCK_FREE == 2, "64-bit atomics must be lock-free for a cross-process ring");
_Static_assert(sizeof(struct mcbot_shm_channel) == MCBOT_SHM_HEADER_BYTES,
               "McShmChannel must stay exactly MCBOT_SHM_HEADER_BYTES");
_Static_assert(_Alignof(struct mcbot_shm_channel) == 8, "McShmChannel must be 8-byte aligned");
_Static_assert(MCBOT_SHM_HEADER_BYTES % 64 == 0, "the payload must start on a 64-byte line");
_Static_assert(sizeof(struct mcbot_shm_control) == 64, "the control block is one 64-byte line");
_Static_assert(sizeof(struct mcbot_shm_entity) == 8u * MCBOT_SHM_OBS_ENTITY_WORDS, "entity size");
_Static_assert(sizeof(struct mcbot_shm_cluster) == 8u * MCBOT_SHM_OBS_CLUSTER_WORDS, "cluster size");
_Static_assert(sizeof(struct mcbot_shm_observation) == 8u * MCBOT_SHM_OBS_WORDS, "observation frame size");
_Static_assert(sizeof(struct mcbot_shm_action) == 8u * MCBOT_SHM_ACT_WORDS, "action frame size");

_Static_assert(offsetof(struct mcbot_shm_channel, magic) == 0u, "magic offset");
_Static_assert(offsetof(struct mcbot_shm_channel, abi_version) == 4u, "abi_version offset");
_Static_assert(offsetof(struct mcbot_shm_channel, header_bytes) == 6u, "header_bytes offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_slots) == 8u, "obs_slots offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_slots) == 12u, "act_slots offset");
_Static_assert(offsetof(struct mcbot_shm_channel, segment_bytes) == 16u, "segment_bytes offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_offset) == 24u, "obs_offset offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_offset) == 32u, "act_offset offset");
_Static_assert(offsetof(struct mcbot_shm_channel, flags) == 40u, "flags offset");
_Static_assert(offsetof(struct mcbot_shm_channel, owner_pid) == 44u, "owner_pid offset");
_Static_assert(offsetof(struct mcbot_shm_channel, reserved1) == 48u, "reserved1 offset");
_Static_assert(offsetof(struct mcbot_shm_channel, reserved2) == 56u, "reserved2 offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_head) == 64u, "obs_head offset");
_Static_assert(offsetof(struct mcbot_shm_channel, obs_tail) == 128u, "obs_tail offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_head) == 192u, "act_head offset");
_Static_assert(offsetof(struct mcbot_shm_channel, act_tail) == 256u, "act_tail offset");
_Static_assert(offsetof(struct mcbot_shm_channel, control) == 320u, "control offset");
_Static_assert(offsetof(struct mcbot_shm_control, seq) == 0u, "control.seq offset");
_Static_assert(offsetof(struct mcbot_shm_control, heartbeat) == 8u, "control.heartbeat offset");
_Static_assert(offsetof(struct mcbot_shm_control, heartbeat_ms) == 16u, "control.heartbeat_ms offset");
_Static_assert(offsetof(struct mcbot_shm_control, policy_seq) == 24u, "control.policy_seq offset");
_Static_assert(offsetof(struct mcbot_shm_control, policy_ms) == 32u, "control.policy_ms offset");
_Static_assert(offsetof(struct mcbot_shm_control, policy_count) == 40u, "control.policy_count offset");
_Static_assert(offsetof(struct mcbot_shm_control, default_count) == 48u, "control.default_count offset");
_Static_assert(offsetof(struct mcbot_shm_control, stale_count) == 56u, "control.stale_count offset");

_Static_assert(offsetof(struct mcbot_shm_observation, seq) == 8u * MCBOT_SHM_OBS_WORD_SEQ, "obs seq word");
_Static_assert(offsetof(struct mcbot_shm_observation, tick_ms) == 8u * MCBOT_SHM_OBS_WORD_TICK_MS, "obs tick word");
_Static_assert(offsetof(struct mcbot_shm_observation, pos_x) == 8u * MCBOT_SHM_OBS_WORD_POS_X, "obs pos_x word");
_Static_assert(offsetof(struct mcbot_shm_observation, pos_y) == 8u * MCBOT_SHM_OBS_WORD_POS_Y, "obs pos_y word");
_Static_assert(offsetof(struct mcbot_shm_observation, pos_z) == 8u * MCBOT_SHM_OBS_WORD_POS_Z, "obs pos_z word");
_Static_assert(offsetof(struct mcbot_shm_observation, yaw_milli) == 8u * MCBOT_SHM_OBS_WORD_YAW_MILLI, "obs yaw word");
_Static_assert(offsetof(struct mcbot_shm_observation, pitch_milli) == 8u * MCBOT_SHM_OBS_WORD_PITCH_MILLI,
               "obs pitch word");
_Static_assert(offsetof(struct mcbot_shm_observation, vel_x) == 8u * MCBOT_SHM_OBS_WORD_VEL_X, "obs vel_x word");
_Static_assert(offsetof(struct mcbot_shm_observation, vel_y) == 8u * MCBOT_SHM_OBS_WORD_VEL_Y, "obs vel_y word");
_Static_assert(offsetof(struct mcbot_shm_observation, vel_z) == 8u * MCBOT_SHM_OBS_WORD_VEL_Z, "obs vel_z word");
_Static_assert(offsetof(struct mcbot_shm_observation, health_milli) == 8u * MCBOT_SHM_OBS_WORD_HEALTH_MILLI,
               "obs health word");
_Static_assert(offsetof(struct mcbot_shm_observation, hunger_milli) == 8u * MCBOT_SHM_OBS_WORD_HUNGER_MILLI,
               "obs hunger word");
_Static_assert(offsetof(struct mcbot_shm_observation, own_flags) == 8u * MCBOT_SHM_OBS_WORD_OWN_FLAGS,
               "obs flags word");
_Static_assert(offsetof(struct mcbot_shm_observation, dimension) == 8u * MCBOT_SHM_OBS_WORD_DIMENSION,
               "obs dimension word");
_Static_assert(offsetof(struct mcbot_shm_observation, entity_count) == 8u * MCBOT_SHM_OBS_WORD_ENTITY_COUNT,
               "obs entity_count word");
_Static_assert(offsetof(struct mcbot_shm_observation, cluster_count) == 8u * MCBOT_SHM_OBS_WORD_CLUSTER_COUNT,
               "obs cluster_count word");
_Static_assert(offsetof(struct mcbot_shm_observation, goal_dims) == 8u * MCBOT_SHM_OBS_WORD_GOAL_DIMS,
               "obs goal_dims word");
_Static_assert(offsetof(struct mcbot_shm_observation, goal_hash) == 8u * MCBOT_SHM_OBS_WORD_GOAL_HASH,
               "obs goal_hash word");
_Static_assert(offsetof(struct mcbot_shm_observation, goal_embedding) ==
                   8u * MCBOT_SHM_OBS_WORD_GOAL_EMBEDDING,
               "obs goal_embedding word");
_Static_assert(offsetof(struct mcbot_shm_observation, entities) == 8u * MCBOT_SHM_OBS_WORD_ENTITIES,
               "obs entities word");
_Static_assert(offsetof(struct mcbot_shm_observation, clusters) == 8u * MCBOT_SHM_OBS_WORD_CLUSTERS,
               "obs clusters word");
_Static_assert(offsetof(struct mcbot_shm_observation, reserved) == 8u * MCBOT_SHM_OBS_WORD_RESERVED,
               "obs reserved word");
_Static_assert(offsetof(struct mcbot_shm_observation, goal_embedding) ==
                   8u * (MCBOT_SHM_OBS_WORD_GOAL_HASH + 1u),
               "the embedding must follow goal_hash");
_Static_assert(offsetof(struct mcbot_shm_observation, clusters) ==
                   8u * (MCBOT_SHM_OBS_WORD_ENTITIES + MCBOT_SHM_OBS_ENTITIES * MCBOT_SHM_OBS_ENTITY_WORDS),
               "the clusters must follow the entities");
_Static_assert(MCBOT_SHM_OBS_WORDS == MCBOT_SHM_OBS_WORD_RESERVED + MCBOT_SHM_OBS_RESERVED_WORDS,
               "the observation frame must end with its reserved words");

_Static_assert(offsetof(struct mcbot_shm_action, seq) == 8u * MCBOT_SHM_ACT_WORD_SEQ, "act seq word");
_Static_assert(offsetof(struct mcbot_shm_action, tick_ms) == 8u * MCBOT_SHM_ACT_WORD_TICK_MS, "act tick word");
_Static_assert(offsetof(struct mcbot_shm_action, move_forward_milli) ==
                   8u * MCBOT_SHM_ACT_WORD_MOVE_FORWARD_MILLI,
               "act move_forward word");
_Static_assert(offsetof(struct mcbot_shm_action, move_strafe_milli) ==
                   8u * MCBOT_SHM_ACT_WORD_MOVE_STRAFE_MILLI,
               "act move_strafe word");
_Static_assert(offsetof(struct mcbot_shm_action, look_yaw_milli) == 8u * MCBOT_SHM_ACT_WORD_LOOK_YAW_MILLI,
               "act look_yaw word");
_Static_assert(offsetof(struct mcbot_shm_action, look_pitch_milli) == 8u * MCBOT_SHM_ACT_WORD_LOOK_PITCH_MILLI,
               "act look_pitch word");
_Static_assert(offsetof(struct mcbot_shm_action, buttons) == 8u * MCBOT_SHM_ACT_WORD_BUTTONS, "act buttons word");
_Static_assert(offsetof(struct mcbot_shm_action, action_code) == 8u * MCBOT_SHM_ACT_WORD_ACTION_CODE,
               "act action_code word");
_Static_assert(offsetof(struct mcbot_shm_action, flags) == 8u * MCBOT_SHM_ACT_WORD_FLAGS, "act flags word");
_Static_assert(offsetof(struct mcbot_shm_action, hotbar_slot) == 8u * MCBOT_SHM_ACT_WORD_HOTBAR_SLOT,
               "act hotbar word");
_Static_assert(offsetof(struct mcbot_shm_action, target_entity) == 8u * MCBOT_SHM_ACT_WORD_TARGET_ENTITY,
               "act target_entity word");
_Static_assert(offsetof(struct mcbot_shm_action, target_x) == 8u * MCBOT_SHM_ACT_WORD_TARGET_X, "act target_x word");
_Static_assert(offsetof(struct mcbot_shm_action, target_y) == 8u * MCBOT_SHM_ACT_WORD_TARGET_Y, "act target_y word");
_Static_assert(offsetof(struct mcbot_shm_action, target_z) == 8u * MCBOT_SHM_ACT_WORD_TARGET_Z, "act target_z word");
_Static_assert(offsetof(struct mcbot_shm_action, reserved) == 8u * MCBOT_SHM_ACT_WORD_RESERVED, "act reserved word");
_Static_assert(MCBOT_SHM_ACT_WORDS == MCBOT_SHM_ACT_WORD_RESERVED + MCBOT_SHM_ACT_RESERVED_WORDS,
               "the action frame must end with its reserved words");

_Static_assert((uint64_t)MCBOT_SHM_HEADER_BYTES +
                       (uint64_t)MCBOT_SHM_MAX_SLOTS * 8u * MCBOT_SHM_OBS_WORDS +
                       (uint64_t)MCBOT_SHM_MAX_SLOTS * 8u * MCBOT_SHM_ACT_WORDS ==
                   (uint64_t)MCBOT_SHM_MAX_SEGMENT_BYTES,
               "MCBOT_SHM_MAX_SEGMENT_BYTES must be the geometry of two full rings of frames");

/* The core's monotonic millisecond clock: CLOCK_MONOTONIC in whole
 * milliseconds, 0 only when the clock cannot be read. The core stamps this
 * value into McObservationFrame.tick_ms, control.heartbeat_ms and
 * control.policy_ms, so a peer subtracts two of them to get elapsed time and
 * never reads a tick as a sequence number. */
uint64_t mcbot_shm_monotonic_ms(void);

/*
 * A token only this process (and whoever it tells) uses: (pid << 32) | salt.
 * create() never replaces a segment whose creator is still alive, so two runs
 * that must not collide need different tokens.
 */
uint64_t mcbot_shm_process_token(uint32_t salt);

/* Creates a segment owned by this process and returns a positive handle, or 0
 * on failure with the reason in mcbot_shm_last_error(). A segment left by a
 * creator that is provably gone is reclaimed (an atomic claim on owner_pid
 * makes that safe against a concurrent create()); a segment whose creator is
 * alive, or whose owner cannot be proven gone, is MCBOT_SHM_BUSY and is never
 * touched. The caller becomes the obs producer, the act consumer and the only
 * writer of the control block. */
uint64_t mcbot_shm_create(uint64_t token, uint64_t obs_slots, uint64_t act_slots);

/* Maps an existing segment and returns a positive handle, or 0 on failure with
 * the reason in mcbot_shm_last_error(): NO_SEGMENT when it is absent,
 * NOT_PUBLISHED while the creator is still setting it up, BAD_MAGIC /
 * BAD_VERSION / BAD_SIZE when the header does not match this build.
 * An object the OS reports rounded up to a whole page is accepted up to
 * mcbot_shm_max_object_bytes(), the cap for the largest legal geometry; the
 * geometry the header claims is still validated on its own.
 * The caller becomes the obs consumer and the act producer. */
uint64_t mcbot_shm_open(uint64_t token);

/* Unmaps the handle; the creator also unlinks the name. Idempotent per handle. */
int32_t mcbot_shm_destroy(int64_t channel);

/* Unlinks a segment by token, for cleanup when no handle is held. */
int32_t mcbot_shm_unlink(uint64_t token);

/* The code of the last failure on the calling thread. */
int32_t mcbot_shm_last_error(void);

/* ---- producer side -------------------------------------------------------- */

/* Reserves the next slot of a ring this handle produces: MCBOT_SHM_OK,
 * MCBOT_SHM_FULL when the ring is full, MCBOT_SHM_WRONG_ROLE on the ring the
 * handle only consumes, or a validation error. One reservation at a time. */
int32_t mcbot_shm_produce_reserve(int64_t channel, int32_t ring);

/* Address of the reserved slot for a zero-copy writer (the Python peer), 0
 * when nothing is reserved. The slot is exactly the frame size in bytes; the
 * writer fills it and then calls mcbot_shm_produce_commit(). */
uint64_t mcbot_shm_produce_address(int64_t channel, int32_t ring);

/* Writes word word of the reserved slot: MCBOT_SHM_OK, MCBOT_SHM_BAD_ARGUMENT
 * when nothing is reserved on this ring or the word is past the frame. */
int32_t mcbot_shm_produce_put(int64_t channel, int32_t ring, uint32_t word, uint64_t value);

/* Publishes the reserved slot: release store of the head counter. */
int32_t mcbot_shm_produce_commit(int64_t channel, int32_t ring);

/* Drops the reservation without publishing it: the slot stays free and the
 * counters do not move. MCBOT_SHM_OK, or MCBOT_SHM_BAD_ARGUMENT when nothing
 * is reserved on this ring. */
int32_t mcbot_shm_produce_abort(int64_t channel, int32_t ring);

/* ---- consumer side -------------------------------------------------------- */

/* 1 when the consumed ring has a frame, 0 when it is empty, <0 on error. */
int32_t mcbot_shm_consume_ready(int64_t channel, int32_t ring);

/* Address of the frame to consume, for a zero-copy reader (the Python peer),
 * 0 when the ring is empty. Read it, then call mcbot_shm_consume_release(). */
uint64_t mcbot_shm_consume_address(int64_t channel, int32_t ring);

/* Word word of the frame waiting to be consumed; 0 when the ring is empty,
 * the word is past the frame or the header was refused. */
uint64_t mcbot_shm_consume_get(int64_t channel, int32_t ring, uint32_t word);

/* Retires the frame at the head: release store of the tail counter. */
int32_t mcbot_shm_consume_release(int64_t channel, int32_t ring);

/* Waits up to timeout_ms for a ring to become ready (MCBOT_SHM_WAIT_READY) or
 * to have room (MCBOT_SHM_WAIT_SPACE). 1 when the condition holds, 0 when the
 * timeout expired, <0 on error. Never waits forever. */
int32_t mcbot_shm_wait(int64_t channel, int32_t ring, int32_t what, uint64_t timeout_ms);

/* ---- the sequence-locked control block ------------------------------------ */

/* Core heartbeat: records tick with the monotonic millisecond it was taken
 * at, as one consistent sequence-locked update. Creator only. */
int32_t mcbot_shm_heartbeat(int64_t channel, uint64_t tick);

/* Opens a sequence-locked update of the control block (creator only), writes
 * fields with mcbot_shm_control_put() and closes it with
 * mcbot_shm_control_commit(). A reader between begin and commit retries. */
int32_t mcbot_shm_control_begin(int64_t channel);

/* Writes one control word (MCBOT_SHM_CONTROL_HEARTBEAT .. _STALE_COUNT) while
 * an update is open: MCBOT_SHM_OK, MCBOT_SHM_BAD_ARGUMENT when no update is
 * open or the field is not writable. */
int32_t mcbot_shm_control_put(int64_t channel, uint32_t field, uint64_t value);

/* Closes the update: release store of the sequence counter. */
int32_t mcbot_shm_control_commit(int64_t channel);

/* Reads one control word through the sequence lock (bounded retries, never
 * blocks the writer); 0 when the field is unknown or no consistent read was
 * obtained. Any handle may read. */
uint64_t mcbot_shm_control_get(int64_t channel, uint32_t field);

/* Reads the whole control block into out[MCBOT_SHM_CONTROL_WORDS] under one
 * sequence-lock pass: out[0] is the sequence value it observed, out[1..7] are
 * the fields. MCBOT_SHM_OK, or MCBOT_SHM_CORRUPT when the lock never settled.
 * C and Python only: Blood's FFI passes integers, so it uses control_get. */
int32_t mcbot_shm_control_snapshot(int64_t channel, uint64_t *out);

/* ---- introspection -------------------------------------------------------- */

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
uint64_t mcbot_shm_observation_size(void);
uint64_t mcbot_shm_action_size(void);
uint64_t mcbot_shm_observation_words(void);
uint64_t mcbot_shm_action_words(void);
uint64_t mcbot_shm_control_words(void);
/* Largest object size either side may see for one segment: the geometry cap
 * MCBOT_SHM_MAX_SEGMENT_BYTES rounded up to the platform page, because macOS
 * reports a POSIX shm object rounded to whole pages. create() still refuses a
 * geometry above MCBOT_SHM_MAX_SEGMENT_BYTES; open() accepts an object up to
 * this size and validates the geometry it claims. */
uint64_t mcbot_shm_max_object_bytes(void);
/* Byte offset of one header field inside McShmChannel (MCBOT_SHM_FIELD_*),
 * -1 for an unknown selector. */
int64_t mcbot_shm_offset(int32_t field);

/* Byte offset of one field inside McObservationFrame (MCBOT_SHM_OBS_FIELD_*);
 * the two stride selectors report sizeof(struct mcbot_shm_entity) and
 * sizeof(struct mcbot_shm_cluster) instead. -1 for an unknown selector. */
int64_t mcbot_shm_observation_offset(uint32_t field);

/* Byte offset of one field inside McActionFrame (MCBOT_SHM_ACT_FIELD_*),
 * -1 for an unknown selector. */
int64_t mcbot_shm_action_offset(uint32_t field);

/* Byte offset of one control word inside McShmChannel (MCBOT_SHM_CONTROL_*):
 * the control block is the channel's last 64 bytes, so word n is at 320+8n.
 * -1 for an unknown selector. */
int64_t mcbot_shm_control_offset(uint32_t field);

#endif /* MCBOT_SHM_H */

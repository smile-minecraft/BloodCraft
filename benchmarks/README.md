# Benchmarks

Two targets for one bot at 20 ticks per second: a whole tick costs less than
**0.5 ms** of CPU time on average, and the particle clustering inside it less than
**0.3 ms**.

| what | how to run it | needs a server |
| --- | --- | --- |
| a whole tick of a playing bot | `python3 benchmarks/tick_cpu.py --allow-world-changes --host H --port P` | yes |
| clustering of a full particle buffer | `blood bench -k cluster` | no |
| route search, chunk decoding and a resting body alone | `blood bench -k bench_session` | no |
| one whole tick against the in-memory world | `blood bench -k bench_memory` | no |
| a replay of a two minute recording | `bloodcraft replay --trace F --verify-hash` | no |

`tick_cpu.py` plays the survival chain of `bloodcraft survive` (see
[`tests/live-e2e`](../tests/live-e2e/README.md)), three times by default, so
the ticks it measures hold a real view of chunks, real entities, walking, route
search, digging, crafting and fighting. It changes the world, which is why it asks
for the flag. Run `make build` first; `--binary` measures another build.

## What a sample is

`bloodcraft` reads the CPU cycles its process has used once per tick and keeps the
difference (`std.perf.HwCounters`). A sample therefore covers everything between
two ticks: reading the socket, decoding every packet, applying it to the world,
the plan, the physics, the clustering pass and the packets sent. It is CPU time,
not the time that passed, and the kernel's share of it is included. Nothing is
left out, but nothing is separated either.

Cycles become milliseconds with the frequency the process really ran at: its
cycles divided by the CPU seconds the kernel charged it with. On a machine
without a readable cycle counter the per-tick spread is missing and only the
"whole process" line remains.

That line divides all CPU time of the process by its ticks. It needs no counter
and no conversion, and it includes start-up, building the block tables and the
login. It is the number to compare when the two disagree.

Clustering is timed on its own with the wall clock, once per tick. A run on a
quiet server holds few particles, so the live figure says little about the worst
case. `blood bench -k cluster` fills the whole buffer: 4096 particles in 16
patches, and 4096 that all stand alone.

## Results

2026-12-24, Apple M4 (10 cores), macOS 27.2, release build, against a Folia 26.2
server on the same machine. Three runs of the
chain, all successful, 5,656 ticks.

| ms | samples | mean | p50 | p90 | p99 | max |
| --- | --- | --- | --- | --- | --- | --- |
| tick, CPU | 5653 | 0.405 | 0.233 | 0.971 | 3.037 | 7.684 |
| clustering, live | 5656 | 0.007 | 0.007 | 0.010 | 0.016 | 0.187 |

Both targets are met. The whole process, start-up and login included, cost
0.409 ms per tick.

Where the time goes, in mean ms per tick of a step:

| step | ticks | mean ms per tick |
| --- | --- | --- |
| `find_tree` | 787 | 0.985 |
| `walk_to_tree` | 2548 | 0.305 |
| `gather_logs` | 1451 | 0.361 |
| `attack_animal` | 434 | 0.315 |
| the other twelve together | 436 | 0.232 |

Looking for a tree is the expensive part, for two reasons: the view of chunks
arrives in its first seconds, and after that the route search spends its full
budget every tick. While walking, each chunk border brings a row of about 17 new
columns at once; those ticks make up the p99. A tick above 0.5 ms is therefore
normal. The target is about the average.

The conversion matters when comparing runs. macOS ran this mostly idle process at
1.78 to 1.83 GHz, far below what the chip can do, so the same cycles would show as
roughly half the time on a busy core. Compare the `cycles` fields of the JSON
between builds, and the milliseconds with the target.

Without a server (`blood bench`, median and p95 per iteration):

| benchmark | median | p95 |
| --- | --- | --- |
| cluster 4096 particles in 16 patches | 26.4 µs | 26.9 µs |
| the same, and pick the largest clusters | 28.0 µs | 33.4 µs |
| cluster 4096 particles that all stand alone | 53.4 µs | 54.5 µs |
| one tick's budget of route search | 106.7 µs | 112.6 µs |
| decode the blocks of one chunk column | 33.1 µs | 43.9 µs |
| physics of a body that stands still | 0.13 µs | 0.14 µs |

## The in-memory world: the same tick with no socket

`mc_core` carries an in-memory world (`packages/mc_core/src/session/memory_world.blood`)
that a session can play against instead of a server: it reads the packet bodies the
session writes and answers with the events a server's packets decode to. The same
plan, physics and particle code runs on it, so its cost is the cost of the tick
without the network.

`blood bench -k bench_memory` (median per iteration, Apple M4, release build):

| benchmark | median | what it covers |
| --- | --- | --- |
| `bench_memory_world_tick` | 3.1 µs | one whole tick: plan, physics, particles, the world answering the packets it sent |
| `bench_memory_world_hash` | 4.5 µs | the per-tick state hash a recording keeps, on a rig that has played 400 ticks |
| `bench_memory_world_setup` | 335 µs | once per run: block tables, recipe book, the world's column |
| `bench_memory_world_reset` | 205 ns | putting the world back between two runs |

3.1 µs a tick is about **320,000 ticks a second** for one instance, against the
1,000 TPS the simulation mode asks for. The state hash is the number that matters
for recording: it is **1.1 % of a 0.4 ms live tick**, and a run that does not record
pays nothing for it — `Tap.Off` is a layer of empty functions and inlines away.

Startup is 335 µs per run and is not in the tick figure: the block-state table,
the recipe book, the world's column and the plan's own tables are built before the
first tick, and a benchmark that folded them in would report whichever of the two
it happened to divide by.

The same core with the framing, the inflate and the recording in the way is
`bloodcraft replay`: 2,034 ticks and 43,185 frames replayed, verified and compared in
150 ms — **13,500 TPS** — and 1,808 ticks in 102 ms (**17,700 TPS**) on a second
recording.

## Recording cost on a live run

Two runs of the same chain against the same server (Folia 26.2, 20 TPS), one with
`--record` and one without — each against whatever tree and animal the world had
that minute, which is why the tick counts differ. Cycles are `std.perf.HwCounters`
between two ticks.

| run | ticks | cycles per tick (mean) | p50 | p99 |
| --- | --- | --- | --- | --- |
| `bloodcraft survive` | 2,596 | 988,779 | 809,383 | 4,862,830 |
| `bloodcraft survive --record` | 1,808 | 993,313 | 807,589 | 4,305,762 |

Recording cost 0.5 % of a tick here, which is within the spread between two runs
of the chain: a run that does not record pays nothing at all, and a run that does
pays the state hash above on each tick.

One thing was expensive until it was measured: the tap counted the ticks in its
own log to stamp an arriving frame, which made a two minute recording cost the
square of its frame count. The layer keeps a counter instead, and the stamp is a
read.

"""What one 20 TPS tick of a playing bot costs in CPU time.

    python3 benchmarks/tick_cpu.py --allow-world-changes \
        --host 127.0.0.1 --port 25565 --runs 3 --out build/tick_cpu.json

Runs the survival chain on a real server, so the ticks measured hold real
chunks, real entities, walking, digging, crafting and fighting. See README.md in
this directory for how the numbers come about and what they include.
"""
import argparse
import json
import math
import os
import platform
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tests", "live-e2e"))
import probe_survival as probe

TICK_TARGET_MS = 0.5
CLUSTER_TARGET_MS = 0.3


def spread(values):
    """Mean and nearest-rank percentiles; None when nothing was measured."""
    if not values:
        return None
    ordered = sorted(values)

    def rank(share):
        return ordered[max(0, math.ceil(share * len(ordered)) - 1)]

    return {"samples": len(ordered), "mean": sum(ordered) / len(ordered), "p50": rank(0.5),
            "p90": rank(0.9), "p99": rank(0.99), "max": ordered[-1]}


def analyse(runs):
    """Puts the runs together. Cycles turn into time with the frequency the
    process itself ran at: its cycles over its CPU seconds."""
    ticks_ms, cluster_ms, steps = [], [], {}
    cpu_s = ticks = 0
    frequencies = []
    for run in runs:
        report = run["report"]
        cpu_s += run["cpu_s"]
        ticks += report["ticks"]
        cluster_ms += [ns / 1e6 for ns in report["cluster_ns_samples"]]
        if not run["cycles"] or not run["cpu_s"]:
            continue
        hertz = run["cycles"] / run["cpu_s"]
        frequencies.append(hertz / 1e9)
        ticks_ms += [cycles / hertz * 1e3 for cycles in report["tick_cycle_samples"]]
        for step in report["steps"]:
            if step["ticks"]:
                total = steps.setdefault(step["name"], [0, 0.0])
                total[0] += step["ticks"]
                total[1] += step["cycles"] / hertz * 1e3
    tick = spread(ticks_ms)
    cluster = spread(cluster_ms)
    whole = cpu_s * 1e3 / ticks if ticks else math.inf
    mean = tick["mean"] if tick else whole
    return {
        "runs": len(runs),
        "ticks": ticks,
        "tick_cpu_ms": tick,
        "process_cpu_ms_per_tick": whole,
        "effective_ghz": frequencies,
        "step_cpu_ms_per_tick": {name: {"ticks": n, "mean": ms / n} for name, (n, ms) in steps.items()},
        "cluster_ms": cluster,
        "targets": {
            f"tick_mean_below_{TICK_TARGET_MS}_ms": mean < TICK_TARGET_MS,
            f"cluster_mean_below_{CLUSTER_TARGET_MS}_ms": bool(cluster) and cluster["mean"] < CLUSTER_TARGET_MS,
        },
    }


def machine():
    cpu = platform.processor()
    if sys.platform == "darwin":
        cpu = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"],
                             capture_output=True, text=True).stdout.strip()
    return {"cpu": cpu, "cores": os.cpu_count(), "system": platform.platform()}


def describe(result):
    def row(name, s):
        return (f"{name:<22}mean {s['mean']:.4f}  p50 {s['p50']:.4f}  p90 {s['p90']:.4f}  "
                f"p99 {s['p99']:.4f}  max {s['max']:.4f}  n={s['samples']}")

    lines = [f"{result['machine']['cpu']}, {result['binary']}, {result['runs']} runs, {result['ticks']} ticks"]
    if result["tick_cpu_ms"]:
        lines.append(row("tick CPU, ms", result["tick_cpu_ms"]))
    lines.append(f"{'whole process, ms':<22}mean {result['process_cpu_ms_per_tick']:.4f} per tick, "
                 "start-up and login included")
    if result["cluster_ms"]:
        lines.append(row("clustering, ms", result["cluster_ms"]))
    for name, step in result["step_cpu_ms_per_tick"].items():
        lines.append(f"  {name:<20}mean {step['mean']:.4f}  over {step['ticks']} ticks")
    for name, met in result["targets"].items():
        lines.append(f"{'met   ' if met else 'MISSED'} {name}")
    return "\n".join(lines)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--allow-world-changes", action="store_true",
                   help="required: every run fells a tree and leaves a table and a chest")
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--duration-s", type=int, default=180, help="the limit of one run")
    p.add_argument("--binary", default=probe.BINARY)
    p.add_argument("--out", help="write the whole result here, as JSON")
    args = p.parse_args(argv)
    if not args.allow_world_changes:
        print("refusing to start: this changes the world; pass --allow-world-changes", file=sys.stderr)
        return 2
    runs = []
    for _ in range(args.runs):
        run = probe.run_once(args.binary, args.host, args.port, args.duration_s, samples=True)
        print(probe.describe(run), flush=True)
        if run["report"] is None or not run["report"]["ticks"]:
            print("a run without ticks measures nothing", file=sys.stderr)
            return 1
        runs.append(run)
    result = {"machine": machine(), "binary": args.binary, **analyse(runs),
              "chain": [probe.summary(run) for run in runs]}
    print(describe(result))
    if args.out:
        with open(args.out, "w") as f:
            json.dump(result, f, indent=2)
    # A missed target is a result, not a failure to measure; a run that broke
    # down is, because its ticks are not the ticks this is about.
    return 0 if all(probe.passed(run) for run in runs) else 1


if __name__ == "__main__":
    sys.exit(main())

"""Run the whole survival chain against a real server, several times in a row.

    python3 tests/live-e2e/probe_survival.py --allow-world-changes \
        --host 127.0.0.1 --port 25565 --runs 3 --out build/survival.json

One `bloodcraft survive` process is one bot on one connection: it walks to a tree,
fells it, crafts and places a table and a chest, stores and takes back an item,
and hits an animal. Every verdict in the report comes from what the server sent;
this script adds nothing to it but the exit code, the wall clock and the CPU
time of the process.

It needs no operator rights and sends no command: the bot does what any player
could. It does change the world (a tree, a table and a chest per run), so it
refuses to start without `--allow-world-changes`, and the server has to be named
on the command line. Every run joins under a fresh name, so each one starts with
an empty inventory and leaves nobody else's player data touched.

Exits 0 only when every run succeeded.
"""
import argparse
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid

BINARY = os.path.join("build", "bin", "bloodcraft")
NAME_PREFIX = "surv"
# What the process may take on top of the limit it was given: the login, the
# last packets and the report.
GRACE_S = 60


class RUsageInfoV4(ctypes.Structure):
    """`struct rusage_info_v4` of <sys/resource.h>."""

    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16),
                ("before", ctypes.c_uint64 * 29),
                ("ri_instructions", ctypes.c_uint64),
                ("ri_cycles", ctypes.c_uint64),
                ("after", ctypes.c_uint64 * 4)]


def process_cycles(pid):
    """CPU cycles a running process has used, or None where nobody can say."""
    if sys.platform != "darwin":
        return None
    info = RUsageInfoV4()
    libc = ctypes.CDLL(None)
    if libc.proc_pid_rusage(ctypes.c_int(pid), 4, ctypes.byref(info)) != 0:
        return None
    return info.ri_cycles


def command(binary, host, port, user, duration_s, samples):
    args = [binary, "survive", "--host", host, "--port", str(port), "--user", user,
            "--duration-s", str(duration_s), "--json"]
    return args + ["--samples"] if samples else args


def run_once(binary, host, port, duration_s, samples=False):
    """One run. Returns the report, with what the process cost beside it."""
    user = NAME_PREFIX + uuid.uuid4().hex[:8]
    cycles = None
    with tempfile.TemporaryFile("w+") as out:
        started = time.monotonic()
        proc = subprocess.Popen(command(binary, host, port, user, duration_s, samples),
                                stdout=out, stderr=subprocess.STDOUT, text=True)
        while True:
            pid, status, usage = os.wait4(proc.pid, os.WNOHANG)
            if pid:
                break
            cycles = process_cycles(proc.pid) or cycles
            if time.monotonic() - started > duration_s + GRACE_S:
                proc.kill()
                _, status, usage = os.wait4(proc.pid, 0)
                break
            time.sleep(0.1)
        proc.returncode = os.waitstatus_to_exitcode(status)
        out.seek(0)
        text = out.read()
    return {
        "user": user,
        "exit_code": proc.returncode,
        "wall_s": round(time.monotonic() - started, 3),
        "cpu_s": usage.ru_utime + usage.ru_stime,
        "cpu_user_s": usage.ru_utime,
        "cpu_system_s": usage.ru_stime,
        "cycles": cycles,
        "report": parse_report(text),
    }


def parse_report(text):
    """The JSON object bloodcraft printed, or None when it printed none."""
    for line in reversed(text.splitlines()):
        if line.startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                return None
    return None


def passed(run):
    """A run counts only when the process and its own report agree on success."""
    report = run["report"]
    return (run["exit_code"] == 0 and report is not None and report["ok"] is True
            and len(report["steps"]) > 0 and all(step["ok"] for step in report["steps"]))


def summary(run):
    """The part of a run worth keeping: every step, without the raw samples."""
    report = run["report"] or {}
    kept = {key: value for key, value in report.items() if not key.endswith("_samples")}
    return {**{key: value for key, value in run.items() if key != "report"},
            "passed": passed(run), "report": kept}


def longest_streak(runs):
    best = current = 0
    for run in runs:
        current = current + 1 if passed(run) else 0
        best = max(best, current)
    return best


def describe(run):
    report = run["report"]
    if report is None:
        return f"{run['user']}: no report, exit {run['exit_code']}"
    lines = [f"{run['user']}: {report['status']} in {report['elapsed_ms'] / 1000:.1f} s, "
             f"exit {run['exit_code']}, {report['ticks']} ticks, {report['pulls']} pulls"]
    for step in report["steps"]:
        said = step["detail"] if step["ok"] else step["reason"]
        lines.append(f"  {step['name']:<14}{'ok' if step['ok'] else 'FAILED':<8}"
                     f"{step['ms'] / 1000:7.2f} s  retries {step['retries']}  {said}")
    return "\n".join(lines)


def parser():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--allow-world-changes", action="store_true",
                   help="required: every run fells a tree and leaves a table and a chest")
    p.add_argument("--host", required=True)
    p.add_argument("--port", type=int, required=True)
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--duration-s", type=int, default=180, help="the limit of one run")
    p.add_argument("--binary", default=BINARY)
    p.add_argument("--out", help="write the summaries of all runs here, as JSON")
    return p


def main(argv=None, runner=run_once):
    args = parser().parse_args(argv)
    if not args.allow_world_changes:
        print("refusing to start: this changes the world; pass --allow-world-changes",
              file=sys.stderr)
        return 2
    if args.runs < 1:
        print("--runs must be at least 1", file=sys.stderr)
        return 2
    runs = []
    for _ in range(args.runs):
        run = runner(args.binary, args.host, args.port, args.duration_s)
        runs.append(run)
        print(describe(run), flush=True)
    good = sum(passed(run) for run in runs)
    print(f"{good} of {len(runs)} runs succeeded, {longest_streak(runs)} in a row")
    if args.out:
        with open(args.out, "w") as f:
            json.dump({"passed": good, "failed": len(runs) - good,
                       "longest_streak": longest_streak(runs),
                       "runs": [summary(run) for run in runs]}, f, indent=2)
    return 0 if good == len(runs) else 1


if __name__ == "__main__":
    sys.exit(main())

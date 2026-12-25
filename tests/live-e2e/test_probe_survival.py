"""Offline tests for the survival probe and the tick benchmark built on it.

No socket is opened: the probe's `main` is driven with a fake runner, and the
arithmetic of the benchmark with made-up samples.
"""
import contextlib
import io
import os
import sys
import unittest

import probe_survival as P

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "benchmarks"))
import tick_cpu as T

HERE = ["--host", "server.invalid", "--port", "25599"]


def run(ok=True, exit_code=None, steps=None, **report):
    steps = steps or [{"name": "find_tree", "ok": ok, "ms": 5, "ticks": 2, "retries": 0,
                       "detail": "", "reason": "" if ok else "no_tree_found", "cycles": 60}]
    return {"user": "surv1", "exit_code": (0 if ok else 1) if exit_code is None else exit_code,
            "wall_s": 1.0, "cpu_s": 0.5, "cpu_user_s": 0.3, "cpu_system_s": 0.2, "cycles": 1000,
            "report": {"ok": ok, "status": "ok", "elapsed_ms": 5, "ticks": 2, "pulls": 0,
                       "steps": steps, "loaded_chunks": 1, "mobs": 2, "particles": 0,
                       "tick_cycle_samples": [10, 20], "cluster_ns_samples": [1, 3], **report}}


def drive(argv, runs):
    """Runs the probe's main over prepared runs; returns the exit code and how
    many it started."""
    started = []

    def runner(*args):
        started.append(args)
        return runs[len(started) - 1]

    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return P.main(argv, runner), len(started)


class ProbeTests(unittest.TestCase):
    def test_nothing_starts_without_the_opt_in(self):
        self.assertEqual(drive(HERE, []), (2, 0))

    def test_the_server_has_to_be_named(self):
        for argv in ([], ["--host", "server.invalid"], ["--port", "25599"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                P.main(["--allow-world-changes"] + argv, None)

    def test_one_failed_run_fails_the_probe_and_the_rest_still_run(self):
        code, started = drive(["--allow-world-changes", "--runs", "3"] + HERE, [run(), run(False), run()])
        self.assertEqual((code, started), (1, 3))
        self.assertEqual(drive(["--allow-world-changes", "--runs", "2"] + HERE, [run(), run()]), (0, 2))

    def test_a_run_passes_only_when_exit_code_and_report_agree(self):
        self.assertTrue(P.passed(run()))
        self.assertFalse(P.passed(run(exit_code=1)))
        self.assertFalse(P.passed(run(ok=False, exit_code=0)))
        self.assertFalse(P.passed({**run(), "report": None}))
        self.assertFalse(P.passed(run(steps=[{"ok": False}])))

    def test_the_streak_counts_consecutive_successes(self):
        self.assertEqual(P.longest_streak([run(), run(False), run(), run()]), 2)

    def test_summaries_leave_the_raw_samples_out(self):
        kept = P.summary(run())["report"]
        self.assertNotIn("tick_cycle_samples", kept)
        self.assertIn("steps", kept)

    def test_every_bot_name_is_one_minecraft_accepts(self):
        self.assertLessEqual(len(P.NAME_PREFIX) + 8, 16)

    def test_a_report_is_found_after_other_output(self):
        self.assertEqual(P.parse_report('noise\n{"ok": true}\n'), {"ok": True})
        self.assertIsNone(P.parse_report("{broken"))
        self.assertIsNone(P.parse_report(""))


class BenchmarkTests(unittest.TestCase):
    def test_the_spread_is_nearest_rank(self):
        s = T.spread(list(range(1, 201)))
        self.assertEqual((s["samples"], s["mean"], s["p50"], s["p99"], s["max"]), (200, 100.5, 100, 198, 200))

    def test_cycles_become_time_through_the_process_own_clock(self):
        # 1000 cycles took 0.5 s of CPU, so 20 cycles are 10 ms.
        result = T.analyse([run()])
        self.assertEqual(result["tick_cpu_ms"]["max"], 10.0)
        self.assertEqual(result["tick_cpu_ms"]["samples"], 2)
        # The bound that needs no cycle counter: all CPU over all ticks.
        self.assertEqual(result["process_cpu_ms_per_tick"], 250.0)

    def test_a_missed_target_is_reported_as_missed(self):
        verdict = T.analyse([run()])["targets"]
        self.assertFalse(verdict["tick_mean_below_0.5_ms"])
        self.assertTrue(verdict["cluster_mean_below_0.3_ms"])

    def test_a_machine_without_a_cycle_counter_still_gets_the_mean(self):
        blind = run(tick_cycle_samples=[])
        blind["cycles"] = None
        result = T.analyse([blind])
        self.assertIsNone(result["tick_cpu_ms"])
        self.assertEqual(result["process_cpu_ms_per_tick"], 250.0)
        self.assertFalse(result["targets"]["tick_mean_below_0.5_ms"])


if __name__ == "__main__":
    unittest.main()

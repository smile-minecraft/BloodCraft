"""Lifecycle tests with a fake java process: real FIFO/pid/log handling, no download, no Java.

The fake "java" is a /bin/sh wrapper around a small Python script that prints
the vanilla ready line, reads console commands from stdin and exits on "stop".
It is launched through the exact same argv shape (java -Xmx.. -jar <jar> nogui).
"""

from __future__ import annotations

import os
import re
import signal
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from testserver import identity, lifecycle
from testserver.config import Config, EULA_URL
from testserver.lifecycle import (
    AlreadyRunning,
    EulaNotAccepted,
    LifecycleError,
    NotRunning,
    ServerStartError,
    send_command,
    start_server,
    status,
    stop_server,
)

PID_PATTERN = re.compile(r"fake server pid (\d+)")

write_fake_java = _support.write_fake_java


def dead_pid() -> int:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


class LifecycleCase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("life-")
        self.config: Config | None = None
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        cfg = self.config
        if cfg is not None:
            record = lifecycle.read_pid_record(cfg.pid_path)
            if record is not None and record.pid == os.getpid():
                # A test deliberately planted our own pid as a "live" server.
                cfg.pid_path.unlink(missing_ok=True)
            else:
                try:
                    stop_server(cfg, timeout=1.0, grace=0.5)
                except Exception:
                    pass
                record = lifecycle.read_pid_record(cfg.pid_path)
                # Only force-kill a pid whose recorded identity is still verified;
                # a test may have planted a pid belonging to an unrelated process.
                if (
                    record is not None
                    and lifecycle.process_alive(record.pid, reap=True)
                    and lifecycle.check_identity(record).verdict == lifecycle.VERIFIED
                ):
                    try:
                        os.kill(record.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    deadline = time.monotonic() + 2.0
                    while (
                        time.monotonic() < deadline
                        and lifecycle.process_alive(record.pid, reap=True)
                    ):
                        time.sleep(0.05)
        _support.cleanup(self.scratch)

    def make(self, *, accept_eula: bool = True, **options) -> Config:
        wrapper = write_fake_java(self.scratch, **options)
        cfg = _support.make_config(
            self.scratch, accept_eula=accept_eula, BLOODCRAFT_TEST_JAVA=str(wrapper)
        )
        cfg.jar_path.parent.mkdir(parents=True, exist_ok=True)
        cfg.jar_path.write_bytes(b"fake jar placeholder")
        self.config = cfg
        return cfg

    def spawn_unrelated(self, *args: str) -> subprocess.Popen:
        """A live process that is definitely not a test server."""
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", *args]
        )
        self.addCleanup(self._reap_unrelated, proc)
        return proc

    def _reap_unrelated(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)

    def wait_probe(self, pid: int, needle: str | None = None, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        probe = None
        while True:
            probe = identity.probe_process(pid)
            if probe is not None and (needle is None or needle in probe.command):
                return probe
            if time.monotonic() >= deadline:
                self.fail(f"probe never described pid {pid}: {probe!r}")
            time.sleep(0.05)

    def write_record(self, cfg: Config, pid: int, *, started: str, jar: str) -> None:
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        cfg.pid_path.write_text(
            identity.format_pid_record(identity.PidRecord(pid=pid, started=started, jar=jar)),
            encoding="utf-8",
        )

    def wait_for_log(self, needle: str, timeout: float = 10.0) -> str:
        assert self.config is not None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            text = lifecycle.read_log_text(self.config)
            if needle in text:
                return text
            time.sleep(0.05)
        self.fail(f"log never contained {needle!r}: {lifecycle.read_log_text(self.config)!r}")

    def logged_pid(self) -> int:
        assert self.config is not None
        match = PID_PATTERN.search(lifecycle.read_log_text(self.config))
        self.assertIsNotNone(match, "fake server pid line missing from log")
        return int(match.group(1))


class StartStopCycleTest(LifecycleCase):
    def test_full_start_command_status_stop_cycle(self) -> None:
        cfg = self.make()
        pid = start_server(cfg, ready_timeout=10.0)
        self.assertGreater(pid, 0)
        self.assertEqual(self.logged_pid(), pid)
        self.assertTrue(lifecycle.process_alive(pid))
        self.assertEqual(lifecycle.read_pid_file(cfg.pid_path), pid)
        self.assertTrue(stat.S_ISFIFO(os.lstat(cfg.fifo_path).st_mode))
        self.assertEqual(cfg.eula_path.read_text(encoding="utf-8").strip(), "eula=true")

        properties = cfg.properties_path.read_text(encoding="utf-8")
        self.assertIn("server-ip=127.0.0.1", properties)
        self.assertIn("online-mode=false", properties)
        self.assertIn("server-port=25571", properties)
        self.assertIn("view-distance=6", properties)
        self.assertIn("level-type=minecraft" + chr(92) + ":flat", properties)

        launch = lifecycle.read_log_text(cfg)
        self.assertIn("fake minecraft server booting", launch)
        self.assertIn("-Xmx2G", launch)
        self.assertIn("-jar", launch)
        self.assertIn(str(cfg.jar_path), launch)
        self.assertIn("nogui", launch)

        state = status(cfg)
        self.assertTrue(state.running)
        self.assertEqual(state.pid, pid)
        self.assertFalse(state.stale_pid_file)
        self.assertEqual(lifecycle.running_pid(cfg), pid)

        send_command(cfg, "say hello from the test")
        self.wait_for_log("console: say hello from the test")
        send_command(cfg, "  list  ")
        self.wait_for_log("console: list")

        with self.assertRaises(AlreadyRunning):
            start_server(cfg, ready_timeout=5.0)

        outcome = stop_server(cfg, timeout=10.0, grace=2.0)
        self.assertTrue(outcome.was_running)
        self.assertEqual(outcome.pid, pid)
        self.assertIsNone(outcome.forced)
        self.assertFalse(cfg.pid_path.exists())
        self.assertFalse(lifecycle.process_alive(pid, reap=True))
        self.assertIn("Stopping the server", lifecycle.read_log_text(cfg))
        after = status(cfg)
        self.assertFalse(after.running)
        self.assertFalse(after.stale_pid_file)
        self.assertIsNone(after.pid)

    def test_start_stop_is_repeatable_and_rotates_the_log(self) -> None:
        cfg = self.make()
        first = start_server(cfg, ready_timeout=10.0)
        send_command(cfg, "first-run-marker")
        self.wait_for_log("console: first-run-marker")
        stop_server(cfg, timeout=10.0)
        self.assertFalse(cfg.previous_log_path.exists())

        second = start_server(cfg, ready_timeout=10.0)
        self.assertNotEqual(first, second)
        self.assertTrue(cfg.previous_log_path.is_file())
        previous = cfg.previous_log_path.read_text(encoding="utf-8")
        self.assertIn("console: first-run-marker", previous)
        self.assertIn("fake server exiting", previous)
        current = lifecycle.read_log_text(cfg)
        self.assertNotIn("first-run-marker", current)
        self.assertIn('Done (0.001s)! For help, type "help"', current)

        send_command(cfg, "second-run-marker")
        self.wait_for_log("console: second-run-marker")
        outcome = stop_server(cfg, timeout=10.0)
        self.assertTrue(outcome.was_running)
        self.assertFalse(cfg.pid_path.exists())

    def test_logs_tail_returns_trailing_lines(self) -> None:
        cfg = self.make()
        self.assertEqual(lifecycle.tail_log(cfg), [])
        self.assertEqual(lifecycle.read_log_text(cfg), "")
        start_server(cfg, ready_timeout=10.0)
        for index in (1, 2, 3):
            send_command(cfg, f"marker-{index}")
            self.wait_for_log(f"console: marker-{index}")
        self.assertEqual(lifecycle.tail_log(cfg, 1), ["console: marker-3"])
        tail = lifecycle.tail_log(cfg, 3)
        self.assertEqual(
            tail, ["console: marker-1", "console: marker-2", "console: marker-3"]
        )
        self.assertEqual(lifecycle.tail_log(cfg, 0), [])
        self.assertGreater(len(lifecycle.tail_log(cfg, 50)), 3)
        stop_server(cfg, timeout=10.0)


class EulaTest(LifecycleCase):
    def test_start_without_eula_acceptance_refuses_and_writes_nothing(self) -> None:
        cfg = self.make(accept_eula=False)
        with self.assertRaises(EulaNotAccepted) as caught:
            start_server(cfg, ready_timeout=2.0)
        message = str(caught.exception)
        self.assertIn(EULA_URL, message)
        self.assertIn("BLOODCRAFT_ACCEPT_EULA", message)
        self.assertFalse(cfg.eula_path.exists())
        self.assertFalse(cfg.pid_path.exists())
        self.assertFalse(cfg.run_dir.exists())
        self.assertFalse(cfg.log_dir.exists())
        self.assertFalse(cfg.properties_path.exists())
        self.assertIsNone(lifecycle.read_log_text(cfg) or None)

    def test_existing_eula_false_is_left_alone_until_acceptance(self) -> None:
        cfg = self.make(accept_eula=False)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.eula_path.write_text("eula=false\n", encoding="utf-8")
        with self.assertRaises(EulaNotAccepted):
            start_server(cfg, ready_timeout=2.0)
        self.assertEqual(cfg.eula_path.read_text(encoding="utf-8"), "eula=false\n")
        self.assertFalse(cfg.pid_path.exists())

    def test_accepted_eula_overwrites_false_with_true(self) -> None:
        cfg = self.make()
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.eula_path.write_text("eula=false\n", encoding="utf-8")
        start_server(cfg, ready_timeout=10.0)
        self.assertEqual(cfg.eula_path.read_text(encoding="utf-8"), "eula=true\n")
        stop_server(cfg, timeout=10.0)


class PidFileTest(LifecycleCase):
    def test_live_pid_file_blocks_a_second_start(self) -> None:
        cfg = self.make()
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        cfg.pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")
        with self.assertRaises(AlreadyRunning) as caught:
            start_server(cfg, ready_timeout=2.0)
        self.assertIn(str(os.getpid()), str(caught.exception))
        self.assertEqual(lifecycle.read_pid_file(cfg.pid_path), os.getpid())
        self.assertFalse(cfg.fifo_path.exists())
        self.assertFalse(cfg.log_path.exists())
        cfg.pid_path.unlink()

    def test_stale_pid_file_reports_stopped_and_is_replaced(self) -> None:
        cfg = self.make()
        stale = dead_pid()
        if lifecycle.process_alive(stale):
            self.skipTest("could not obtain a dead pid")
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        cfg.pid_path.write_text(f"{stale}\n", encoding="utf-8")
        state = status(cfg)
        self.assertFalse(state.running)
        self.assertTrue(state.stale_pid_file)
        self.assertEqual(state.pid, stale)
        self.assertIsNone(lifecycle.running_pid(cfg))

        pid = start_server(cfg, ready_timeout=10.0)
        self.assertNotEqual(pid, stale)
        self.assertEqual(lifecycle.read_pid_file(cfg.pid_path), pid)
        stop_server(cfg, timeout=10.0)


class StartFailureTest(LifecycleCase):
    def test_missing_jar_is_reported_before_launching(self) -> None:
        cfg = self.make()
        cfg.jar_path.unlink()
        with self.assertRaises(LifecycleError) as caught:
            start_server(cfg, ready_timeout=2.0)
        self.assertIn("fetch", str(caught.exception))
        self.assertFalse(cfg.pid_path.exists())

    def test_missing_java_binary_is_reported(self) -> None:
        cfg = self.make()
        broken = Config.from_env(
            _support.make_env(self.scratch, BLOODCRAFT_TEST_JAVA="/nonexistent/java-binary"),
            repo_root=cfg.repo_root,
        )
        with self.assertRaises(ServerStartError) as caught:
            start_server(broken, ready_timeout=2.0)
        self.assertIn("failed to launch", str(caught.exception))
        self.assertIn("java-binary", str(caught.exception))
        self.assertFalse(broken.pid_path.exists())

    def test_sidecar_sha1_mismatch_is_reported_before_launching(self) -> None:
        cfg = self.make()
        cfg.sha1_sidecar_path.write_text("0" * 40 + "\n", encoding="utf-8")
        with self.assertRaises(LifecycleError) as caught:
            start_server(cfg, ready_timeout=2.0)
        self.assertIn("sha1", str(caught.exception))
        self.assertFalse(cfg.pid_path.exists())

    def test_early_exit_reports_code_and_log_tail(self) -> None:
        cfg = self.make(exit_early=True)
        with self.assertRaises(ServerStartError) as caught:
            start_server(cfg, ready_timeout=10.0)
        message = str(caught.exception)
        self.assertIn("code 3", message)
        self.assertIn("fake server failed to load properties", message)
        self.assertFalse(cfg.pid_path.exists())
        pid = self.logged_pid()
        self.assertFalse(lifecycle.process_alive(pid, reap=True))
        self.assertIsNone(lifecycle.running_pid(cfg))

    def test_start_terminates_the_child_when_no_identity_can_be_recorded(self) -> None:
        cfg = self.make()
        with mock.patch.object(lifecycle, "probe_process", return_value=None):
            with self.assertRaises(ServerStartError) as caught:
                start_server(cfg, ready_timeout=5.0, identity_timeout=0.3)
        message = str(caught.exception)
        self.assertIn("could not record the identity", message)
        self.assertFalse(cfg.pid_path.exists())
        self.assertIsNone(lifecycle.running_pid(cfg))
        pid = self.logged_pid()
        self.assertFalse(lifecycle.process_alive(pid, reap=True))

    def test_readiness_timeout_kills_the_server(self) -> None:
        cfg = self.make(no_ready=True)
        with self.assertRaises(ServerStartError) as caught:
            start_server(cfg, ready_timeout=0.5)
        self.assertIn("not ready", str(caught.exception))
        self.assertFalse(cfg.pid_path.exists())
        pid = self.logged_pid()
        self.assertFalse(lifecycle.process_alive(pid, reap=True))
        self.assertIsNone(lifecycle.running_pid(cfg))


class ConsoleCommandTest(LifecycleCase):
    def test_console_errors_when_stopped_or_invalid(self) -> None:
        cfg = self.make()
        with self.assertRaises(NotRunning):
            send_command(cfg, "list")
        start_server(cfg, ready_timeout=10.0)
        with self.assertRaises(LifecycleError):
            send_command(cfg, "   ")
        with self.assertRaises(LifecycleError):
            send_command(cfg, "say one\nsay two")
        with self.assertRaises(LifecycleError):
            send_command(cfg, "say one\rsay two")
        text = lifecycle.read_log_text(cfg)
        self.assertNotIn("say one", text)
        send_command(cfg, "say fine")
        self.wait_for_log("console: say fine")
        stop_server(cfg, timeout=10.0)


class ForcedStopTest(LifecycleCase):
    def test_stop_when_not_running_is_an_idempotent_noop(self) -> None:
        cfg = self.make()
        outcome = stop_server(cfg, timeout=1.0)
        self.assertFalse(outcome.was_running)
        self.assertIsNone(outcome.pid)
        self.assertIsNone(outcome.forced)
        self.assertFalse(outcome.stale_pid_file)

        stale = dead_pid()
        if not lifecycle.process_alive(stale):
            cfg.run_dir.mkdir(parents=True, exist_ok=True)
            cfg.pid_path.write_text(f"{stale}\n", encoding="utf-8")
            outcome = stop_server(cfg, timeout=1.0)
            self.assertFalse(outcome.was_running)
            self.assertTrue(outcome.stale_pid_file)
            self.assertFalse(cfg.pid_path.exists())

    def test_stop_escalates_to_sigterm_when_stop_command_is_ignored(self) -> None:
        cfg = self.make(ignore_stop=True)
        pid = start_server(cfg, ready_timeout=10.0)
        outcome = stop_server(cfg, timeout=0.4, grace=2.0)
        self.assertTrue(outcome.was_running)
        self.assertEqual(outcome.pid, pid)
        self.assertEqual(outcome.forced, "sigterm")
        self.assertFalse(lifecycle.process_alive(pid, reap=True))
        self.assertFalse(cfg.pid_path.exists())

    def test_stop_escalates_to_sigkill_when_sigterm_is_ignored(self) -> None:
        cfg = self.make(ignore_stop=True, ignore_sigterm=True)
        pid = start_server(cfg, ready_timeout=10.0)
        outcome = stop_server(cfg, timeout=0.3, grace=0.4)
        self.assertTrue(outcome.was_running)
        self.assertEqual(outcome.forced, "sigkill")
        self.assertFalse(lifecycle.process_alive(pid, reap=True))
        self.assertFalse(cfg.pid_path.exists())


class RecycledPidTest(LifecycleCase):
    """A stale pid file whose pid now belongs to an unrelated process."""

    def unrelated(self, *extra: str) -> tuple[subprocess.Popen, identity.ProcessProbe]:
        child = self.spawn_unrelated(*extra)
        probe = self.wait_probe(child.pid, "time.sleep(60)")
        return child, probe

    def test_status_treats_a_recycled_pid_as_stale_without_signalling(self) -> None:
        cfg = self.make()
        child, probe = self.unrelated()
        self.write_record(cfg, child.pid, started=probe.started + "9", jar=str(cfg.jar_path))
        state = status(cfg)
        self.assertFalse(state.running)
        self.assertTrue(state.stale_pid_file)
        self.assertEqual(state.identity, lifecycle.MISMATCH)
        self.assertEqual(state.pid, child.pid)
        self.assertIn(str(child.pid), state.detail or "")
        self.assertIsNone(child.poll(), "the unrelated process must never be signalled")
        self.assertFalse(cfg.pid_path.exists())

    def test_stop_never_signals_a_recycled_pid(self) -> None:
        cfg = self.make()
        child, probe = self.unrelated()
        self.write_record(cfg, child.pid, started=probe.started + "9", jar=str(cfg.jar_path))
        outcome = stop_server(cfg, timeout=0.3, grace=0.3)
        self.assertFalse(outcome.was_running)
        self.assertTrue(outcome.stale_pid_file)
        self.assertEqual(outcome.identity, lifecycle.MISMATCH)
        self.assertEqual(outcome.pid, child.pid)
        self.assertIsNone(outcome.forced)
        self.assertIsNone(child.poll(), "the unrelated process must never be signalled")
        self.assertTrue(lifecycle.process_alive(child.pid))
        self.assertFalse(cfg.pid_path.exists())

    def test_stop_never_signals_when_the_command_line_lacks_the_jar(self) -> None:
        cfg = self.make()
        child, probe = self.unrelated()
        self.write_record(cfg, child.pid, started=probe.started, jar=str(cfg.jar_path))
        outcome = stop_server(cfg, timeout=0.3, grace=0.3)
        self.assertFalse(outcome.was_running)
        self.assertTrue(outcome.stale_pid_file)
        self.assertEqual(outcome.identity, lifecycle.MISMATCH)
        self.assertIn(str(cfg.jar_path), outcome.detail or "")
        self.assertIsNone(child.poll(), "the unrelated process must never be signalled")
        self.assertFalse(cfg.pid_path.exists())

    def test_console_command_is_not_sent_to_a_recycled_pid(self) -> None:
        cfg = self.make()
        child, probe = self.unrelated()
        self.write_record(cfg, child.pid, started=probe.started + "9", jar=str(cfg.jar_path))
        with self.assertRaises(NotRunning):
            send_command(cfg, "say hello")
        self.assertIsNone(child.poll())
        self.assertFalse(cfg.pid_path.exists())

    def test_stop_refuses_when_the_pid_file_has_no_identity(self) -> None:
        cfg = self.make()
        child = self.spawn_unrelated()
        # A legacy pid-only file cannot identify the process behind the pid.
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        cfg.pid_path.write_text(f"{child.pid}\n", encoding="utf-8")
        with self.assertRaises(LifecycleError) as caught:
            stop_server(cfg, timeout=0.2)
        message = str(caught.exception)
        self.assertIn("refusing to stop", message)
        self.assertIn("no signal", message)
        self.assertIsNone(child.poll(), "unknown identity must never be signalled")
        self.assertTrue(cfg.pid_path.exists())
        cfg.pid_path.unlink()

    def test_status_reports_an_unverified_pid_without_touching_it(self) -> None:
        cfg = self.make()
        child = self.spawn_unrelated()
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        cfg.pid_path.write_text(f"{child.pid}\n", encoding="utf-8")
        state = status(cfg)
        self.assertFalse(state.running)
        self.assertFalse(state.stale_pid_file)
        self.assertEqual(state.identity, lifecycle.UNKNOWN)
        self.assertIsNone(child.poll())
        self.assertTrue(cfg.pid_path.exists())
        cfg.pid_path.unlink()

    def test_stop_refuses_when_no_probe_can_inspect_the_pid(self) -> None:
        cfg = self.make()
        child, probe = self.unrelated("-jar", str(cfg.jar_path), "nogui")
        self.write_record(cfg, child.pid, started=probe.started, jar=str(cfg.jar_path))
        with mock.patch.object(identity, "probe_process", return_value=None):
            with self.assertRaises(LifecycleError) as caught:
                stop_server(cfg, timeout=0.2)
            self.assertIn("no signal", str(caught.exception))
            state = status(cfg)
        self.assertFalse(state.running)
        self.assertFalse(state.stale_pid_file)
        self.assertEqual(state.identity, lifecycle.UNKNOWN)
        self.assertIsNone(child.poll())
        self.assertTrue(cfg.pid_path.exists())
        cfg.pid_path.unlink()

    def test_start_refuses_a_live_pid_whose_identity_is_unknown(self) -> None:
        cfg = self.make()
        child = self.spawn_unrelated()
        cfg.run_dir.mkdir(parents=True, exist_ok=True)
        cfg.pid_path.write_text(f"{child.pid}\n", encoding="utf-8")
        with self.assertRaises(AlreadyRunning) as caught:
            start_server(cfg, ready_timeout=2.0)
        message = str(caught.exception)
        self.assertIn(str(child.pid), message)
        self.assertIn("could not be verified", message)
        self.assertIsNone(child.poll())
        self.assertEqual(lifecycle.read_pid_file(cfg.pid_path), child.pid)
        self.assertFalse(cfg.fifo_path.exists())
        self.assertFalse(cfg.log_path.exists())
        cfg.pid_path.unlink()

    def test_start_replaces_a_recycled_pid_file(self) -> None:
        cfg = self.make()
        child, probe = self.unrelated()
        self.write_record(cfg, child.pid, started=probe.started + "9", jar=str(cfg.jar_path))
        pid = start_server(cfg, ready_timeout=10.0)
        self.assertNotEqual(pid, child.pid)
        record = lifecycle.read_pid_record(cfg.pid_path)
        self.assertIsNotNone(record)
        self.assertEqual(record.pid, pid)
        self.assertEqual(identity.check_identity(record).verdict, identity.VERIFIED)
        self.assertIsNone(child.poll(), "the unrelated process must never be signalled")
        stop_server(cfg, timeout=10.0)
        self.assertIsNone(child.poll())

    def test_sigkill_is_not_sent_when_the_identity_changed(self) -> None:
        cfg = self.make(ignore_stop=True, ignore_sigterm=True)
        pid = start_server(cfg, ready_timeout=10.0)
        verified = identity.IdentityCheck(identity.VERIFIED, "verified")
        mismatch = identity.IdentityCheck(
            identity.MISMATCH, f"pid {pid} now belongs to a different process"
        )
        with mock.patch.object(
            lifecycle, "check_identity", side_effect=[verified, verified, verified, mismatch]
        ) as patched:
            outcome = stop_server(cfg, timeout=0.3, grace=0.3)
        self.assertEqual(patched.call_count, 4)
        self.assertTrue(outcome.was_running)
        self.assertEqual(outcome.forced, "sigterm")
        self.assertEqual(outcome.identity, lifecycle.MISMATCH)
        self.assertTrue(outcome.stale_pid_file)
        self.assertFalse(cfg.pid_path.exists())
        self.assertTrue(lifecycle.process_alive(pid, reap=True))
        os.kill(pid, signal.SIGKILL)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and lifecycle.process_alive(pid, reap=True):
            time.sleep(0.05)

    def test_sigkill_is_not_sent_when_the_identity_is_unknown(self) -> None:
        cfg = self.make(ignore_stop=True, ignore_sigterm=True)
        pid = start_server(cfg, ready_timeout=10.0)
        verified = identity.IdentityCheck(identity.VERIFIED, "verified")
        unknown = identity.IdentityCheck(identity.UNKNOWN, "no process probe available")
        with mock.patch.object(
            lifecycle, "check_identity", side_effect=[verified, verified, verified, unknown]
        ):
            with self.assertRaises(LifecycleError) as caught:
                stop_server(cfg, timeout=0.3, grace=0.3)
        message = str(caught.exception)
        self.assertIn("SIGKILL", message)
        self.assertIn("no signal", message)
        self.assertTrue(lifecycle.process_alive(pid, reap=True))
        self.assertTrue(cfg.pid_path.exists())


if __name__ == "__main__":
    unittest.main()

"""Identity unit tests: pid records, probe backends and verdicts.

Nothing here needs network access or Java: live processes are plain Python
children that just sleep, and every backend is also exercised through injected
fixtures (a fake /proc tree, fake ps output).
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import time
import unittest
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from testserver import identity
from testserver.identity import (
    MISMATCH,
    UNKNOWN,
    VERIFIED,
    PidRecord,
    check_identity,
    format_pid_record,
    probe_process,
    read_pid_record,
)


class ProbeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("identity-")
        self.addCleanup(_support.cleanup, self.scratch)

    def spawn(self, *args: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)", *args]
        )
        self.addCleanup(self._reap, proc)
        return proc

    def _reap(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)

    def wait_probe(self, pid: int, needle: str | None = None, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        probe = None
        while True:
            probe = probe_process(pid)
            if probe is not None and (needle is None or needle in probe.command):
                return probe
            if time.monotonic() >= deadline:
                self.fail(f"probe never described pid {pid}: {probe!r}")
            time.sleep(0.05)


class ProbeProcessTest(ProbeCase):
    def test_probe_describes_a_live_child_with_its_command_line(self) -> None:
        proc = self.spawn("-jar", "/tmp/other/server.jar", "nogui")
        probe = self.wait_probe(proc.pid, "/tmp/other/server.jar")
        self.assertEqual(probe.source, identity.probe_process(proc.pid).source)
        self.assertTrue(probe.started.startswith(probe.source + ":"))
        self.assertIn("/tmp/other/server.jar", probe.command)
        self.assertIn("nogui", probe.command)

    def test_probe_returns_none_for_a_dead_pid_and_for_pid_one(self) -> None:
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait()
        self.assertIsNone(probe_process(finished.pid))
        self.assertIsNone(probe_process(1))
        self.assertIsNone(probe_process(0))

    def test_probe_ps_reads_lstart_and_command(self) -> None:
        calls: list[tuple[int, str]] = []

        def fake_ps(pid: int, column: str) -> str | None:
            calls.append((pid, column))
            if column == "lstart":
                return "  Mon Dec  23 10:00:00  2026 \n"
            if column == "command":
                return "java -Xmx2G -jar /data/server.jar nogui\n"
            return None

        probe = identity.probe_ps(4242, runner=fake_ps)
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe.source, "ps")
        self.assertEqual(probe.started, "ps:Mon Dec 23 10:00:00 2026")
        self.assertEqual(probe.command, "java -Xmx2G -jar /data/server.jar nogui")
        self.assertEqual(calls, [(4242, "lstart"), (4242, "command")])

    def test_probe_ps_returns_none_when_ps_gives_nothing(self) -> None:
        self.assertIsNone(identity.probe_ps(4242, runner=lambda pid, column: None))
        self.assertIsNone(
            identity.probe_ps(
                4242,
                runner=lambda pid, column: "Mon Dec 23 10:00:00 2026" if column == "lstart" else None,
            )
        )

    def test_parse_proc_args_reads_exactly_argc_arguments(self) -> None:
        payload = (
            (4).to_bytes(4, sys.byteorder)
            + b"/usr/bin/java\x00\x00\x00\x00"
            + b"java\x00-Xmx2G\x00/data/server.jar\x00nogui\x00HOME=/root\x00"
        )
        self.assertEqual(
            identity._parse_proc_args(payload), "java -Xmx2G /data/server.jar nogui"
        )

    def test_parse_proc_args_rejects_short_or_empty_payloads(self) -> None:
        self.assertIsNone(identity._parse_proc_args(b""))
        self.assertIsNone(identity._parse_proc_args(b"\x00\x00"))
        self.assertIsNone(identity._parse_proc_args((0).to_bytes(4, sys.byteorder) + b"x\x00"))
        self.assertIsNone(identity._parse_proc_args((2).to_bytes(4, sys.byteorder) + b"no-nul"))


class ProbeLinuxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("proclinux-")
        self.addCleanup(_support.cleanup, self.scratch)
        self.proc = self.scratch / "proc"

    def write_proc(
        self,
        pid: int,
        *,
        stat: str | None,
        cmdline: bytes | None,
        btime: str | None,
        proc_root: pathlib.Path | None = None,
    ) -> None:
        root = self.proc if proc_root is None else proc_root
        entry = root / str(pid)
        entry.mkdir(parents=True, exist_ok=True)
        if stat is not None:
            (entry / "stat").write_text(stat, encoding="utf-8")
        if cmdline is not None:
            (entry / "cmdline").write_bytes(cmdline)
        if btime is not None:
            (root / "stat").write_text(f"cpu 0 0 0\nbtime {btime}\n", encoding="utf-8")

    def fake_stat(self, pid: int, starttime: str) -> str:
        # fields after comm: state (3), ppid.. (4-21), starttime (22) -> index 19
        after = ["S"] + ["0"] * 18 + [starttime] + ["0"] * 30
        return f"{pid} (java server) " + " ".join(after) + "\n"

    def test_probe_linux_reads_starttime_boot_time_and_cmdline(self) -> None:
        self.write_proc(
            4242,
            stat=self.fake_stat(4242, "123456"),
            cmdline=b"java\x00-Xmx2G\x00-jar\x00/data/server.jar\x00nogui\x00",
            btime="1700000000",
        )
        probe = identity.probe_linux(4242, proc_root=self.proc)
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe.source, "proc")
        self.assertEqual(probe.started, "proc:1700000000:123456")
        self.assertEqual(probe.command, "java -Xmx2G -jar /data/server.jar nogui")

    def test_probe_linux_handles_comm_with_spaces_and_parentheses(self) -> None:
        self.write_proc(
            77,
            stat="77 (weird ) name) " + " ".join(["R"] + ["0"] * 18 + ["99"]) + "\n",
            cmdline=b"java\x00-jar\x00/srv/server.jar\x00",
            btime="1699999999",
        )
        probe = identity.probe_linux(77, proc_root=self.proc)
        self.assertIsNotNone(probe)
        assert probe is not None
        self.assertEqual(probe.started, "proc:1699999999:99")

    def test_probe_linux_returns_none_when_pieces_are_missing(self) -> None:
        cases = {
            "absent": {"stat": None, "cmdline": b"java\x00", "btime": "1700000000"},
            "no-cmdline": {"stat": self.fake_stat(600, "1"), "cmdline": None, "btime": "1700000000"},
            "empty-cmdline": {"stat": self.fake_stat(600, "1"), "cmdline": b"", "btime": "1700000000"},
            "no-btime": {"stat": self.fake_stat(600, "1"), "cmdline": b"java\x00", "btime": None},
            "short-stat": {"stat": "600 (short) S 0\n", "cmdline": b"java\x00", "btime": "1700000000"},
            "non-numeric-start": {
                "stat": self.fake_stat(600, "not-a-number"),
                "cmdline": b"java\x00",
                "btime": "1700000000",
            },
        }
        for label, case in cases.items():
            with self.subTest(label=label):
                root = self.scratch / "proc" / label
                root.mkdir(parents=True, exist_ok=True)
                self.write_proc(600, proc_root=root, **case)
                self.assertIsNone(identity.probe_linux(600, proc_root=root))


class CheckIdentityTest(ProbeCase):
    def setUp(self) -> None:
        super().setUp()
        self.proc = self.spawn("-jar", "/tmp/other/server.jar", "nogui")
        self.probe = self.wait_probe(self.proc.pid, "/tmp/other/server.jar")

    def test_verified_when_start_time_and_jar_match(self) -> None:
        record = PidRecord(pid=self.proc.pid, started=self.probe.started, jar="/tmp/other/server.jar")
        check = check_identity(record)
        self.assertEqual(check.verdict, VERIFIED)
        self.assertEqual(check.source, self.probe.source)

    def test_mismatch_when_the_start_time_differs(self) -> None:
        record = PidRecord(pid=self.proc.pid, started=self.probe.started + "9", jar="/tmp/other/server.jar")
        check = check_identity(record)
        self.assertEqual(check.verdict, MISMATCH)
        self.assertIn("started at", check.detail)
        self.assertIn(str(self.proc.pid), check.detail)

    def test_mismatch_when_the_command_line_lacks_the_recorded_jar(self) -> None:
        record = PidRecord(pid=self.proc.pid, started=self.probe.started, jar="/tmp/elsewhere/server.jar")
        check = check_identity(record)
        self.assertEqual(check.verdict, MISMATCH)
        self.assertIn("/tmp/elsewhere/server.jar", check.detail)

    def test_unknown_without_a_recorded_identity(self) -> None:
        check = check_identity(PidRecord(pid=self.proc.pid))
        self.assertEqual(check.verdict, UNKNOWN)
        self.assertIn("no recorded process identity", check.detail)
        partial = check_identity(PidRecord(pid=self.proc.pid, started=self.probe.started))
        self.assertEqual(partial.verdict, UNKNOWN)

    def test_unknown_when_no_probe_can_inspect_the_pid(self) -> None:
        record = PidRecord(pid=self.proc.pid, started=self.probe.started, jar="/tmp/other/server.jar")
        with mock.patch.object(identity, "probe_process", return_value=None):
            check = check_identity(record)
        self.assertEqual(check.verdict, UNKNOWN)
        self.assertIn("could not inspect", check.detail)

    def test_unknown_when_the_probe_source_changed(self) -> None:
        # A record whose prefix names a backend this host cannot run at all
        # stays unknown: on macOS there is no "proc" backend (and on Linux no
        # "macos" one), so no probe can honour the recorded source.
        available = {getattr(b, "source", None) for b in identity._BACKENDS}
        other_source = next(
            source
            for source in ("proc", "macos", "linux", "weird")
            if source not in available
        )
        record = PidRecord(
            pid=self.proc.pid,
            started=f"{other_source}:something-else",
            jar="/tmp/other/server.jar",
        )
        check = check_identity(record)
        self.assertEqual(check.verdict, UNKNOWN)
        self.assertIn(other_source, check.detail)


class _FakeBackend:
    """A probe backend carrying the source token check_identity selects by."""

    def __init__(self, source: str, probe_fn):
        self.source = source
        self._probe_fn = probe_fn

    def __call__(self, pid: int):
        return self._probe_fn(pid)


class CheckIdentitySourceSelectionTest(unittest.TestCase):
    """check_identity must probe with the backend that recorded the identity.

    The capturing side picks the first backend that works at the moment of the
    fork/exec (on macOS the libproc/sysctl pair can briefly fail for a fresh
    child, so the ps fallback records "ps:..." start tokens). check_identity
    used to re-run the default priority order and then reject the record
    because the winning backend had a different source name, which made stop
    refuse to stop a perfectly healthy server. The check below must instead
    select the backend named by the recorded prefix (or fall back to the
    default order for records that only ps could ever produce here).
    """

    JAR = "/data/server.jar"

    def macos_probe(self, pid: int):
        return identity.ProcessProbe(
            source="macos", started="macos:1798017914.160747", command=f"java -jar {self.JAR} nogui"
        )

    def ps_probe(self, pid: int):
        return identity.ProcessProbe(
            source="ps",
            started="ps:Mon Dec 23 10:00:00 2026",
            command=f"java -jar {self.JAR} nogui",
        )

    def with_source(self, source: str, probe_fn):
        """Tag a fake backend with the source token real backends carry."""
        return _FakeBackend(source, probe_fn)

    def check_with_backends(self, record: PidRecord, backends) -> identity.IdentityCheck:
        with mock.patch.object(identity, "_BACKENDS", backends):
            return check_identity(record)

    def test_ps_record_is_checked_with_ps_when_macos_is_now_available(self) -> None:
        # The regression: recorded via ps, probe_process now prefers macos.
        record = PidRecord(pid=4242, started="ps:Mon Dec 23 10:00:00 2026", jar=self.JAR)
        backends = (
            self.with_source("macos", self.macos_probe),
            self.with_source("ps", self.ps_probe),
        )
        check = self.check_with_backends(record, backends)
        self.assertEqual(check.verdict, VERIFIED)
        self.assertEqual(check.source, "ps")

    def test_ps_record_stays_unknown_when_only_macos_answers(self) -> None:
        record = PidRecord(pid=4242, started="ps:Mon Dec 23 10:00:00 2026", jar=self.JAR)
        check = self.check_with_backends(
            record, (self.with_source("macos", self.macos_probe), lambda pid: None)
        )
        self.assertEqual(check.verdict, UNKNOWN)

    def test_macos_record_stays_unknown_when_macos_fails(self) -> None:
        record = PidRecord(pid=4242, started="macos:1798017914.160747", jar=self.JAR)
        check = self.check_with_backends(
            record,
            (
                self.with_source("macos", lambda pid: None),
                self.with_source("ps", self.ps_probe),
            ),
        )
        self.assertEqual(check.verdict, UNKNOWN)
        self.assertIn("could not inspect", check.detail)
        self.assertIn("macos", check.detail)

    def test_recorded_source_probe_reports_mismatch_for_start_and_jar(self) -> None:
        started = identity.ProcessProbe(
            source="ps", started="ps:Mon Dec 23 10:01:01 2026", command=f"java -jar {self.JAR} nogui"
        )
        record = PidRecord(pid=4242, started="ps:Mon Dec 23 10:00:00 2026", jar=self.JAR)
        check = self.check_with_backends(
            record, (self.with_source("macos", self.macos_probe), self.with_source("ps", lambda pid: started))
        )
        self.assertEqual(check.verdict, MISMATCH)
        self.assertIn("started at", check.detail)

        jar_mismatch = identity.ProcessProbe(
            source="ps",
            started="ps:Mon Dec 23 10:00:00 2026",
            command="java -jar /elsewhere/server.jar nogui",
        )
        record = PidRecord(pid=4242, started="ps:Mon Dec 23 10:00:00 2026", jar=self.JAR)
        check = self.check_with_backends(
            record,
            (self.with_source("macos", self.macos_probe), self.with_source("ps", lambda pid: jar_mismatch)),
        )
        self.assertEqual(check.verdict, MISMATCH)
        self.assertIn("/data/server.jar", check.detail)

    def test_unknown_recorded_source_string_is_refused(self) -> None:
        record = PidRecord(pid=4242, started="weird:1", jar=self.JAR)
        check = self.check_with_backends(
            record,
            (
                self.with_source("macos", self.macos_probe),
                self.with_source("ps", self.ps_probe),
            ),
        )
        self.assertEqual(check.verdict, UNKNOWN)
        self.assertIn("weird", check.detail)

    def test_live_ps_record_is_verified_on_a_host_without_macos(self) -> None:
        # On hosts whose default order has no macos/proc backend at all, a ps
        # record must still be verified by re-running the (only) backend.
        record = PidRecord(pid=4242, started="ps:Mon Dec 23 10:00:00 2026", jar=self.JAR)
        check = self.check_with_backends(record, (self.with_source("ps", self.ps_probe),))
        self.assertEqual(check.verdict, VERIFIED)


class PidRecordTest(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("pidrecord-")
        self.addCleanup(_support.cleanup, self.scratch)
        self.path = self.scratch / "server.pid"

    def test_round_trip_keeps_pid_start_time_and_jar(self) -> None:
        record = PidRecord(pid=4321, started="macos:1798017914.160747", jar="/data/server.jar")
        text = format_pid_record(record)
        self.path.write_text(text, encoding="utf-8")
        self.assertEqual(read_pid_record(self.path), record)
        self.assertTrue(json.loads(text)["started"].startswith("macos:"))
        self.assertTrue(record.has_identity)

    def test_legacy_pid_only_file_has_no_identity(self) -> None:
        self.path.write_text("  4321 \n", encoding="utf-8")
        record = read_pid_record(self.path)
        self.assertEqual(record, PidRecord(pid=4321, started=None, jar=None))
        self.assertFalse(record.has_identity)

    def test_invalid_or_missing_files_are_rejected(self) -> None:
        self.assertIsNone(read_pid_record(self.path))
        for text in ("", "   \n", "abc\n", "1\n", "0\n", "-5\n", "{", "[]", '{"pid": "7"}'):
            self.path.write_text(text, encoding="utf-8")
            self.assertIsNone(read_pid_record(self.path), text)
        self.path.write_text('{"pid": true, "started": "ps:x"}\n', encoding="utf-8")
        self.assertIsNone(read_pid_record(self.path))
        self.path.write_text('{"pid": 1, "started": "ps:x"}\n', encoding="utf-8")
        self.assertIsNone(read_pid_record(self.path))

    def test_non_string_identity_fields_degrade_to_unknown(self) -> None:
        self.path.write_text('{"pid": 4321, "started": 5, "jar": ["x"]}\n', encoding="utf-8")
        record = read_pid_record(self.path)
        self.assertEqual(record, PidRecord(pid=4321, started=None, jar=None))
        self.path.write_text('{"pid": 4321, "started": "ps:x", "jar": ""}\n', encoding="utf-8")
        self.assertEqual(read_pid_record(self.path), PidRecord(pid=4321, started="ps:x", jar=None))


if __name__ == "__main__":
    unittest.main()

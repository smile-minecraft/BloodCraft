"""CLI tests: argument wiring, exit codes, refusal paths and one end-to-end run.

The end-to-end run uses the fake java from _support, so it exercises start,
status, command, logs and stop through the real CLI entry point without any
download, JVM or real Minecraft server.
"""

from __future__ import annotations

import io
import os
import re
import subprocess
import sys
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

try:
    from . import _support
except ImportError:
    import _support

from testserver import cli, identity, lifecycle
from testserver.config import ENV_ACCEPT_EULA, ENV_DATA_DIR, EULA_URL, PROPERTIES_HEADER


class CliCase(unittest.TestCase):
    def setUp(self) -> None:
        self.scratch = _support.scratch_dir("cli-")
        self.addCleanup(_support.cleanup, self.scratch)
        self.fake_repo = self.scratch / "repo"
        self.fake_repo.mkdir()
        self.env = _support.make_env(self.scratch, BLOODCRAFT_TEST_JAVA="/nonexistent/java")
        self.config = None

    def run_cli(self, argv: list[str], env: dict[str, str] | None = None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main(argv, env=self.env if env is None else env, repo_root=self.fake_repo)
        return code, stdout.getvalue(), stderr.getvalue()


class CliOfflineTest(CliCase):
    def test_status_when_stopped_exits_3(self) -> None:
        code, out, err = self.run_cli(["status"])
        self.assertEqual(code, cli.EXIT_NOT_RUNNING)
        self.assertIn("stopped", out)
        self.assertEqual(err, "")

    def test_start_without_eula_environment_exits_4_and_prints_eula_url(self) -> None:
        env = _support.make_env(self.scratch, accept_eula=False, BLOODCRAFT_TEST_JAVA="/nonexistent/java")
        code, out, err = self.run_cli(["start"], env=env)
        self.assertEqual(code, cli.EXIT_EULA)
        self.assertEqual(out, "")
        self.assertIn(EULA_URL, err)
        self.assertIn("BLOODCRAFT_ACCEPT_EULA", err)
        self.assertFalse((self.scratch / "data" / "eula.txt").exists())
        self.assertFalse((self.scratch / "data" / "run").exists())

    def test_fetch_with_data_dir_inside_repo_is_refused_without_network(self) -> None:
        env = dict(self.env, BLOODCRAFT_TEST_DATA_DIR=str(self.fake_repo / "data"))
        code, out, err = self.run_cli(["fetch"], env=env)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("repository", err)
        self.assertFalse((self.fake_repo / "data").exists())

    def test_data_dir_flag_inside_repo_is_refused(self) -> None:
        code, out, err = self.run_cli(["fetch", "--data-dir", str(self.fake_repo / "nested")])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("repository", err)

    def test_fetch_with_jar_inside_repo_is_refused_without_network(self) -> None:
        env = dict(self.env, BLOODCRAFT_TEST_JAR=str(self.fake_repo / "server.jar"))
        code, out, err = self.run_cli(["fetch"], env=env)
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("server jar", err)
        self.assertIn("repository", err)

    def test_invalid_port_is_reported(self) -> None:
        code, out, err = self.run_cli(["status", "--port", "70000"])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("port", err)

    def test_start_with_missing_jar_reports_fetch_hint(self) -> None:
        code, out, err = self.run_cli(["start"])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("fetch", err)

    def test_command_when_stopped_fails(self) -> None:
        code, out, err = self.run_cli(["command", "say", "hi"])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("not running", err)

    def test_stop_when_stopped_succeeds(self) -> None:
        code, out, err = self.run_cli(["stop"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("not running", out)

    def test_logs_without_log_file_reports_path(self) -> None:
        code, out, err = self.run_cli(["logs"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("no log lines", out)
        self.assertIn("testserver.log", out)

        code, out, err = self.run_cli(["logs", "--path"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(out.strip(), str((self.scratch / "data" / "logs" / "testserver.log").resolve()))

    def test_usage_errors_exit_2(self) -> None:
        for argv in ([], ["bogus"]):
            with self.subTest(argv=argv):
                with redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as caught:
                        cli.main(argv, env=self.env, repo_root=self.fake_repo)
                self.assertEqual(caught.exception.code, 2)


class CliEndToEndTest(CliCase):
    def setUp(self) -> None:
        super().setUp()
        self.java = _support.write_fake_java(self.scratch)
        self.env = _support.make_env(self.scratch, BLOODCRAFT_TEST_JAVA=str(self.java))
        self.data_dir = (self.scratch / "data").resolve()
        self.jar = self.data_dir / "server-26.1.2.jar"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.jar.write_bytes(b"fake jar placeholder")
        self.addCleanup(self._kill_guard)

    def _kill_guard(self) -> None:
        pid_path = self.data_dir / "run" / "server.pid"
        pid = lifecycle.read_pid_file(pid_path)
        if pid is not None and pid != os.getpid() and lifecycle.process_alive(pid, reap=True):
            self.run_cli(["stop"])

    def wait_for_log(self, needle: str, timeout: float = 10.0) -> str:
        deadline = time.monotonic() + timeout
        log_path = self.data_dir / "logs" / "testserver.log"
        while time.monotonic() < deadline:
            if log_path.is_file():
                text = log_path.read_text(encoding="utf-8")
                if needle in text:
                    return text
            time.sleep(0.05)
        self.fail(f"log never contained {needle!r}")

    def test_start_command_status_logs_stop_round_trip(self) -> None:
        code, out, err = self.run_cli(
            [
                "start",
                "--port",
                "25601",
                "--memory",
                "1G",
                "--view-distance",
                "4",
                "--no-flat",
            ]
        )
        self.assertEqual(code, cli.EXIT_OK, err)
        self.assertIn("started pid", out)
        self.assertIn("127.0.0.1:25601", out)
        self.assertEqual(err, "")

        properties = (self.data_dir / "server.properties").read_text(encoding="utf-8")
        self.assertTrue(properties.startswith(PROPERTIES_HEADER))
        self.assertIn("server-ip=127.0.0.1", properties)
        self.assertIn("online-mode=false", properties)
        self.assertIn("server-port=25601", properties)
        self.assertIn("view-distance=4", properties)
        self.assertIn("simulation-distance=4", properties)
        self.assertIn("level-type=minecraft" + chr(92) + ":normal", properties)
        self.assertIn("generate-structures=true", properties)
        self.assertEqual((self.data_dir / "eula.txt").read_text(encoding="utf-8"), "eula=true\n")

        log = self.wait_for_log('Done (0.001s)! For help, type "help"')
        self.assertIn("-Xmx1G", log)
        self.assertIn("-jar", log)
        self.assertIn(str(self.jar), log)

        code, out, err = self.run_cli(["status", "--port", "25601"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertIn("running", out)
        self.assertIn("127.0.0.1:25601", out)

        code, out, err = self.run_cli(["command", "say", "hello", "cli"])
        self.assertEqual(code, cli.EXIT_OK, err)
        self.assertIn("sent: say hello cli", out)
        self.wait_for_log("console: say hello cli")

        code, out, err = self.run_cli(["logs", "--lines", "2"])
        self.assertEqual(code, cli.EXIT_OK, err)
        self.assertEqual(out.strip().splitlines()[-1], "console: say hello cli")

        code, out, err = self.run_cli(["start", "--port", "25601"])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertIn("already running", err)

        code, out, err = self.run_cli(["stop"])
        self.assertEqual(code, cli.EXIT_OK, err)
        self.assertIn("stopped pid", out)
        self.assertIn("cleanly", out)
        self.assertFalse((self.data_dir / "run" / "server.pid").exists())

        code, out, err = self.run_cli(["status"])
        self.assertEqual(code, cli.EXIT_NOT_RUNNING)
        self.assertIn("stopped", out)

        # Second run reuses the same data directory and rotates the log.
        code, out, err = self.run_cli(["start"])
        self.assertEqual(code, cli.EXIT_OK, err)
        previous = (self.data_dir / "logs" / "testserver.prev.log").read_text(encoding="utf-8")
        self.assertIn("console: say hello cli", previous)
        code, out, err = self.run_cli(["stop"])
        self.assertEqual(code, cli.EXIT_OK, err)

    def test_flat_world_is_the_default(self) -> None:
        code, out, err = self.run_cli(["start"])
        self.assertEqual(code, cli.EXIT_OK, err)
        properties = (self.data_dir / "server.properties").read_text(encoding="utf-8")
        self.assertIn("level-type=minecraft" + chr(92) + ":flat", properties)
        self.assertIn("generate-structures=false", properties)
        self.assertIn("server-port=25571", properties)
        self.assertIn("view-distance=6", properties)
        code, out, err = self.run_cli(["stop"])
        self.assertEqual(code, cli.EXIT_OK, err)

    def test_wait_for_log_uses_real_log_path(self) -> None:
        code, _, err = self.run_cli(["start"])
        self.assertEqual(code, cli.EXIT_OK, err)
        self.assertRegex(self.wait_for_log("fake server pid"), re.compile(r"fake server pid \d+"))
        code, _, err = self.run_cli(["stop"])
        self.assertEqual(code, cli.EXIT_OK, err)


class CliRecycledPidTest(CliCase):
    """CLI behaviour when the pid file points at an unrelated live process."""

    def setUp(self) -> None:
        super().setUp()
        self.data_dir = (self.scratch / "data").resolve()
        self.jar = self.data_dir / "server-26.1.2.jar"
        self.pid_path = self.data_dir / "run" / "server.pid"

    def spawn_unrelated(self) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"]
        )
        self.addCleanup(self._reap, proc)
        return proc

    def _reap(self, proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)

    def wait_probe(self, pid: int, needle: str | None = None, timeout: float = 5.0):
        deadline = time.monotonic() + timeout
        while True:
            probe = identity.probe_process(pid)
            if probe is not None and (needle is None or needle in probe.command):
                return probe
            if time.monotonic() >= deadline:
                self.fail(f"probe never described pid {pid}")
            time.sleep(0.05)

    def write_record(self, pid: int, *, started: str, jar: str | None = None) -> None:
        self.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.pid_path.write_text(
            identity.format_pid_record(
                identity.PidRecord(pid=pid, started=started, jar=jar or str(self.jar))
            ),
            encoding="utf-8",
        )

    def test_status_reports_a_recycled_pid_as_stale_without_signalling(self) -> None:
        child = self.spawn_unrelated()
        probe = self.wait_probe(child.pid, "time.sleep(60)")
        self.write_record(child.pid, started=probe.started + "9")
        code, out, err = self.run_cli(["status"])
        self.assertEqual(code, cli.EXIT_NOT_RUNNING)
        self.assertIn("stale", out)
        self.assertIn("no signal", out)
        self.assertEqual(err, "")
        self.assertIsNone(child.poll(), "the unrelated process must never be signalled")
        self.assertFalse(self.pid_path.exists())

    def test_stop_reports_a_recycled_pid_without_signalling(self) -> None:
        child = self.spawn_unrelated()
        probe = self.wait_probe(child.pid, "time.sleep(60)")
        self.write_record(child.pid, started=probe.started + "9")
        code, out, err = self.run_cli(["stop"])
        self.assertEqual(code, cli.EXIT_OK, err)
        self.assertIn("not running", out)
        self.assertIn("stale", out)
        self.assertEqual(err, "")
        self.assertIsNone(child.poll(), "the unrelated process must never be signalled")
        self.assertFalse(self.pid_path.exists())

    def test_cli_reads_the_process_environment_when_env_is_not_injected(self) -> None:
        child = self.spawn_unrelated()
        probe = self.wait_probe(child.pid, "time.sleep(60)")
        self.write_record(child.pid, started=probe.started + "9")
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.dict(
            os.environ,
            {ENV_DATA_DIR: str(self.data_dir), ENV_ACCEPT_EULA: "1"},
            clear=False,
        ):
            with redirect_stdout(out), redirect_stderr(err):
                code = cli.main(["status"], repo_root=self.fake_repo)
        self.assertEqual(code, cli.EXIT_NOT_RUNNING)
        self.assertIn("stale", out.getvalue())
        self.assertEqual(err.getvalue(), "")
        self.assertFalse(self.pid_path.exists())
        self.assertIsNone(child.poll(), "the unrelated process must never be signalled")

    def test_status_and_stop_refuse_an_unverified_pid(self) -> None:
        child = self.spawn_unrelated()
        self.pid_path.parent.mkdir(parents=True, exist_ok=True)
        self.pid_path.write_text(f"{child.pid}\n", encoding="utf-8")
        code, out, err = self.run_cli(["status"])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertEqual(out, "")
        self.assertIn("could not be verified", err)
        self.assertIn("check the process manually", err)
        self.assertIsNone(child.poll())

        code, out, err = self.run_cli(["stop"])
        self.assertEqual(code, cli.EXIT_ERROR)
        self.assertEqual(out, "")
        self.assertIn("refusing to stop", err)
        self.assertIn("no signal", err)
        self.assertIsNone(child.poll())
        self.assertTrue(self.pid_path.exists())
        self.pid_path.unlink()


if __name__ == "__main__":
    unittest.main()

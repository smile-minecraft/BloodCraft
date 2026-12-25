"""Background start/stop/status/console control for the local test server.

The server runs detached with:
  * a named pipe (FIFO) opened read-write as its stdin, so console commands can
    be injected from other processes without ever reaching EOF;
  * stdout/stderr appended to logs/testserver.log, rotated per start so a
    readiness line can never be mistaken for one from a previous run;
  * run/server.pid holding the single allowed server pid together with the
    identity recorded at start (process start time and jar path, see
    identity.py); it blocks a second start while that pid is alive and is
    treated as stale otherwise.

Stopping sends the vanilla "stop" console command, waits for a clean exit, and
only escalates to SIGTERM and then SIGKILL when the graceful window expires.
Every pid is re-verified against its recorded identity before it is signalled
(and again before SIGKILL), so a recycled pid is never touched.
"""

from __future__ import annotations

import errno
import hashlib
import os
import pathlib
import re
import signal
import stat
import subprocess
import time
from dataclasses import dataclass

from .config import ENV_ACCEPT_EULA, Config, EULA_URL, render_server_properties
from .identity import (
    MISMATCH,
    UNKNOWN,
    VERIFIED,
    PidRecord,
    check_identity,
    format_pid_record,
    probe_process,
    read_pid_record,
)

READY_PATTERN = re.compile(r'Done \(\d+(?:\.\d+)?s\)! For help, type "help"')
LOG_TAIL_BYTES = 1 << 18
DEFAULT_READY_TIMEOUT = 180.0
DEFAULT_STOP_TIMEOUT = 60.0
DEFAULT_FORCE_GRACE = 5.0
DEFAULT_LOG_LINES = 60
DEFAULT_POLL_INTERVAL = 0.05
DEFAULT_IDENTITY_TIMEOUT = 10.0


class LifecycleError(RuntimeError):
    """Base class for start/stop/console failures."""


class EulaNotAccepted(LifecycleError):
    """BLOODCRAFT_ACCEPT_EULA=1 was not set, so eula.txt must not be written."""

    def __init__(self) -> None:
        super().__init__(
            "the Minecraft EULA has not been accepted, so eula.txt was not written and the "
            f"server was not started. Read the EULA at {EULA_URL} and, only if you accept it, "
            f"re-run with {ENV_ACCEPT_EULA}=1 in the environment"
        )


class AlreadyRunning(LifecycleError):
    """The pid file points at a live process."""


class NotRunning(LifecycleError):
    """No live server process is recorded."""


class ServerStartError(LifecycleError):
    """The server did not reach its ready line or died during startup."""


@dataclass(frozen=True)
class ServerStatus:
    running: bool
    pid: int | None
    stale_pid_file: bool
    identity: str = "none"
    detail: str | None = None


@dataclass(frozen=True)
class StopOutcome:
    pid: int | None
    was_running: bool
    forced: str | None
    stale_pid_file: bool
    identity: str = "none"
    detail: str | None = None


@dataclass(frozen=True)
class _Escalation:
    exited: bool
    forced: str | None
    stale_detail: str | None = None


def _atomic_write(path: pathlib.Path, text: str) -> None:
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def require_eula(config: Config) -> None:
    if not config.accept_eula:
        raise EulaNotAccepted()


def write_eula(config: Config) -> None:
    """Write eula=true only when BLOODCRAFT_ACCEPT_EULA=1 was set."""
    require_eula(config)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    _atomic_write(config.eula_path, "eula=true\n")


def write_server_properties(config: Config) -> pathlib.Path:
    existing = None
    if config.properties_path.is_file():
        existing = config.properties_path.read_text(encoding="utf-8")
    _atomic_write(config.properties_path, render_server_properties(config, existing))
    return config.properties_path


def server_argv(config: Config) -> list[str]:
    return [
        config.java_bin,
        f"-Xmx{config.memory}",
        "-jar",
        str(config.jar_path),
        "nogui",
    ]


def read_pid_file(path: pathlib.Path) -> int | None:
    record = read_pid_record(path)
    return None if record is None else record.pid


def _try_reap(pid: int) -> None:
    try:
        os.waitpid(pid, os.WNOHANG)
    except (ChildProcessError, OSError):
        pass


def process_alive(pid: int, *, reap: bool = False) -> bool:
    if reap:
        _try_reap(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno == errno.EPERM
    return True


def status(config: Config) -> ServerStatus:
    record = read_pid_record(config.pid_path)
    if record is None:
        stale = config.pid_path.exists()
        return ServerStatus(running=False, pid=None, stale_pid_file=stale)
    if not process_alive(record.pid):
        return ServerStatus(
            running=False, pid=record.pid, stale_pid_file=True, identity="gone"
        )
    check = check_identity(record)
    if check.verdict == VERIFIED:
        return ServerStatus(
            running=True,
            pid=record.pid,
            stale_pid_file=False,
            identity=VERIFIED,
            detail=check.detail,
        )
    if check.verdict == MISMATCH:
        # The pid is alive but it is not the server recorded in the pid file:
        # drop the stale pid file and never signal that unrelated process.
        config.pid_path.unlink(missing_ok=True)
        return ServerStatus(
            running=False,
            pid=record.pid,
            stale_pid_file=True,
            identity=MISMATCH,
            detail=check.detail,
        )
    return ServerStatus(
        running=False,
        pid=record.pid,
        stale_pid_file=False,
        identity=UNKNOWN,
        detail=check.detail,
    )


def running_pid(config: Config) -> int | None:
    state = status(config)
    return state.pid if state.running else None


def verify_local_jar(config: Config) -> None:
    jar_path = config.jar_path
    if not jar_path.is_file():
        raise LifecycleError(
            f"server jar not found at {jar_path}; run \"mcserver.py fetch\" first"
        )
    sidecar = config.sha1_sidecar_path
    if sidecar.is_file():
        expected = sidecar.read_text(encoding="utf-8").strip().split()
        if expected:
            digest = hashlib.sha1()
            with open(jar_path, "rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            actual = digest.hexdigest()
            if actual != expected[0].lower():
                raise LifecycleError(
                    f"server jar {jar_path} has sha1 {actual} but {sidecar} records "
                    f"{expected[0]}; re-run \"mcserver.py fetch\" to restore it"
                )


def _ensure_fifo(config: Config) -> pathlib.Path:
    config.run_dir.mkdir(parents=True, exist_ok=True)
    fifo = config.fifo_path
    try:
        mode = os.lstat(fifo).st_mode
    except FileNotFoundError:
        os.mkfifo(fifo, 0o600)
        os.chmod(fifo, 0o600)
        return fifo
    if not stat.S_ISFIFO(mode):
        raise LifecycleError(
            f"console pipe path {fifo} exists but is not a named pipe; remove it and retry"
        )
    return fifo


def _rotate_log(config: Config) -> None:
    config.log_dir.mkdir(parents=True, exist_ok=True)
    if config.log_path.exists():
        os.replace(config.log_path, config.previous_log_path)


def read_log_text(config: Config, max_bytes: int = LOG_TAIL_BYTES) -> str:
    try:
        with open(config.log_path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            return handle.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def tail_log(config: Config, lines: int = DEFAULT_LOG_LINES) -> list[str]:
    if lines <= 0:
        return []
    return read_log_text(config).splitlines()[-lines:]


def _terminate_child(proc: subprocess.Popen) -> None:
    """Stop a child we launched ourselves (never a pid read from the pid file)."""
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=DEFAULT_FORCE_GRACE)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=DEFAULT_FORCE_GRACE)


def _capture_pid_record(
    config: Config,
    proc: subprocess.Popen,
    *,
    timeout: float = DEFAULT_IDENTITY_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
) -> PidRecord:
    """Wait until the freshly launched child exposes the identity we can verify.

    The child is only identifiable once exec has replaced the inherited command
    line with the one containing the server jar, so retry briefly. Failure is
    fatal: the child is terminated rather than leaving a server behind that
    status/stop could not verify.
    """
    jar = str(config.jar_path)
    deadline = time.monotonic() + timeout
    reason = "no process probe (/proc, libproc or ps) could inspect it"
    while True:
        returncode = proc.poll()
        if returncode is not None:
            config.pid_path.unlink(missing_ok=True)
            raise ServerStartError(
                f"server exited with code {returncode} before becoming ready (pid {proc.pid})\n"
                f"--- log tail ---\n{_log_tail_block(config)}"
            )
        probe = probe_process(proc.pid)
        if probe is not None:
            if jar in probe.command:
                return PidRecord(pid=proc.pid, started=probe.started, jar=jar)
            reason = f"its command line {probe.command!r} does not contain the jar path {jar}"
        if time.monotonic() >= deadline:
            break
        time.sleep(poll_interval)
    _terminate_child(proc)
    config.pid_path.unlink(missing_ok=True)
    raise ServerStartError(
        f"could not record the identity of pid {proc.pid} ({reason}); refusing to manage a "
        "server whose start time and command line cannot be verified, so it was terminated"
    )


def _detach_popen(proc: subprocess.Popen) -> None:
    """Release Popen's ownership of a child that intentionally outlives us.

    The started server is a daemon tracked by its pid file, not by a Python
    parent, so Popen must neither warn that it is still running nor try to reap
    it later. Reaping stays with stop_server/process_alive.
    """
    proc.returncode = 0
    proc._child_created = False  # type: ignore[attr-defined]


def _log_tail_block(config: Config) -> str:
    tail = tail_log(config, 20)
    return "\n".join(tail) if tail else "(log is empty)"


def start_server(
    config: Config,
    *,
    ready_timeout: float = DEFAULT_READY_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
    identity_timeout: float = DEFAULT_IDENTITY_TIMEOUT,
    argv: list[str] | None = None,
) -> int:
    """Launch the server in the background and wait for its ready line."""
    write_eula(config)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.run_dir.mkdir(parents=True, exist_ok=True)
    config.log_dir.mkdir(parents=True, exist_ok=True)

    record = read_pid_record(config.pid_path)
    if record is not None and process_alive(record.pid):
        check = check_identity(record)
        if check.verdict == UNKNOWN:
            raise AlreadyRunning(
                f"{config.pid_path} records pid {record.pid}, which is alive, but its identity "
                f"could not be verified ({check.detail}); refusing to start a second server or "
                "touch that process. Check it manually and remove the pid file only if it is "
                "not the test server"
            )
        if check.verdict == VERIFIED:
            raise AlreadyRunning(
                f"test server is already running (pid {record.pid}, pid file {config.pid_path}); "
                "run stop first"
            )
        # MISMATCH: the pid belongs to another process, so the pid file is stale.
    if config.pid_path.exists():
        config.pid_path.unlink()

    verify_local_jar(config)
    write_server_properties(config)
    fifo = _ensure_fifo(config)
    _rotate_log(config)

    command = list(argv) if argv is not None else server_argv(config)
    fifo_fd = os.open(fifo, os.O_RDWR)
    log_fd = os.open(config.log_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        proc = subprocess.Popen(
            command,
            stdin=fifo_fd,
            stdout=log_fd,
            stderr=subprocess.STDOUT,
            cwd=str(config.data_dir),
            start_new_session=True,
            close_fds=True,
        )
    except OSError as exc:
        raise ServerStartError(f"failed to launch {command[0]!r}: {exc}") from exc
    finally:
        os.close(fifo_fd)
        os.close(log_fd)

    record = _capture_pid_record(
        config, proc, timeout=identity_timeout, poll_interval=poll_interval
    )
    _atomic_write(config.pid_path, format_pid_record(record))
    started = time.monotonic()
    deadline = started + ready_timeout
    while True:
        log_text = read_log_text(config)
        returncode = proc.poll()
        if READY_PATTERN.search(log_text):
            if returncode is not None:
                config.pid_path.unlink(missing_ok=True)
                raise ServerStartError(
                    f"server pid {proc.pid} became ready and exited with code {returncode}\n"
                    f"--- log tail ---\n{_log_tail_block(config)}"
                )
            pid = proc.pid
            _detach_popen(proc)
            return pid
        if returncode is not None:
            config.pid_path.unlink(missing_ok=True)
            raise ServerStartError(
                f"server exited with code {returncode} before becoming ready "
                f"(pid {proc.pid})\n--- log tail ---\n{_log_tail_block(config)}"
            )
        if time.monotonic() >= deadline:
            proc.terminate()
            try:
                proc.wait(timeout=DEFAULT_FORCE_GRACE)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=DEFAULT_FORCE_GRACE)
            config.pid_path.unlink(missing_ok=True)
            raise ServerStartError(
                f"server pid {proc.pid} was not ready within {ready_timeout:g}s and was killed\n"
                f"--- log tail ---\n{_log_tail_block(config)}"
            )
        time.sleep(poll_interval)


def send_command(config: Config, line: str) -> None:
    """Write one console command line into the server's stdin pipe."""
    command = line.strip()
    if not command:
        raise LifecycleError("refusing to send an empty console command")
    if "\n" in command or "\r" in command:
        raise LifecycleError("console command must be a single line")
    record = read_pid_record(config.pid_path)
    if record is None or not process_alive(record.pid):
        raise NotRunning(
            f"test server is not running (no live pid in {config.pid_path}); start it first"
        )
    check = check_identity(record)
    if check.verdict == MISMATCH:
        config.pid_path.unlink(missing_ok=True)
        raise NotRunning(
            f"test server is not running ({check.detail}); removed the stale pid file "
            f"{config.pid_path}, start it first"
        )
    if check.verdict != VERIFIED:
        raise LifecycleError(
            f"refusing to send a console command to pid {record.pid}: {check.detail}; "
            "no command was sent, check the process manually"
        )
    fifo = config.fifo_path
    if not fifo.exists():
        raise LifecycleError(f"console pipe missing at {fifo}; restart the server")
    payload = (command + "\n").encode("utf-8")
    try:
        fd = os.open(fifo, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise LifecycleError(
            f"cannot open console pipe {fifo}: {exc}; is the server still running?"
        ) from exc
    try:
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
    except OSError as exc:
        raise LifecycleError(f"cannot write to console pipe {fifo}: {exc}") from exc
    finally:
        os.close(fd)


def _wait_for_exit(pid: int, seconds: float, poll_interval: float) -> bool:
    """Poll until pid is gone (True) or the grace window runs out (False)."""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if not process_alive(pid, reap=True):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


def _signal_pid(pid: int, number: int) -> bool:
    """Send a signal; False when the process was already gone."""
    try:
        os.kill(pid, number)
    except ProcessLookupError:
        return False
    except PermissionError as exc:
        raise LifecycleError(f"not allowed to signal pid {pid}: {exc}") from exc
    return True


def _escalate(
    config: Config,
    record: PidRecord,
    number: int,
    label: str,
    wait: float,
    poll_interval: float,
) -> _Escalation:
    """Re-verify the pid identity, then signal it; never signal a stranger."""
    pid = record.pid
    if not process_alive(pid, reap=True):
        return _Escalation(exited=True, forced=None)
    check = check_identity(record)
    if check.verdict == MISMATCH:
        config.pid_path.unlink(missing_ok=True)
        return _Escalation(exited=False, forced=None, stale_detail=check.detail)
    if check.verdict != VERIFIED:
        raise LifecycleError(
            f"refusing to send {label.upper()} to pid {pid}: {check.detail}; no signal was sent "
            f"and {config.pid_path} was left in place, check the process manually"
        )
    if not _signal_pid(pid, number):
        return _Escalation(exited=True, forced=None)
    return _Escalation(exited=_wait_for_exit(pid, wait, poll_interval), forced=label)


def stop_server(
    config: Config,
    *,
    timeout: float = DEFAULT_STOP_TIMEOUT,
    grace: float = DEFAULT_FORCE_GRACE,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
) -> StopOutcome:
    """Stop the server: console stop, then SIGTERM, then SIGKILL.

    The recorded identity is verified before anything is sent and again before
    each signal. A pid that now belongs to a different process is a stale pid
    file: it is removed and never signalled. If the identity cannot be checked
    at all, LifecycleError is raised and nothing is touched.
    """
    record = read_pid_record(config.pid_path)
    if record is None:
        stale = config.pid_path.exists()
        config.pid_path.unlink(missing_ok=True)
        return StopOutcome(pid=None, was_running=False, forced=None, stale_pid_file=stale)
    pid = record.pid
    if not process_alive(pid):
        config.pid_path.unlink(missing_ok=True)
        return StopOutcome(
            pid=pid, was_running=False, forced=None, stale_pid_file=True, identity="gone"
        )

    check = check_identity(record)
    if check.verdict == MISMATCH:
        config.pid_path.unlink(missing_ok=True)
        return StopOutcome(
            pid=pid,
            was_running=False,
            forced=None,
            stale_pid_file=True,
            identity=MISMATCH,
            detail=check.detail,
        )
    if check.verdict != VERIFIED:
        raise LifecycleError(
            f"refusing to stop pid {pid}: {check.detail}; no signal was sent and "
            f"{config.pid_path} was left in place, check the process manually"
        )

    try:
        send_command(config, "stop")
    except LifecycleError:
        pass

    forced: str | None = None
    stale_detail: str | None = None
    exited = _wait_for_exit(pid, timeout, poll_interval)
    if not exited:
        step = _escalate(config, record, signal.SIGTERM, "sigterm", grace, poll_interval)
        exited, stale_detail = step.exited, step.stale_detail
        forced = step.forced or forced
    if not exited and stale_detail is None:
        step = _escalate(
            config, record, signal.SIGKILL, "sigkill", max(grace, 1.0), poll_interval
        )
        exited, stale_detail = step.exited, step.stale_detail
        forced = step.forced or forced

    if stale_detail is not None:
        return StopOutcome(
            pid=pid,
            was_running=True,
            forced=forced,
            stale_pid_file=True,
            identity=MISMATCH,
            detail=stale_detail,
        )

    if process_alive(pid, reap=True):
        check = check_identity(record)
        if check.verdict == MISMATCH:
            config.pid_path.unlink(missing_ok=True)
            return StopOutcome(
                pid=pid,
                was_running=True,
                forced=forced,
                stale_pid_file=True,
                identity=MISMATCH,
                detail=check.detail,
            )
        if check.verdict != VERIFIED:
            raise LifecycleError(
                f"pid {pid} is still alive but its identity could not be verified "
                f"({check.detail}); refusing to clear {config.pid_path}, check the process manually"
            )
        raise LifecycleError(
            f"pid {pid} is still alive after stop/SIGTERM/SIGKILL; refusing to clear {config.pid_path}"
        )
    config.pid_path.unlink(missing_ok=True)
    return StopOutcome(
        pid=pid,
        was_running=True,
        forced=forced,
        stale_pid_file=False,
        identity=VERIFIED,
    )


"""Process identity checks so a stale pid file can never target a recycled pid.

`run/server.pid` stores, next to the pid, what identifies the process that was
started: its start time and the jar path that must appear in its command line.
`status`/`stop` verify both before they trust the pid:

  * a mismatch means the pid was recycled by an unrelated process; the pid file
    is treated as stale and removed, and **no signal is ever sent**;
  * an unavailable check (no probe backend, legacy pid file without recorded
    identity, probe source changed) is reported as `unknown`; nothing is
    signalled and the caller is told to check the process manually.

Probe backends, in order (the first one that can inspect the pid wins):

  * Linux: `/proc/<pid>/stat` start time (with `/proc/stat` boot time) and
    `/proc/<pid>/cmdline`;
  * macOS: `libproc` `proc_pidinfo(PROC_PIDTBSDINFO)` start time and
    `sysctl(KERN_PROCARGS2)` argv, both through `ctypes` (standard library);
  * any other POSIX: `ps -o lstart= -p <pid>` and
    `ps -ww -o command= -p <pid>`.

The recorded start token carries its backend prefix (for example
`macos:1798017914.160747`), and a verdict is only given when the same backend
can still be used; this keeps the check conservative across environments.
Checking also reuses the backend named by that prefix rather than the priority
order above: the capture side may fall back to `ps` for a process whose native
probe is briefly unavailable, and such a record must stay verifiable (and
refusable) through the same probe that recorded it.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import functools
import json
import pathlib
import subprocess
import sys
from dataclasses import dataclass

VERIFIED = "verified"
MISMATCH = "mismatch"
UNKNOWN = "unknown"
NONE = "none"

PS_TIMEOUT = 5.0
MACOS_CTL_KERN = 1
MACOS_KERN_PROCARGS2 = 49
MACOS_PROC_PIDTBSDINFO = 3
MACOS_ARGS_BUFFERS = (1 << 16, 1 << 20)


@dataclass(frozen=True)
class PidRecord:
    """Contents of `run/server.pid`: a pid plus the identity recorded at start."""

    pid: int
    started: str | None = None
    jar: str | None = None

    @property
    def has_identity(self) -> bool:
        return bool(self.started) and bool(self.jar)


@dataclass(frozen=True)
class ProcessProbe:
    """What could be observed about a live pid."""

    source: str
    started: str
    command: str


@dataclass(frozen=True)
class IdentityCheck:
    verdict: str
    detail: str
    source: str | None = None


def format_pid_record(record: PidRecord) -> str:
    payload = {"pid": record.pid, "started": record.started, "jar": record.jar}
    return json.dumps(payload, sort_keys=True) + "\n"


def read_pid_record(path: pathlib.Path) -> PidRecord | None:
    """Parse the pid file; legacy files holding only a pid carry no identity."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text:
        return None
    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        pid = payload.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
            return None
        started = payload.get("started")
        jar = payload.get("jar")
        return PidRecord(
            pid=pid,
            started=started if isinstance(started, str) and started else None,
            jar=jar if isinstance(jar, str) and jar else None,
        )
    if text.isdigit():
        pid = int(text)
        return PidRecord(pid=pid) if pid > 1 else None
    return None


def _decode_args(raw: bytes) -> str | None:
    parts = [chunk for chunk in raw.split(b"\x00") if chunk]
    if not parts:
        return None
    return " ".join(chunk.decode("utf-8", errors="replace") for chunk in parts)


def probe_linux(pid: int, proc_root: pathlib.Path = pathlib.Path("/proc")) -> ProcessProbe | None:
    """Start time + command line from procfs."""
    try:
        stat_text = (proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    close = stat_text.rfind(")")
    if close < 0:
        return None
    # fields after comm start at state (field 3); starttime is field 22 -> index 19
    fields = stat_text[close + 1 :].split()
    if len(fields) <= 19:
        return None
    starttime = fields[19]
    if not starttime.isdigit():
        return None
    try:
        boot_text = (proc_root / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    boot = ""
    for line in boot_text.splitlines():
        if line.startswith("btime "):
            boot = line.split()[1]
            break
    if not boot.isdigit():
        return None
    try:
        raw_cmdline = (proc_root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    command = _decode_args(raw_cmdline)
    if command is None:
        return None
    return ProcessProbe(source="proc", started=f"proc:{boot}:{starttime}", command=command)


class _ProcBsdInfo(ctypes.Structure):
    """struct proc_bsdinfo from <sys/proc_info.h> (macOS)."""

    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


@functools.lru_cache(maxsize=1)
def _libproc():
    candidates = [ctypes.util.find_library("proc"), "/usr/lib/libproc.dylib"]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            library = ctypes.CDLL(candidate)
            library.proc_pidinfo.argtypes = [
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint64,
                ctypes.c_void_p,
                ctypes.c_int,
            ]
            library.proc_pidinfo.restype = ctypes.c_int
        except Exception:
            continue
        return library
    return None


@functools.lru_cache(maxsize=1)
def _libc():
    candidates = [ctypes.util.find_library("c"), "/usr/lib/libSystem.B.dylib"]
    for candidate in candidates:
        if not candidate:
            continue
        try:
            library = ctypes.CDLL(candidate, use_errno=True)
            library.sysctl.argtypes = [
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            library.sysctl.restype = ctypes.c_int
        except Exception:
            continue
        return library
    return None


def _parse_proc_args(data: bytes) -> str | None:
    """KERN_PROCARGS2 layout: argc, exec path, NUL padding, argv..., env..."""
    if len(data) < 4:
        return None
    argc = int.from_bytes(data[:4], sys.byteorder)
    if argc <= 0:
        return None
    rest = data[4:]
    index = rest.find(b"\x00")
    if index < 0:
        return None
    while index < len(rest) and rest[index] == 0:
        index += 1
    args: list[str] = []
    for _ in range(argc):
        end = rest.find(b"\x00", index)
        if end < 0:
            end = len(rest)
        args.append(rest[index:end].decode("utf-8", errors="replace"))
        index = end + 1
    if not args:
        return None
    return " ".join(args)


def _macos_command(pid: int) -> str | None:
    library = _libc()
    if library is None:
        return None
    mib = (ctypes.c_int * 3)(MACOS_CTL_KERN, MACOS_KERN_PROCARGS2, pid)
    for capacity in MACOS_ARGS_BUFFERS:
        buffer = ctypes.create_string_buffer(capacity)
        size = ctypes.c_size_t(capacity)
        result = library.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0)
        if result == 0:
            return _parse_proc_args(buffer.raw[: size.value])
        if ctypes.get_errno() != errno.ENOMEM:
            return None
    return None


def probe_macos(pid: int) -> ProcessProbe | None:
    """Start time from libproc, argv from sysctl KERN_PROCARGS2."""
    proc = _libproc()
    if proc is None:
        return None
    info = _ProcBsdInfo()
    size = ctypes.sizeof(info)
    filled = proc.proc_pidinfo(pid, MACOS_PROC_PIDTBSDINFO, 0, ctypes.byref(info), size)
    if filled != size or info.pbi_pid != pid:
        return None
    command = _macos_command(pid)
    if command is None:
        return None
    started = f"macos:{info.pbi_start_tvsec}.{info.pbi_start_tvusec}"
    return ProcessProbe(source="macos", started=started, command=command)


def _run_ps(pid: int, column: str) -> str | None:
    try:
        finished = subprocess.run(
            ["ps", "-ww", "-o", f"{column}=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=PS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if finished.returncode != 0:
        return None
    text = finished.stdout.strip()
    return text or None


def probe_ps(pid: int, *, runner=None) -> ProcessProbe | None:
    """Fallback probe through ps (start time in whole seconds, full command)."""
    read = runner if runner is not None else _run_ps
    raw_started = read(pid, "lstart")
    if not raw_started:
        return None
    started = " ".join(raw_started.split())
    if not started:
        return None
    raw_command = read(pid, "command")
    command = "" if raw_command is None else raw_command.strip()
    if not command:
        return None
    return ProcessProbe(source="ps", started=f"ps:{started}", command=command)


def _default_backends():
    if sys.platform == "darwin":
        return (probe_macos, probe_ps)
    if sys.platform.startswith("linux"):
        return (probe_linux, probe_ps)
    return (probe_ps,)


_BACKENDS = _default_backends()


def probe_process(pid: int, backends=None) -> ProcessProbe | None:
    """Inspect pid with the first backend that works; None when none can.

    `backends` overrides the default priority order; check_identity uses it to
    probe with the backend that recorded the pid file identity.
    """
    if pid <= 1:
        return None
    for backend in (_BACKENDS if backends is None else backends):
        try:
            probe = backend(pid)
        except Exception:
            probe = None
        if probe is not None:
            return probe
    return None


# Source tokens map a recorded start-time prefix back to the backend that
# produced it, so check_identity can reuse the same probe for the comparison.
probe_macos.source = "macos"
probe_linux.source = "proc"
probe_ps.source = "ps"


def _backend_for_source(source: str):
    """The probe backend whose source token equals the recorded prefix."""
    for backend in _BACKENDS:
        if getattr(backend, "source", None) == source:
            return backend
    return None


def check_identity(record: PidRecord) -> IdentityCheck:
    """Compare the recorded identity with the live process behind the pid.

    The probe used for the comparison is chosen by the source recorded at
    start time, not by the default priority order: a record captured through
    the ps fallback (for example when the macos probes briefly failed for a
    freshly forked child) must stay comparable with ps later, even when the
    higher-priority backend works again by then. When the recorded source has
    no matching backend in this process, the default order decides: on a host
    where only ps exists, "ps" is both the recorded and the only source.
    """
    if not record.has_identity:
        return IdentityCheck(
            UNKNOWN,
            f"pid {record.pid} has no recorded process identity (start time and jar path)",
        )
    recorded_source = record.started.split(":", 1)[0]
    backend = _backend_for_source(recorded_source)
    # Call through the module-global name so tests can replace the probing
    # itself; only the selection of which backend runs changes here.
    probe = probe_process(record.pid, (backend,) if backend is not None else None)
    if probe is None:
        return IdentityCheck(
            UNKNOWN,
            f"could not inspect pid {record.pid} with the {recorded_source} probe "
            f"(no /proc, libproc or ps available)",
        )
    if backend is None and probe.source != recorded_source:
        return IdentityCheck(
            UNKNOWN,
            f"pid {record.pid} was recorded from the {recorded_source} probe but can only be "
            f"checked with the {probe.source} probe now",
        )
    if probe.started != record.started:
        return IdentityCheck(
            MISMATCH,
            f"pid {record.pid} now belongs to a process started at {probe.started}, "
            f"but the pid file records {record.started}",
        )
    if record.jar not in probe.command:
        return IdentityCheck(
            MISMATCH,
            f"the command line of pid {record.pid} does not contain the recorded server jar "
            f"{record.jar}",
        )
    return IdentityCheck(
        VERIFIED,
        f"pid {record.pid} matches the recorded start time {record.started} and jar {record.jar}",
        probe.source,
    )

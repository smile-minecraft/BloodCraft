"""Shared helpers for the testserver unit tests (no network, no Java, no repo writes).

Scratch directories live under <repo>/.tmp/testserver-tests (gitignored) so the
tests never touch the system disk or the default external data directory.
"""

from __future__ import annotations

import pathlib
import shutil
import sys
import tempfile

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parents[2]
REPO_ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

SCRATCH_BASE = REPO_ROOT / ".tmp" / "testserver-tests"

FAKE_SERVER_TEMPLATE = '''\
import os
import signal
import sys
import time

IGNORE_STOP = {ignore_stop}
IGNORE_SIGTERM = {ignore_sigterm}
NO_READY = {no_ready}
EXIT_EARLY = {exit_early}

if IGNORE_SIGTERM:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)

print("fake server pid " + str(os.getpid()), flush=True)
print("argv: " + " ".join(sys.argv[1:]), flush=True)
print("fake minecraft server booting", flush=True)
if EXIT_EARLY:
    print("fake server failed to load properties", flush=True)
    sys.exit(3)
if NO_READY:
    while True:
        time.sleep(0.2)
print('Done (0.001s)! For help, type "help"', flush=True)
while True:
    line = sys.stdin.readline()
    if not line:
        time.sleep(0.05)
        continue
    command = line.strip()
    print("console: " + command, flush=True)
    if command == "stop" and not IGNORE_STOP:
        print("Stopping the server", flush=True)
        break
print("fake server exiting", flush=True)
'''


def scratch_dir(prefix: str = "case-") -> pathlib.Path:
    SCRATCH_BASE.mkdir(parents=True, exist_ok=True)
    return pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=SCRATCH_BASE))


def cleanup(path: pathlib.Path) -> None:
    shutil.rmtree(path, ignore_errors=True)


def make_env(scratch: pathlib.Path, *, accept_eula: bool = True, data_name: str = "data", **extra: str) -> dict[str, str]:
    """Environment pointing every path at scratch (which is outside fake_repo)."""
    env = {
        "BLOODCRAFT_TEST_DATA_DIR": str(scratch / data_name),
        "BLOODCRAFT_TEST_PORT": "25571",
    }
    if accept_eula:
        env["BLOODCRAFT_ACCEPT_EULA"] = "1"
    env.update(extra)
    return env


def make_config(scratch: pathlib.Path, *, accept_eula: bool = True, data_name: str = "data", **extra: str):
    from testserver.config import Config

    fake_repo = scratch / "repo"
    fake_repo.mkdir(parents=True, exist_ok=True)
    env = make_env(scratch, accept_eula=accept_eula, data_name=data_name, **extra)
    return Config.from_env(env, repo_root=fake_repo)


def write_fake_java(
    scratch: pathlib.Path,
    *,
    name: str = "fake",
    ignore_stop: bool = False,
    ignore_sigterm: bool = False,
    no_ready: bool = False,
    exit_early: bool = False,
) -> pathlib.Path:
    """Write a fake "java" launcher: a /bin/sh wrapper around a Python fake server.

    The fake server prints the vanilla ready line, reads console commands from
    stdin and exits on "stop"; it never needs a JVM.
    """
    directory = scratch / "fake-java"
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / f"{name}.py"
    script.write_text(
        FAKE_SERVER_TEMPLATE.format(
            ignore_stop=ignore_stop,
            ignore_sigterm=ignore_sigterm,
            no_ready=no_ready,
            exit_early=exit_early,
        ),
        encoding="utf-8",
    )
    wrapper = directory / f"{name}.sh"
    wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    return wrapper

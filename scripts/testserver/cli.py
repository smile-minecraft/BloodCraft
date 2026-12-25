"""Command line front end for the local vanilla Minecraft test server.

Exit codes:
  0  success (status: server is running)
  1  configuration, fetch or lifecycle failure
  2  argparse usage error
  3  status: server is not running
  4  the Minecraft EULA has not been accepted (BLOODCRAFT_ACCEPT_EULA=1 missing)
"""

from __future__ import annotations

import argparse
import pathlib
import sys
from typing import Mapping, Sequence

from .config import Config, ConfigError, ENV_DATA_DIR, ENV_JAR
from .fetch import FetchError, fetch_jar
from .identity import MISMATCH, UNKNOWN
from .lifecycle import (
    DEFAULT_LOG_LINES,
    DEFAULT_READY_TIMEOUT,
    DEFAULT_STOP_TIMEOUT,
    EulaNotAccepted,
    LifecycleError,
    send_command,
    start_server,
    status,
    stop_server,
    tail_log,
)

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NOT_RUNNING = 3
EXIT_EULA = 4


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=None, help=f"data directory outside the repo (env {ENV_DATA_DIR})")
    common.add_argument("--jar", default=None, help=f"server jar path outside the repo (env {ENV_JAR})")
    common.add_argument("--version", default=None, help="Minecraft version id (default 26.1.2)")
    common.add_argument("--port", default=None, help="fixed server port bound on 127.0.0.1 (default 25565)")
    common.add_argument("--memory", default=None, help="JVM max heap, for example 2G (default 2G)")
    common.add_argument("--view-distance", default=None, help="server view-distance (default 6)")
    shape = common.add_mutually_exclusive_group()
    shape.add_argument("--flat", dest="flat", action="store_true", default=None, help="flat world (default)")
    shape.add_argument("--no-flat", dest="flat", action="store_false", default=None, help="normal terrain instead of flat")

    parser = argparse.ArgumentParser(
        prog="mcserver.py",
        description="Run a loopback-only, offline-mode vanilla Minecraft Java server for tests.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    subparsers.add_parser(
        "fetch", parents=[common], help="download server.jar from Mojang's manifest and verify its sha1"
    )
    start = subparsers.add_parser(
        "start", parents=[common], help="start the server in the background and wait until it is ready"
    )
    start.add_argument("--ready-timeout", type=float, default=DEFAULT_READY_TIMEOUT, help="seconds to wait for readiness")
    stop = subparsers.add_parser("stop", parents=[common], help="stop the running server cleanly")
    stop.add_argument("--timeout", type=float, default=DEFAULT_STOP_TIMEOUT, help="seconds to wait for a clean exit")
    subparsers.add_parser("status", parents=[common], help="print whether the server is running")
    command = subparsers.add_parser("command", parents=[common], help="send one console command to the running server")
    command.add_argument("words", nargs="+", metavar="WORD", help="console command, for example: command say hello")
    logs = subparsers.add_parser("logs", parents=[common], help="print the tail of the captured server log")
    logs.add_argument("--lines", type=int, default=DEFAULT_LOG_LINES, help="number of trailing lines")
    logs.add_argument("--path", action="store_true", help="print the log file path instead of its contents")
    return parser


def _overrides(args: argparse.Namespace) -> dict[str, object]:
    keys = ("data_dir", "jar", "version", "port", "memory", "view_distance")
    overrides: dict[str, object] = {
        key: getattr(args, key) for key in keys if getattr(args, key) is not None
    }
    if getattr(args, "flat", None) is not None:
        overrides["flat"] = args.flat
    return overrides


def _cmd_fetch(config: Config) -> int:
    outcome = fetch_jar(config, progress=print)
    state = "downloaded" if outcome.downloaded else "already present"
    print(f"{state}: {outcome.jar_path}")
    print(f"version:  {outcome.version}")
    print(f"sha1:     {outcome.sha1}")
    print(f"size:     {outcome.size} bytes")
    print(f"protocol: {outcome.protocol_note}")
    return EXIT_OK


def _cmd_start(config: Config, ready_timeout: float) -> int:
    pid = start_server(config, ready_timeout=ready_timeout)
    print(f"started pid {pid} on 127.0.0.1:{config.port}")
    print(f"data dir: {config.data_dir}")
    print(f"log:      {config.log_path}")
    return EXIT_OK


def _cmd_stop(config: Config, timeout: float) -> int:
    outcome = stop_server(config, timeout=timeout)
    if outcome.identity == MISMATCH and outcome.detail:
        escalation = f" (already escalated with {outcome.forced})" if outcome.forced else ""
        print(
            f"not running: {outcome.detail}{escalation}; removed the stale pid file "
            "without signalling that process"
        )
        return EXIT_OK
    if not outcome.was_running:
        suffix = "; removed a stale pid file" if outcome.stale_pid_file else ""
        print(f"not running{suffix}")
        return EXIT_OK
    if outcome.forced:
        print(f"stopped pid {outcome.pid} (forced with {outcome.forced})")
    else:
        print(f"stopped pid {outcome.pid} cleanly")
    return EXIT_OK


def _cmd_status(config: Config) -> int:
    state = status(config)
    if state.running:
        print(f"running: pid {state.pid}, 127.0.0.1:{config.port}, data dir {config.data_dir}")
        return EXIT_OK
    if state.identity == UNKNOWN:
        print(
            f"unknown: pid {state.pid} is alive but its identity could not be verified "
            f"({state.detail}); no signal was sent, check the process manually",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if state.identity == MISMATCH:
        print(
            f"stopped; stale pid file pointed at a different process ({state.detail}); "
            "removed it and sent no signal"
        )
        return EXIT_NOT_RUNNING
    suffix = "; stale pid file present" if state.stale_pid_file else ""
    print(f"stopped{suffix}")
    return EXIT_NOT_RUNNING


def _cmd_command(config: Config, line: str) -> int:
    send_command(config, line)
    print(f"sent: {line.strip()}")
    return EXIT_OK


def _cmd_logs(config: Config, lines: int, show_path: bool) -> int:
    if show_path:
        print(config.log_path)
        return EXIT_OK
    rows = tail_log(config, lines)
    if not rows:
        print(f"no log lines yet at {config.log_path}")
        return EXIT_OK
    print("\n".join(rows))
    return EXIT_OK


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    repo_root: pathlib.Path | None = None,
) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        config = Config.from_env(env, repo_root=repo_root, overrides=_overrides(args))
        if args.command == "fetch":
            return _cmd_fetch(config)
        if args.command == "start":
            return _cmd_start(config, args.ready_timeout)
        if args.command == "stop":
            return _cmd_stop(config, args.timeout)
        if args.command == "status":
            return _cmd_status(config)
        if args.command == "command":
            return _cmd_command(config, " ".join(args.words))
        if args.command == "logs":
            return _cmd_logs(config, args.lines, args.path)
    except EulaNotAccepted as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_EULA
    except (ConfigError, FetchError, LifecycleError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except OSError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    parser.error(f"unhandled command {args.command!r}")
    return EXIT_ERROR

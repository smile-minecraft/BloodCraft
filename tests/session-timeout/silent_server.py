#!/usr/bin/env python3
"""End-to-end check that a peer cannot hold a session open past its budget.

Two shapes of a peer that never delivers a frame:

- **silent**: accepts the connection and writes nothing at all.
- **trickle**: sends the length prefix of a large frame and then one body byte
  at a time, fast enough that every receive returns data. Nothing is ever
  complete, so no frame is delivered, and the session's own budgets are the
  only thing that can end the run.

The first shape is what the original bug report showed. The second is the one
that outlived the first fix: a budget charged only when a receive *times out*
never decreases while bytes keep arriving, so neither `--duration-s` nor the
heartbeat could fire.

Each case starts a real listener on 127.0.0.1, runs the built `bloodcraft` against
it, and fails unless the process ends inside a wall-clock window around its
budget *and* reports the named error that budget produces. A crash or an
immediate exit is a failure too: the lower bound is as much a part of "the
budget fired" as the upper one.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import socket
import subprocess
import sys
import threading
import time

# How long past its budget a run may take before it counts as hung, and how
# far under its budget a run may end before it clearly never waited for it.
SLACK_S = 8.0
EARLY_S = 0.5

# The heartbeat budget `mc_core.HEARTBEAT_NS` gives an unbounded run.
HEARTBEAT_S = 30.0

# A frame length prefix of 1,000,000 (varint 0xC0 0x84 0x3D), far below
# `mc_proto.PACKET_MAX_BYTES`, followed by a body that never completes.
TRICKLE_HEADER = bytes([0xC0, 0x84, 0x3D])
TRICKLE_GAP_S = 0.0005


class Peer:
    """A listener that accepts every connection and never delivers a frame.

    `mode` selects what the peer does with the connection: `silent` writes
    nothing, `trickle` writes the header of a large frame and then one body
    byte at a time.
    """

    def __init__(self, mode: str) -> None:
        self._mode = mode
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self.port = self._sock.getsockname()[1]
        self._accepted: list[socket.socket] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept, daemon=True)
        self._thread.start()

    def _accept(self) -> None:
        self._sock.settimeout(0.2)
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            # Held open for the life of the peer: dropping it would let the
            # client see a close, which is a different failure than silence.
            self._accepted.append(conn)
            if self._mode == "trickle":
                threading.Thread(target=self._trickle, args=(conn,), daemon=True).start()

    def _trickle(self, conn: socket.socket) -> None:
        try:
            conn.sendall(TRICKLE_HEADER)
            while not self._stop.is_set():
                conn.sendall(b"\x00")
                time.sleep(TRICKLE_GAP_S)
        except OSError:
            pass

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5.0)
        for conn in self._accepted:
            try:
                conn.close()
            except OSError:
                pass
        try:
            self._sock.close()
        except OSError:
            pass


def run_case(
    bloodcraft: pathlib.Path,
    label: str,
    mode: str,
    args: list[str],
    budget_s: float,
    expect_message: str,
) -> list[str]:
    """Runs one `bloodcraft connect` against `mode` and returns its failures."""
    peer = Peer(mode)
    command = f"bloodcraft connect {' '.join(args)} against a {mode} peer"
    try:
        started = time.monotonic()
        try:
            done = subprocess.run(
                [str(bloodcraft), "connect", "--host", "127.0.0.1", "--port", str(peer.port), *args],
                capture_output=True,
                text=True,
                timeout=budget_s + SLACK_S,
                check=False,
            )
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - started
            return [
                f"{command} did not exit within {budget_s + SLACK_S:.0f}s "
                f"({label}: still running after {elapsed:.1f}s)"
            ]
        elapsed = time.monotonic() - started
        failures: list[str] = []
        if elapsed > budget_s + SLACK_S:
            failures.append(f"{command} took {elapsed:.1f}s for a {budget_s:.0f}s budget")
        # A run that ends far too early never waited for the budget at all:
        # without this, a crash or a refused command line would pass.
        if elapsed < budget_s - EARLY_S:
            failures.append(
                f"{command} ended after {elapsed:.1f}s, before the {budget_s:.0f}s budget "
                f"could fire (expected {expect_message!r})"
            )
        if done.returncode == 0:
            return failures + [
                f"{command} reported success: {done.stdout.strip()[:300]}"
            ]
        if done.returncode != 1:
            failures.append(f"{command} exited {done.returncode}, expected 1")
        # The named error is what the SDK and CI read; an empty report that
        # merely crashes out satisfies neither.
        try:
            report = json.loads(done.stdout)
        except json.JSONDecodeError:
            return failures + [f"{command} printed no JSON report: {done.stdout.strip()[:300]!r}"]
        if report.get("message") != expect_message:
            failures.append(
                f"{command} failed with {report.get('message')!r}, expected {expect_message!r}"
            )
        if report.get("exit_code") != 1:
            failures.append(f"{command} reported exit_code {report.get('exit_code')!r}")
        return failures
    finally:
        peer.close()


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bloodcraft", required=True, type=pathlib.Path)
    args = parser.parse_args(argv)

    bloodcraft = args.bloodcraft.resolve()
    if not bloodcraft.is_file():
        print(f"session-timeout: no bloodcraft binary at {bloodcraft}", file=sys.stderr)
        return 1

    failures: list[str] = []
    # `--duration-s 1` is the exact command line from the report. Against a
    # silent peer the deadline wins while the session is still in login, so the
    # named error is `not_in_play`; the point is that it ends near 1 s.
    failures += run_case(
        bloodcraft, "silent/duration", "silent", ["--duration-s", "1", "--json"], 1.0, "not_in_play"
    )
    # The same against a peer that keeps the receive loop busy: only a budget
    # that counts wall time can stop this one, and the same named error comes
    # back because no frame was ever delivered.
    failures += run_case(
        bloodcraft, "trickle/duration", "trickle", ["--duration-s", "1", "--json"], 1.0, "not_in_play"
    )
    # No duration at all: the heartbeat budget is the only bound there is.
    failures += run_case(
        bloodcraft, "silent/heartbeat", "silent", ["--json"], HEARTBEAT_S, "heartbeat_timeout"
    )
    # ... and it has to hold while bytes keep trickling in as well.
    failures += run_case(
        bloodcraft, "trickle/heartbeat", "trickle", ["--json"], HEARTBEAT_S, "heartbeat_timeout"
    )

    if failures:
        for failure in failures:
            print(f"session-timeout: {failure}", file=sys.stderr)
        return 1
    print(
        "session-timeout: --duration-s and the 30 s heartbeat budget both end a "
        "silent and a trickling peer"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

"""A small MCP client over a server process's standard streams.

It speaks what any MCP client speaks: one JSON-RPC message per line. Calls may
overlap; each one gets the answer that carries its id.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from concurrent.futures import Future
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BLOODCRAFT = os.path.abspath(os.environ.get("BLOODCRAFT", ROOT / "build" / "bin" / "bloodcraft"))


class ToolFailed(Exception):
    """A tool answered that it could not do what it was asked."""

    def __init__(self, tool, code, message):
        super().__init__(f"{tool}: {code}: {message}")
        self.tool, self.code, self.message = tool, code, message


class RpcRefused(Exception):
    """The server refused the request itself."""

    def __init__(self, error):
        super().__init__(json.dumps(error))
        self.error = error


class McpProcess:
    """One `bloodcraft mcp --transport stdio` and the client that owns it."""

    def __init__(self, *flags, patience=15.0):
        self.patience = patience
        self.proc = subprocess.Popen(
            [BLOODCRAFT, "mcp", "--transport", "stdio", *flags],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.lock = threading.Lock()
        self.waiting = {}
        self.next_id = 1
        self.stray = []  # Lines on stdout that are not an answer to a request.
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            try:
                message = json.loads(line)
                with self.lock:
                    future = self.waiting.pop(message["id"])
            except (ValueError, KeyError, TypeError):
                self.stray.append(line)
                continue
            future.set_result(message)
        with self.lock:
            left, self.waiting = self.waiting, {}
        for future in left.values():
            future.set_exception(ConnectionError("the server closed its output without an answer"))

    def write(self, message):
        self.proc.stdin.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        self.proc.stdin.flush()

    def begin(self, method, params=None):
        """Sends a request and answers the future of its response."""
        future = Future()
        with self.lock:
            message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
            self.waiting[self.next_id] = future
            self.next_id += 1
            if params is not None:
                message["params"] = params
            self.write(message)
        return future

    def request(self, method, params=None):
        response = self.begin(method, params).result(self.patience)
        if "error" in response:
            raise RpcRefused(response["error"])
        return response["result"]

    def handshake(self):
        result = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "bloodcraft-tests", "version": "1"},
        })
        with self.lock:
            self.write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result

    def start(self, tool, **arguments):
        """Starts a tool call; `finish` waits for it."""
        return tool, self.begin("tools/call", {"name": tool, "arguments": arguments})

    def finish(self, call, timeout=None, raw=False):
        """The result of a started call, or ToolFailed with its code."""
        tool, future = call
        response = future.result(self.patience if timeout is None else timeout)
        if "error" in response:
            raise RpcRefused(response["error"])
        result = response["result"]
        structured = result["structuredContent"]
        if result["isError"]:
            raise ToolFailed(tool, structured["error"]["code"], structured["error"]["message"])
        return result if raw else structured["result"]

    def call(self, tool, **arguments):
        return self.finish(self.start(tool, **arguments))

    def end(self, timeout=10.0):
        """Closes the input, as a client that leaves does. Answers how the
        process ended: its exit code and what it wrote to stderr."""
        self.proc.stdin.close()
        return self.ended(timeout)

    def ended(self, timeout=10.0):
        code = self.proc.wait(timeout)
        self.reader.join(timeout)
        return code, self.proc.stderr.read().decode()

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        self.reader.join(5)
        for pipe in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                pipe.close()
            except BrokenPipeError:
                pass

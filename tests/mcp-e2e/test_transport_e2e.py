"""End-to-end MCP transport tests against the built mc-mcp-e2e server binary.

The server runs the real stdio and SSE transports over a deterministic Blood
backend, so these tests exercise the wire protocol a standard MCP client sees:
initialize, notifications, tools/list, tools/call (observe, build, policy),
protocol error responses, policy refusal, payload limits and clean shutdown.
"""

from __future__ import annotations

import json
import os
import select
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SERVER = ROOT / "build" / "bin" / "mcp-e2e"


def _rpc(message_id, method, params=None):
    message = {"jsonrpc": "2.0", "id": message_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _tool_call(message_id, name, arguments):
    return _rpc(message_id, "tools/call", {"name": name, "arguments": arguments})


class StdioClient:
    """Line-delimited JSON-RPC client over a real server process's stdio."""

    def __init__(self, *args: str):
        self.proc = subprocess.Popen(
            [str(SERVER), "stdio", *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
        )
        # Read past the text layer: select() cannot see lines it has buffered.
        self.received = b""

    def send(self, message) -> None:
        self.send_raw(json.dumps(message, separators=(",", ":")))

    def send_raw(self, text: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(text + "\n")
        self.proc.stdin.flush()

    def read_json(self, timeout: float = 5.0):
        assert self.proc.stdout is not None
        deadline = time.monotonic() + timeout
        while b"\n" not in self.received:
            ready, _, _ = select.select([self.proc.stdout], [], [], max(0.0, deadline - time.monotonic()))
            if not ready:
                self.fail_with_stderr("timed out waiting for a response line")
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            if not chunk:
                self.fail_with_stderr("server closed stdout before answering")
            self.received += chunk
        line, _, self.received = self.received.partition(b"\n")
        return json.loads(line)

    def expect_silence(self, timeout: float = 0.2) -> None:
        assert self.proc.stdout is not None
        if self.received:
            raise AssertionError(f"expected no response, got: {self.received!r}")
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        if ready:
            line = self.proc.stdout.readline()
            raise AssertionError(f"expected no response, got: {line!r}")

    def fail_with_stderr(self, message: str) -> None:
        stderr = ""
        if self.proc.poll() is not None and self.proc.stderr is not None:
            stderr = self.proc.stderr.read()
        raise AssertionError(f"{message}; returncode={self.proc.poll()} stderr={stderr!r}")

    def close(self):
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        code = self.proc.wait(timeout=5)
        stderr = self.proc.stderr.read() if self.proc.stderr is not None else ""
        self._close_pipes()
        return code, stderr

    def kill(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self._close_pipes()

    def _close_pipes(self) -> None:
        if self.proc.stdin is not None:
            try:
                self.proc.stdin.close()
            except BrokenPipeError:
                pass
        if self.proc.stdout is not None:
            self.proc.stdout.close()
        if self.proc.stderr is not None:
            self.proc.stderr.close()


def _read_until(sock: socket.socket, buf: bytearray, marker: bytes, timeout: float = 5.0) -> bytes:
    deadline = time.monotonic() + timeout
    while marker not in buf:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AssertionError(f"timed out waiting for {marker!r}; buffer={bytes(buf)!r}")
        sock.settimeout(remaining)
        try:
            chunk = sock.recv(4096)
        except socket.timeout as exc:
            raise AssertionError(f"timed out reading socket; buffer={bytes(buf)!r}") from exc
        if not chunk:
            raise AssertionError(f"socket closed while waiting for {marker!r}; buffer={bytes(buf)!r}")
        buf.extend(chunk)
    at = buf.index(marker) + len(marker)
    data = bytes(buf[:at])
    del buf[:at]
    return data


class SseClient:
    """MCP SSE client: one persistent GET stream plus per-message POSTs."""

    def __init__(self, port: int, recv_buffer: int | None = None, timeout: float = 5.0):
        self.server_port = port
        if recv_buffer is None:
            self.sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
        else:
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, recv_buffer)
            self.sock.settimeout(timeout)
            self.sock.connect(("127.0.0.1", port))
        self.buf = bytearray()
        self.sock.sendall(
            _http_request(
                "GET",
                "/sse",
                host=f"127.0.0.1:{port}",
                headers={"Accept": "text/event-stream"},
            )
        )
        head = _read_until(self.sock, self.buf, b"\r\n\r\n", timeout=timeout)
        assert b"200 OK" in head, head
        endpoint_event = _read_until(self.sock, self.buf, b"\n\n", timeout=timeout)
        text = endpoint_event.decode("utf-8")
        lines = text.split("\n")
        assert lines[0] == "event: endpoint", text
        data_lines = [line[6:] for line in lines if line.startswith("data: ")]
        assert data_lines, text
        self.endpoint = "\n".join(data_lines)
        assert self.endpoint.startswith("/message?sessionId="), self.endpoint
        self.session_id = self.endpoint.split("sessionId=", 1)[1]

    def next_event(self, timeout: float = 5.0):
        raw = _read_until(self.sock, self.buf, b"\n\n", timeout=timeout)
        text = raw.decode("utf-8")
        lines = text.split("\n")
        assert lines[0] == "event: message", text
        data_lines = [line[6:] for line in lines if line.startswith("data: ")]
        assert data_lines, text
        return json.loads("\n".join(data_lines))

    def expect_silence(self, timeout: float = 0.25) -> None:
        if b"\n\n" in self.buf:
            raise AssertionError(f"unexpected buffered event: {bytes(self.buf)!r}")
        ready, _, _ = select.select([self.sock], [], [], timeout)
        if ready:
            chunk = self.sock.recv(4096)
            raise AssertionError(f"expected no SSE event, got {chunk!r}")

    def post(
        self,
        body,
        content_type: str | None = "application/json",
        timeout: float = 5.0,
        host: str | None = None,
        origin: str | None = None,
        target: str | None = None,
    ):
        payload = body if isinstance(body, bytes) else json.dumps(body, separators=(",", ":")).encode("utf-8")
        headers = {}
        if content_type is not None:
            headers["Content-Type"] = content_type
        if origin is not None:
            headers["Origin"] = origin
        request = _http_request(
            "POST",
            self.endpoint if target is None else target,
            host=f"127.0.0.1:{self.server_port}" if host is None else host,
            headers=headers,
            body=payload,
        )
        return _raw_exchange(self.server_port, request, timeout=timeout)

    def port(self) -> int:
        return self.server_port

    def close(self) -> None:
        self.sock.close()


def _http_request(
    method: str,
    target: str,
    *,
    host: str | None,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> bytes:
    lines = [f"{method} {target} HTTP/1.1"]
    if host is not None:
        lines.append(f"Host: {host}")
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}")
    if body or method == "POST":
        lines.append(f"Content-Length: {len(body)}")
    lines.append("Connection: close")
    head = "\r\n".join(lines) + "\r\n\r\n"
    return head.encode("ascii") + body


def _raw_exchange(port: int, request: bytes, timeout: float = 5.0):
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(request)
        received = bytearray()
        while True:
            try:
                chunk = sock.recv(4096)
            except (ConnectionResetError, socket.timeout):
                break
            if not chunk:
                break
            received.extend(chunk)
    head, _, response_body = bytes(received).partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("ascii")
    status = int(status_line.split(" ")[1])
    return status, response_body


class SseServerProcess:
    """Starts the E2E server in SSE mode on a free loopback port."""

    def __init__(self, *args: str):
        self.proc = None
        self.port = 0
        last_error: Exception | None = None
        for _ in range(5):
            port = self._free_port()
            proc = subprocess.Popen(
                [str(SERVER), "sse", "--port", str(port), *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
            )
            if self._wait_ready(proc, port):
                self.proc = proc
                self.port = port
                return
            last_error = AssertionError(f"SSE server failed to listen on port {port}")
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            if proc.stderr is not None:
                last_error = AssertionError(
                    f"SSE server failed to listen on port {port}: {proc.stderr.read()!r}"
                )
        raise last_error

    @staticmethod
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    @staticmethod
    def _wait_ready(proc: subprocess.Popen, port: int) -> bool:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                return False
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    pass
                return True
            except OSError:
                time.sleep(0.05)
        return False

    def stderr_text(self, timeout: float = 0.3) -> str:
        assert self.proc is not None and self.proc.stderr is not None
        text = ""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready, _, _ = select.select([self.proc.stderr], [], [], remaining)
            if not ready:
                break
            line = self.proc.stderr.readline()
            if not line:
                break
            text += line
        return text

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.proc is not None and self.proc.stderr is not None:
            self.proc.stderr.close()


class StdioTransportTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(self._kill_clients)
        self.clients: list[StdioClient] = []

    def _kill_clients(self):
        for client in self.clients:
            client.kill()

    def client(self, *args: str) -> StdioClient:
        self.assertTrue(SERVER.exists(), f"missing E2E server binary at {SERVER}; run make mcp-e2e")
        client = StdioClient(*args)
        self.clients.append(client)
        return client

    def test_initialize_list_tools_tool_calls_and_close(self):
        client = self.client()
        client.send(
            _rpc(
                1,
                "initialize",
                {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "e2e", "version": "1"},
                },
            )
        )
        init = client.read_json()
        self.assertEqual(init["id"], 1)
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(init["result"]["serverInfo"]["name"], "bloodcraft")
        self.assertIn("tools", init["result"]["capabilities"])

        client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        client.send(_rpc("str-id", "ping", {}))
        ping = client.read_json()
        self.assertEqual(ping["id"], "str-id")
        self.assertEqual(ping["result"], {})

        client.send(_rpc(2, "tools/list", {}))
        listed = client.read_json()["result"]
        names = {tool["name"] for tool in listed["tools"]}
        self.assertEqual(names, {"bot_spawn", "bot_disconnect", "bot_observe", "bot_inventory"})
        categories = {category["name"]: category for category in listed["categories"]}
        self.assertTrue(categories["lifecycle"]["exposed"])
        self.assertFalse(categories["build"]["exposed"])

        client.send(_rpc(3, "tools/list", {"category": "build"}))
        build_names = {tool["name"] for tool in client.read_json()["result"]["tools"]}
        self.assertIn("bot_dig", build_names)
        self.assertIn("bot_place", build_names)
        self.assertNotIn("bot_query_blocks", build_names)

        client.send(_tool_call(4, "bot_spawn", {"host": "localhost", "username": "Bot"}))
        spawn = client.read_json()["result"]
        self.assertFalse(spawn["isError"])
        self.assertEqual(spawn["structuredContent"]["result"]["bot_id"], 1)

        client.send(_tool_call(5, "bot_observe", {"bot_id": 1}))
        observe = client.read_json()["result"]
        self.assertFalse(observe["isError"])
        self.assertEqual(observe["structuredContent"]["result"]["op"], "bot_observe")

        client.send(_tool_call(6, "bot_dig", {"bot_id": 1, "x": 1, "y": 2, "z": 3}))
        dig = client.read_json()["result"]
        self.assertFalse(dig["isError"])
        self.assertEqual(dig["structuredContent"]["result"]["op"], "bot_dig")

        client.send(_tool_call(7, "bot_place", {"bot_id": 1, "x": 1, "y": 2, "z": 3}))
        place = client.read_json()["result"]
        self.assertFalse(place["isError"])
        self.assertEqual(place["structuredContent"]["result"]["op"], "bot_place")

        client.send(_tool_call(8, "bot_set_policy_mode", {"bot_id": 1, "mode": "manual"}))
        manual = client.read_json()["result"]
        self.assertFalse(manual["isError"])
        self.assertEqual(manual["structuredContent"]["result"]["op"], "bot_set_policy_mode")

        client.send(_tool_call(9, "bot_set_policy_mode", {"bot_id": 1, "mode": "assist"}))
        assist = client.read_json()["result"]
        self.assertFalse(assist["isError"])
        self.assertEqual(assist["structuredContent"]["result"]["op"], "bot_set_policy_mode")

        client.expect_silence()
        code, stderr = client.close()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

    def test_protocol_errors_tool_errors_batch_and_malformed_line(self):
        client = self.client()

        client.send(_rpc(1, "no_such_method"))
        missing = client.read_json()
        self.assertEqual(missing["id"], 1)
        self.assertEqual(missing["error"]["code"], -32601)
        self.assertEqual(missing["error"]["data"]["code"], "method_not_found")

        client.send(_tool_call(2, "bot_not_a_tool", {}))
        unknown_tool = client.read_json()
        self.assertEqual(unknown_tool["error"]["code"], -32602)
        self.assertEqual(unknown_tool["error"]["data"]["code"], "unknown_tool")

        client.send(_tool_call(3, "bot_dig", {"bot_id": 1}))
        bad_arg = client.read_json()
        self.assertEqual(bad_arg["error"]["code"], -32602)
        self.assertEqual(bad_arg["error"]["data"]["code"], "invalid_argument")
        self.assertIn("field", bad_arg["error"]["data"])

        client.send(_rpc(4, "tools/call", ["not", "an", "object"]))
        bad_params = client.read_json()
        self.assertEqual(bad_params["error"]["code"], -32602)
        self.assertEqual(bad_params["error"]["data"]["code"], "invalid_params")

        client.send(_tool_call(5, "bot_observe", {"bot_id": 999999}))
        unknown_bot = client.read_json()["result"]
        self.assertTrue(unknown_bot["isError"])
        self.assertEqual(unknown_bot["structuredContent"]["error"]["code"], "unknown_bot")

        batch = [
            _rpc(10, "ping", {}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            _rpc(11, "no_such_method"),
        ]
        client.send(batch)
        replies = client.read_json()
        self.assertIsInstance(replies, list)
        self.assertEqual([reply["id"] for reply in replies], [10, 11])
        self.assertEqual(replies[0]["result"], {})
        self.assertEqual(replies[1]["error"]["code"], -32601)

        client.send_raw("{not json")
        malformed = client.read_json()
        self.assertIsNone(malformed["id"])
        self.assertEqual(malformed["error"]["code"], -32700)

        client.send(_rpc(12, "ping", {}))
        self.assertEqual(client.read_json()["result"], {})

        code, stderr = client.close()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

    def test_bot_cap_and_raw_packet_policy(self):
        capped = self.client("--max-bots", "0")
        capped.send(_tool_call(1, "bot_spawn", {"host": "localhost", "username": "Bot"}))
        limit = capped.read_json()["result"]
        self.assertTrue(limit["isError"])
        self.assertEqual(limit["structuredContent"]["error"]["code"], "bot_limit_reached")
        self.assertEqual(capped.close()[0], 0)

        denied = self.client()
        denied.send(
            _tool_call(1, "bot_raw_packet", {"bot_id": 1, "packet": "teleport_confirm"})
        )
        refusal = denied.read_json()["result"]
        self.assertTrue(refusal["isError"])
        self.assertEqual(refusal["structuredContent"]["error"]["code"], "raw_packet_disabled")
        self.assertEqual(denied.close()[0], 0)

        enabled = self.client("--raw-packet")
        enabled.send(
            _tool_call(
                1,
                "bot_raw_packet",
                {"bot_id": 1, "packet": "teleport_confirm", "payload": {"teleport_id": 7}},
            )
        )
        allowed = enabled.read_json()["result"]
        self.assertFalse(allowed["isError"])
        self.assertEqual(allowed["structuredContent"]["result"]["op"], "bot_raw_packet")
        self.assertEqual(allowed["structuredContent"]["result"]["packet"], "teleport_confirm")
        self.assertEqual(allowed["structuredContent"]["result"]["payload"], {"teleport_id": 7})
        self.assertEqual(enabled.close()[0], 0)

    def test_oversized_line_and_crlf_endings(self):
        client = self.client("--max-payload", "64")
        too_big = json.dumps(
            _rpc(1, "ping", {"padding": "x" * 120}), separators=(",", ":")
        )
        self.assertGreater(len(too_big), 64)
        client.send_raw(too_big)
        error = client.read_json()
        self.assertIsNone(error["id"])
        self.assertEqual(error["error"]["code"], -32600)
        self.assertIn("payload exceeds maximum size", error["error"]["message"])

        client.send_raw('{"jsonrpc":"2.0","id":2,"method":"ping","params":{}}\r')
        self.assertEqual(client.read_json()["id"], 2)

        base = json.dumps(_rpc(3, "ping", {"p": ""}), separators=(",", ":"))
        padding = "x" * (64 - len(base))
        exact = json.dumps(_rpc(3, "ping", {"p": padding}), separators=(",", ":"))
        self.assertEqual(len(exact), 64)
        client.send_raw(exact + "\r")
        self.assertEqual(client.read_json()["id"], 3)

        client.send_raw("garbage")
        self.assertEqual(client.read_json()["error"]["code"], -32700)

        code, stderr = client.close()
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

    def test_long_calls_do_not_hold_others_and_are_capped(self):
        client = self.client()
        wait = {"bot_id": 1, "event": "chat", "timeout_ms": 1500}
        for message_id in range(1, 33):
            client.send(_tool_call(message_id, "bot_wait_event", wait))
        started = time.monotonic()
        client.send(_tool_call(33, "bot_wait_event", wait))
        client.send(_rpc(34, "ping", {}))
        refused, ping = client.read_json(), client.read_json()
        self.assertEqual(refused["id"], 33)
        self.assertTrue(refused["result"]["isError"])
        self.assertEqual(refused["result"]["structuredContent"]["tool"], "bot_wait_event")
        self.assertEqual(refused["result"]["structuredContent"]["error"]["code"], "server_busy")
        self.assertEqual(ping["id"], 34)
        self.assertLess(time.monotonic() - started, 1.0)
        answered = {client.read_json()["id"] for _ in range(32)}
        self.assertEqual(answered, set(range(1, 33)))
        self.assertLess(time.monotonic() - started, 4.0)
        client.send(_tool_call(35, "bot_observe", {"bot_id": 1}))
        self.assertFalse(client.read_json()["result"]["isError"])
        self.assertEqual(client.close(), (0, ""))

    def test_input_end_answers_calls_under_way(self):
        client = self.client()
        client.send(_tool_call(1, "bot_wait_event", {"bot_id": 1, "event": "any", "timeout_ms": 700}))
        time.sleep(0.2)
        client.proc.stdin.close()
        self.assertEqual(client.read_json()["id"], 1)
        self.assertEqual(client.proc.wait(timeout=5), 0)

    def test_signals_end_the_server_cleanly(self):
        for number in (signal.SIGINT, signal.SIGTERM):
            client = self.client()
            client.send(_rpc(1, "ping", {}))
            client.read_json()
            client.proc.send_signal(number)
            self.assertEqual(client.proc.wait(timeout=5), 0)

    def test_more_requests_than_the_backlog_are_all_answered(self):
        client = self.client()
        feeder = threading.Thread(target=lambda: [client.send(_rpc(i, "ping", {})) for i in range(3000)])
        feeder.start()
        time.sleep(0.3)
        self.assertEqual([client.read_json()["id"] for _ in range(3000)], list(range(3000)))
        feeder.join()
        self.assertEqual(client.close(), (0, ""))

    def test_client_that_stops_reading_cannot_hold_the_server(self):
        client = self.client("--raw-packet", "--max-payload", "4194304")
        blob = {"blob": "x" * (1024 * 1024)}
        client.send(_tool_call(1, "bot_raw_packet", {"bot_id": 1, "packet": "teleport_confirm", "payload": blob}))
        time.sleep(0.3)
        started = time.monotonic()
        client.proc.stdin.close()
        # Half a line is out, so the output is broken and the exit code says so.
        self.assertEqual(client.proc.wait(timeout=5), 2)
        self.assertLess(time.monotonic() - started, 4.0)

    def test_input_from_a_file_ends(self):
        requests = "".join(json.dumps(_rpc(i, "ping", {})) + "\n" for i in range(1, 4))
        with tempfile.TemporaryFile("w+") as source:
            source.write(requests)
            source.seek(0)
            done = subprocess.run([str(SERVER), "stdio"], stdin=source, capture_output=True, text=True, timeout=5)
        self.assertEqual(done.returncode, 0)
        self.assertEqual([json.loads(line)["id"] for line in done.stdout.splitlines()], [1, 2, 3])
        empty = subprocess.run([str(SERVER), "stdio"], stdin=subprocess.DEVNULL, capture_output=True, timeout=5)
        self.assertEqual((empty.returncode, empty.stdout, empty.stderr), (0, b"", b""))


class SseTransportTests(unittest.TestCase):
    def test_sse_long_call_does_not_hold_the_stream_and_signal_ends_cleanly(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        client = SseClient(server.port)
        self.addCleanup(client.close)
        started = time.monotonic()
        status, _ = client.post(_tool_call(1, "bot_wait_event", {"bot_id": 1, "event": "chat", "timeout_ms": 1000}))
        self.assertEqual(status, 202)
        status, _ = client.post(_tool_call(2, "bot_observe", {"bot_id": 1}))
        self.assertEqual(status, 202)
        self.assertEqual(client.next_event()["id"], 2)
        self.assertLess(time.monotonic() - started, 0.9)
        self.assertEqual(client.next_event()["id"], 1)
        server.proc.send_signal(signal.SIGTERM)
        self.assertEqual(server.proc.wait(timeout=5), 0)

    def test_sse_initialize_tools_calls_errors_and_stream_replacement(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        client = SseClient(server.port)
        try:
            self.assertTrue(client.endpoint.startswith("/message?sessionId="))

            status, _ = client.post(
                _rpc(
                    1,
                    "initialize",
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "sse-e2e", "version": "1"},
                    },
                )
            )
            self.assertEqual(status, 202)
            init = client.next_event()
            self.assertEqual(init["id"], 1)
            self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")

            status, _ = client.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.assertEqual(status, 202)
            status, _ = client.post(_rpc(2, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 2)

            status, _ = client.post(_rpc(3, "tools/list", {"category": "build"}))
            self.assertEqual(status, 202)
            tool_names = {tool["name"] for tool in client.next_event()["result"]["tools"]}
            self.assertIn("bot_dig", tool_names)

            status, _ = client.post(_tool_call(4, "bot_spawn", {"host": "localhost", "username": "Bot"}))
            self.assertEqual(status, 202)
            spawn = client.next_event()["result"]
            self.assertFalse(spawn["isError"])
            self.assertEqual(spawn["structuredContent"]["result"]["bot_id"], 1)

            status, _ = client.post(_tool_call(5, "bot_place", {"bot_id": 1, "x": 1, "y": 2, "z": 3}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["result"]["structuredContent"]["result"]["op"], "bot_place")

            status, _ = client.post(_tool_call(6, "bot_set_policy_mode", {"bot_id": 1, "mode": "assist"}))
            self.assertEqual(status, 202)
            self.assertEqual(
                client.next_event()["result"]["structuredContent"]["result"]["op"],
                "bot_set_policy_mode",
            )

            status, _ = client.post(_tool_call(7, "bot_raw_packet", {"bot_id": 1, "packet": "teleport_confirm"}))
            self.assertEqual(status, 202)
            refusal = client.next_event()["result"]
            self.assertTrue(refusal["isError"])
            self.assertEqual(refusal["structuredContent"]["error"]["code"], "raw_packet_disabled")

            status, _ = client.post(_rpc(8, "unknown_method"))
            self.assertEqual(status, 202)
            error = client.next_event()
            self.assertEqual(error["error"]["code"], -32601)
            self.assertEqual(error["error"]["data"]["code"], "method_not_found")

            status, _ = client.post(_tool_call(9, "bot_dig", {"bot_id": 1}))
            self.assertEqual(status, 202)
            invalid = client.next_event()
            self.assertEqual(invalid["error"]["code"], -32602)
            self.assertEqual(invalid["error"]["data"]["code"], "invalid_argument")

            status, body = client.post(b"{not json")
            self.assertEqual(status, 400)
            parse_error = json.loads(body.decode("utf-8"))
            self.assertEqual(parse_error["error"]["code"], -32700)

            status, _ = client.post(_rpc(10, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 10)
        finally:
            client.close()

        replacement = SseClient(server.port)
        try:
            status, _ = replacement.post(_rpc(11, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(replacement.next_event()["id"], 11)
        finally:
            replacement.close()

    def test_sse_payload_limit_and_loopback_binding(self):
        server = SseServerProcess("--max-payload", "64")
        self.addCleanup(server.stop)
        client = SseClient(server.port)
        try:
            oversize = json.dumps(_rpc(1, "ping", {"padding": "x" * 120}), separators=(",", ":")).encode()
            self.assertGreater(len(oversize), 64)
            status, body = client.post(oversize)
            self.assertEqual(status, 413)
            error = json.loads(body.decode("utf-8"))
            self.assertEqual(error["error"]["code"], -32600)
            self.assertIn("payload exceeds maximum size", error["error"]["message"])

            status, _ = client.post(_rpc(2, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 2)
        finally:
            client.close()

        lsof = shutil.which("lsof")
        if lsof is not None:
            listing = subprocess.run(
                [lsof, "-nP", f"-iTCP:{server.port}", "-sTCP:LISTEN", "-Fn"],
                capture_output=True,
                text=True,
                check=False,
            ).stdout
            names = [line[1:] for line in listing.splitlines() if line.startswith("n")]
            self.assertTrue(names, f"lsof did not show listener: {listing!r}")
            for name in names:
                self.assertTrue(
                    name.startswith(f"127.0.0.1:{server.port}"),
                    f"SSE listener must bind loopback only, got {name!r}",
                )
    def test_sse_validates_host_origin_content_type_session_and_paths(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        client = SseClient(server.port)
        try:
            sentinel = _tool_call(1, "bot_observe", {"bot_id": 777777})

            status, _ = client.post(sentinel, host=f"evil.example:{server.port}")
            self.assertEqual(status, 403)
            client.expect_silence()
            self.assertEqual(server.stderr_text(), "")

            status, _ = client.post(sentinel, origin="http://evil.example")
            self.assertEqual(status, 403)
            client.expect_silence()
            self.assertEqual(server.stderr_text(), "")

            status, _ = client.post(sentinel, origin="null")
            self.assertEqual(status, 403)
            client.expect_silence()
            self.assertEqual(server.stderr_text(), "")

            status, _ = client.post(sentinel, content_type="text/plain")
            self.assertEqual(status, 415)
            client.expect_silence()
            self.assertEqual(server.stderr_text(), "")

            status, _ = client.post(
                sentinel, target="/message?sessionId=deadbeefdeadbeefdeadbeefdeadbeef"
            )
            self.assertEqual(status, 403)
            client.expect_silence()
            self.assertEqual(server.stderr_text(), "")

            status, _ = client.post(sentinel, target=f"/messageevil?sessionId={client.session_id}")
            self.assertEqual(status, 404)
            client.expect_silence()
            self.assertEqual(server.stderr_text(), "")

            unauthorized_get = _http_request("GET", "/sseXYZ", host=f"127.0.0.1:{server.port}")
            status, _ = _raw_exchange(server.port, unauthorized_get)
            self.assertEqual(status, 404)

            bad_host_get = _http_request("GET", "/sse", host=f"evil.example:{server.port}")
            status, _ = _raw_exchange(server.port, bad_host_get)
            self.assertEqual(status, 403)

            missing_host = (
                b"GET /sse HTTP/1.1\r\nAccept: text/event-stream\r\n\r\n"
            )
            status, _ = _raw_exchange(server.port, missing_host)
            self.assertEqual(status, 403)

            status, _ = client.post(
                _rpc(2, "ping", {}), origin=f"http://127.0.0.1:{server.port}"
            )
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 2)

            status, _ = client.post(
                _rpc(3, "ping", {}),
                origin=f"http://localhost:{server.port}",
                host=f"localhost:{server.port}",
            )
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 3)

            status, _ = client.post(_tool_call(4, "bot_observe", {"bot_id": 1}))
            self.assertEqual(status, 202)
            observe = client.next_event()["result"]
            self.assertFalse(observe["isError"])
            self.assertEqual(server.stderr_text(), "")
        finally:
            client.close()

    def test_sse_rejects_post_without_stream_or_session_before_dispatching(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        sentinel = _tool_call(1, "bot_observe", {"bot_id": 777777})
        payload = json.dumps(sentinel, separators=(",", ":")).encode("utf-8")
        request = _http_request(
            "POST",
            "/message?sessionId=anything",
            host=f"127.0.0.1:{server.port}",
            headers={"Content-Type": "application/json"},
            body=payload,
        )
        status, _ = _raw_exchange(server.port, request)
        self.assertEqual(status, 400)
        self.assertEqual(server.stderr_text(), "")

        client = SseClient(server.port)
        try:
            status, _ = client.post(sentinel, target="/message?sessionId=deadbeefdeadbeefdeadbeefdeadbeef")
            self.assertEqual(status, 403)
            client.expect_silence()
            self.assertEqual(server.stderr_text(), "")

            status, _ = client.post(_rpc(2, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 2)
        finally:
            client.close()

    def test_sse_second_stream_conflict_keeps_original(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        client = SseClient(server.port)
        try:
            second_get = _http_request(
                "GET",
                "/sse",
                host=f"127.0.0.1:{server.port}",
                headers={"Accept": "text/event-stream"},
            )
            status, _ = _raw_exchange(server.port, second_get, timeout=2.0)
            self.assertEqual(status, 409)

            status, _ = client.post(_rpc(1, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 1)
            self.assertEqual(server.stderr_text(), "")
        finally:
            client.close()

        reconnected = SseClient(server.port)
        try:
            status, _ = reconnected.post(_rpc(2, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(reconnected.next_event()["id"], 2)
        finally:
            reconnected.close()

    def test_sse_stream_that_sent_extra_bytes_can_reconnect(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        gone = SseClient(server.port)
        gone.sock.sendall(b"\r\n" * 8)
        gone.close()
        client = SseClient(server.port)
        try:
            status, _ = client.post(_rpc(1, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 1)
        finally:
            client.close()

    def test_sse_rejects_conflicting_content_length(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        host = f"127.0.0.1:{server.port}"

        conflicting = (
            f"GET /missing HTTP/1.1\r\nHost: {host}\r\n"
            "Content-Length: 5\r\n"
            "Content-Length: 0\r\n\r\n"
        ).encode("ascii")
        status, _ = _raw_exchange(server.port, conflicting)
        self.assertEqual(status, 400)

        reversed_conflict = (
            f"GET /missing HTTP/1.1\r\nHost: {host}\r\n"
            "Content-Length: 0\r\n"
            "Content-Length: 5\r\n\r\n"
        ).encode("ascii")
        status, _ = _raw_exchange(server.port, reversed_conflict)
        self.assertEqual(status, 400)

        identical = (
            f"GET /missing HTTP/1.1\r\nHost: {host}\r\n"
            "Content-Length: 0\r\n"
            "Content-Length: 0\r\n\r\n"
        ).encode("ascii")
        status, _ = _raw_exchange(server.port, identical)
        self.assertEqual(status, 404)

    def test_sse_slow_stream_reader_is_closed_and_server_recovers(self):
        server = SseServerProcess("--raw-packet", "--max-payload", "4194304")
        self.addCleanup(server.stop)
        slow = SseClient(server.port, recv_buffer=4096, timeout=4.0)
        try:
            huge = "x" * (2 * 1024 * 1024)
            payload = _tool_call(
                1,
                "bot_raw_packet",
                {"bot_id": 1, "packet": "teleport_confirm", "payload": {"blob": huge}},
            )
            status = None
            try:
                status, _ = slow.post(payload, timeout=4.0)
            except (AssertionError, IndexError, OSError, socket.timeout):
                status = None
            # The request is accepted before the tool runs; what fails is the
            # answer, which this client never reads.
            self.assertEqual(status, 202)
        finally:
            slow.close()

        started = time.monotonic()
        fresh = SseClient(server.port, timeout=3.0)
        try:
            status, _ = fresh.post(_rpc(2, "ping", {}), timeout=3.0)
            self.assertEqual(status, 202)
            self.assertEqual(fresh.next_event(timeout=3.0)["id"], 2)
        finally:
            fresh.close()
        self.assertLess(time.monotonic() - started, 4.0)

    def test_sse_half_open_requests_time_out_and_keep_server_responsive(self):
        server = SseServerProcess()
        self.addCleanup(server.stop)
        partial_sockets = []

        def hold(partial: bytes) -> None:
            sock = socket.create_connection(("127.0.0.1", server.port), timeout=5)
            sock.sendall(partial)
            partial_sockets.append(sock)

        self.addCleanup(lambda: [sock.close() for sock in partial_sockets])
        hold(
            f"GET /sse HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n".encode("ascii")
        )
        started = time.monotonic()
        client = SseClient(server.port)
        self.assertLess(time.monotonic() - started, 4.0)
        client.close()

        partial_body = (
            f"POST /message?sessionId=abc HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{server.port}\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 100\r\n\r\n"
            '{"jsonrpc":"2.0","id":1'
        ).encode("ascii")
        hold(partial_body)
        started = time.monotonic()
        client = SseClient(server.port)
        try:
            self.assertLess(time.monotonic() - started, 4.0)
            status, _ = client.post(_rpc(2, "ping", {}))
            self.assertEqual(status, 202)
            self.assertEqual(client.next_event()["id"], 2)
        finally:
            client.close()



if __name__ == "__main__":
    unittest.main()

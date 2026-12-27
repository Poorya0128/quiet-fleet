"""Tests for bot.net using a local 127.0.0.1 HTTP server only."""

import json
import socket
import threading
import unittest
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from bot import net


class _Handler(BaseHTTPRequestHandler):
    def _serve(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        self.server.requests.append(
            {
                "method": self.command,
                "path": self.path,
                "headers": {
                    key.lower(): value for key, value in self.headers.items()
                },
                "body": raw,
            }
        )
        queue = self.server.script.get(self.path)
        spec = queue.popleft() if queue else {"status": 500, "json": {}}
        status = spec.get("status", 200)
        headers = spec.get("headers", {})
        payload = spec.get("body")
        if payload is None:
            payload = json.dumps(spec.get("json", {})).encode("utf-8")
        elif isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        if "Content-Type" not in headers:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    do_GET = _serve
    do_POST = _serve
    do_DELETE = _serve

    def log_message(self, format, *args):
        pass


class NetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.server.script = defaultdict(deque)
        cls.server.requests = []
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True
        )
        cls.thread.start()
        host, port = cls.server.server_address
        cls.base = f"http://{host}:{port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)

    def setUp(self):
        self.server.script.clear()
        self.server.requests.clear()

    def test_sequence_waits_and_no_retry_on_404(self):
        self.server.script["/seq"].extend(
            [
                {"status": 503, "json": {"code": "unavailable"}},
                {
                    "status": 429,
                    "headers": {"Retry-After": "2"},
                    "json": {"code": "rate_limited"},
                },
                {"status": 500, "json": {"code": "server_error"}},
                {"status": 404, "json": {"code": "not_found"}},
                {"status": 200, "json": {"ok": True}},
            ]
        )
        waits = []
        status, body = net.call(
            "GET", self.base + "/seq", sleep=waits.append
        )
        self.assertEqual(status, 404)
        self.assertEqual(body, {"code": "not_found"})
        self.assertEqual(waits, [5, 2, 4])
        self.assertEqual(len(self.server.requests), 4)
        for request in self.server.requests:
            self.assertEqual(
                request["headers"]["user-agent"], "quiet-fleet/1.0"
            )
        status, body = net.call(
            "GET", self.base + "/seq", sleep=waits.append
        )
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertEqual(waits, [5, 2, 4])
        self.assertEqual(len(self.server.requests), 5)

    def test_503_honours_retry_after_when_present(self):
        self.server.script["/ra"].extend(
            [
                {
                    "status": 503,
                    "headers": {"Retry-After": "3"},
                    "json": {"code": "busy"},
                },
                {"status": 200, "json": {"ok": True}},
            ]
        )
        waits = []
        status, body = net.call(
            "GET", self.base + "/ra", sleep=waits.append
        )
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertEqual(waits, [3])
        self.assertEqual(len(self.server.requests), 2)

    def test_plain_404_returns_without_retry(self):
        self.server.script["/missing"].append(
            {"status": 404, "json": {"code": "not_found"}}
        )
        waits = []
        status, body = net.call(
            "GET", self.base + "/missing", sleep=waits.append
        )
        self.assertEqual(status, 404)
        self.assertEqual(body, {"code": "not_found"})
        self.assertEqual(waits, [])
        self.assertEqual(len(self.server.requests), 1)

    def test_non_json_404_body_becomes_empty_dict(self):
        self.server.script["/text"].append(
            {"status": 404, "body": "not json", "headers": {}}
        )
        status, body = net.call("GET", self.base + "/text", sleep=lambda _: None)
        self.assertEqual((status, body), (404, {}))

    def test_all_tries_exhausted_raises_down(self):
        for _ in range(3):
            self.server.script["/down"].append(
                {"status": 500, "json": {"code": "boom"}}
            )
        waits = []
        with self.assertRaises(net.Down):
            net.call(
                "GET", self.base + "/down", sleep=waits.append, tries=3
            )
        self.assertEqual(waits, [1, 2, 4])
        self.assertEqual(len(self.server.requests), 3)

    def test_all_503_tries_exhausted_raises_down(self):
        for _ in range(2):
            self.server.script["/busy"].append(
                {"status": 503, "json": {"code": "busy"}}
            )
        waits = []
        with self.assertRaises(net.Down):
            net.call(
                "GET", self.base + "/busy", sleep=waits.append, tries=2
            )
        self.assertEqual(waits, [5, 5])

    def test_empty_2xx_body_returns_empty_dict(self):
        self.server.script["/empty"].append({"status": 204, "body": b""})
        status, body = net.call("GET", self.base + "/empty")
        self.assertEqual((status, body), (204, {}))

    def test_post_sends_json_and_headers(self):
        self.server.script["/orders"].append(
            {
                "status": 202,
                "json": {"order": {"id": "o1"}, "receipt": {"version": 1}},
            }
        )
        body = {"symbol": "BTC-USD", "qty": "0.0001"}
        status, answer = net.call(
            "POST", self.base + "/orders", body=body, key="dummy-token"
        )
        self.assertEqual(status, 202)
        self.assertEqual(
            answer, {"order": {"id": "o1"}, "receipt": {"version": 1}}
        )
        self.assertEqual(len(self.server.requests), 1)
        request = self.server.requests[0]
        self.assertEqual(request["method"], "POST")
        self.assertEqual(json.loads(request["body"]), body)
        headers = request["headers"]
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["authorization"], net.auth_value("dummy-token"))
        self.assertEqual(headers["user-agent"], "quiet-fleet/1.0")

    def test_get_omits_authorization_without_key(self):
        self.server.script["/public"].append({"status": 200, "json": []})
        status, body = net.call("GET", self.base + "/public")
        self.assertEqual((status, body), (200, []))
        headers = self.server.requests[0]["headers"]
        self.assertNotIn("authorization", headers)
        self.assertNotIn("content-type", headers)

    def test_connection_error_retries_then_down(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        waits = []
        with self.assertRaises(net.Down):
            net.call(
                "GET",
                f"http://127.0.0.1:{port}/closed",
                sleep=waits.append,
                tries=2,
            )
        self.assertEqual(waits, [1, 2])

    def test_non_numeric_retry_after_uses_default(self):
        self.server.script["/badra"].extend(
            [
                {
                    "status": 429,
                    "headers": {"Retry-After": "soon"},
                    "json": {},
                },
                {"status": 200, "json": {"ok": True}},
            ]
        )
        waits = []
        status, body = net.call(
            "GET", self.base + "/badra", sleep=waits.append
        )
        self.assertEqual((status, body), (200, {"ok": True}))
        self.assertEqual(waits, [5])


if __name__ == "__main__":
    unittest.main()

"""Tests for topology-adapter URL redaction.

Run from the repo root:

    python3 -m unittest discover -s topology-adapter -p 'test_*.py' -v

The keys here are obviously fake and must never appear in output.
"""
import contextlib
import http.server
import io
import json
import os
import threading
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request

import adapter

# Fake key material, all 16+ chars so they match the key-segment heuristic.
DEFAULT_KEY = "FAKEKEY0123456789ABCDEF"
QUERY_KEY = "FAKEQUERY0123456789ABCDEF"
USERINFO_KEY = "FAKEUSER0123456789ABCDEF"
PATH_KEY = "FAKEPATH0123456789ABCDEF"
SUBGRAPH_ID = "DZz4kDTdmzWLWsV373w2bSmoar3umKKH9y82SUKr5qmp"

HERE = os.path.dirname(os.path.abspath(__file__))


class RedactUrlTest(unittest.TestCase):
    def test_default_api_key_form(self):
        url = f"https://gateway.thegraph.com/api/{DEFAULT_KEY}/subgraphs/id/{SUBGRAPH_ID}"
        out = adapter.redact_url(url)
        self.assertNotIn(DEFAULT_KEY, out)
        self.assertIn("https://gateway.thegraph.com", out)
        self.assertIn("/api/***/subgraphs/id/", out)

    def test_query_string_key(self):
        url = f"https://gateway.example.com/graphql?apikey={QUERY_KEY}&x=1"
        out = adapter.redact_url(url)
        self.assertNotIn(QUERY_KEY, out)
        self.assertEqual(out, "https://gateway.example.com/graphql")

    def test_userinfo(self):
        url = f"https://user:{USERINFO_KEY}@gateway.example.com/graphql"
        out = adapter.redact_url(url)
        self.assertNotIn(USERINFO_KEY, out)
        self.assertNotIn("user", out)
        self.assertEqual(out, "https://***@gateway.example.com/graphql")

    def test_non_default_path_token_segment(self):
        url = f"https://gateway.example.com/proxy/{PATH_KEY}/graphql"
        out = adapter.redact_url(url)
        self.assertNotIn(PATH_KEY, out)
        self.assertEqual(out, "https://gateway.example.com/proxy/***/graphql")

    def test_hex_token_segment(self):
        token = "0123456789abcdef0123456789abcdef"
        url = f"https://gateway.example.com/gw/{token}/query"
        self.assertNotIn(token, adapter.redact_url(url))

    def test_plain_url_unchanged(self):
        url = "https://gateway.example.com/health"
        self.assertEqual(adapter.redact_url(url), url)


class RedactTextTest(unittest.TestCase):
    def test_uri_only_exception_message(self):
        # http.client.InvalidURL echoes the selector (path + query), not the
        # full URL, so a plain URL replace would miss these keys.
        msg = (
            "URL can't contain control characters. "
            f"'/api/{DEFAULT_KEY}/x?apikey={QUERY_KEY}\nbad' "
            "(found at least '\\n')"
        )
        out = adapter.redact_text(msg)
        self.assertNotIn(DEFAULT_KEY, out)
        self.assertNotIn(QUERY_KEY, out)

    def test_waf_body_echoing_path(self):
        body = f'{{"errors":[{{"message":"forbidden /proxy/{PATH_KEY}/graphql"}}]}}'
        self.assertNotIn(PATH_KEY, adapter.redact_text(body))

    def test_userinfo_and_plain_text(self):
        out = adapter.redact_text("unknown url type: 'https://user:hunter2@host/x'")
        self.assertNotIn("hunter2", out)
        self.assertIn("https://***@host/x", out)
        self.assertEqual(adapter.redact_text("connection refused"), "connection refused")


class HealthAndLogsTest(unittest.TestCase):
    def test_health_body_and_logs_never_expose_key(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]

        secret_url = (
            f"https://gateway.example.com/api/{DEFAULT_KEY}"
            f"/subgraphs/id/{SUBGRAPH_ID}?apikey={QUERY_KEY}"
        )
        env = dict(os.environ)
        env.update(
            {
                "UPSTREAM_URL": secret_url,
                "ADAPTER_LISTEN": f"127.0.0.1:{port}",
                "STUDIO_API_KEY": "",
            }
        )
        proc = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "adapter.py")],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            body = None
            deadline = time.time() + 10
            while time.time() < deadline:
                try:
                    with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/health", timeout=1
                    ) as resp:
                        body = resp.read().decode()
                    break
                except Exception:
                    time.sleep(0.05)
            self.assertIsNotNone(body, "adapter did not answer /health")
        finally:
            proc.terminate()
            stdout, stderr = proc.communicate(timeout=5)

        logs = stdout + stderr
        self.assertTrue(json.loads(body)["ok"])
        # The upstream is still identifiable, but neither the key from the
        # /api/<key> path nor the one in the query string may leak.
        self.assertIn("gateway.example.com", body)
        self.assertIn("gateway.example.com", logs)
        for key in (DEFAULT_KEY, QUERY_KEY):
            self.assertNotIn(key, body)
            self.assertNotIn(key, logs)


class _EchoUpstream(http.server.BaseHTTPRequestHandler):
    """Fake upstream whose 403 body echoes the request URI, like a WAF."""

    def do_POST(self):
        body = f"Forbidden: {self.path} blocked".encode()
        self.send_response(403)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_adapter_post(upstream_url):
    """Start the adapter on upstream_url, POST once, return (body, logs)."""
    port = _free_port()
    env = dict(os.environ)
    env.update(
        UPSTREAM_URL=upstream_url,
        ADAPTER_LISTEN=f"127.0.0.1:{port}",
        STUDIO_API_KEY="",
    )
    proc = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "adapter.py")],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    body = None
    try:
        deadline = time.time() + 10
        while time.time() < deadline and body is None:
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/", data=b'{"query":"{x}"}', method="POST"
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    body = resp.read().decode()
            except urllib.error.URLError:
                time.sleep(0.05)
    finally:
        proc.terminate()
        stdout, stderr = proc.communicate(timeout=5)
    assert body is not None, "adapter did not answer POST"
    return body, stdout + stderr


class PostErrorPathsTest(unittest.TestCase):
    """Every POST error path: response body and logs must not carry the key."""

    def assert_clean(self, body, logs):
        for key in (DEFAULT_KEY, QUERY_KEY, USERINFO_KEY, PATH_KEY):
            self.assertNotIn(key, body)
            self.assertNotIn(key, logs)

    def test_upstream_http_error_body_echoing_uri(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _EchoUpstream)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_port}/api/{DEFAULT_KEY}/x?apikey={QUERY_KEY}"
            body, logs = _run_adapter_post(url)
        finally:
            srv.shutdown()
        self.assertIn("upstream HTTP 403", body)
        self.assert_clean(body, logs)

    def test_unreachable_upstream(self):
        url = f"http://{USERINFO_KEY}:pw@127.0.0.1:{_free_port()}/api/{DEFAULT_KEY}?k={QUERY_KEY}"
        body, logs = _run_adapter_post(url)
        self.assertIn("upstream error", body)
        self.assert_clean(body, logs)

    def test_malformed_upstream_url(self):
        # urllib raises ValueError("unknown url type: '<url>'") at Request().
        body, logs = _run_adapter_post(f"{PATH_KEY}/api/{DEFAULT_KEY}?k={QUERY_KEY}")
        self.assertIn("upstream error", body)
        self.assert_clean(body, logs)

    def test_server_handle_error_is_redacted(self):
        buf = io.StringIO()
        try:
            raise ValueError(f"unknown url type: 'https://h/api/{DEFAULT_KEY}?k={QUERY_KEY}'")
        except ValueError:
            with contextlib.redirect_stderr(buf):
                adapter.Server.handle_error(None, None, ("127.0.0.1", 0))
        out = buf.getvalue()
        self.assertIn("request error", out)
        self.assertNotIn(DEFAULT_KEY, out)
        self.assertNotIn(QUERY_KEY, out)
        self.assertNotIn("Traceback", out)


if __name__ == "__main__":
    unittest.main()

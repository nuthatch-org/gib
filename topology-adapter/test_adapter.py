"""Tests for topology-adapter URL redaction.

Run from the repo root:

    python3 -m unittest discover -s topology-adapter -p 'test_*.py' -v

The keys here are obviously fake and must never appear in output.
"""
import json
import os
import socket
import subprocess
import sys
import time
import unittest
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


if __name__ == "__main__":
    unittest.main()

"""Gateway tests: statistics, watchdog, configuration."""
import dataclasses
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

import gateway_fakes  # noqa: F401  (first: language)
from gateway import config
from gateway.stats import StatsWriter


# ── Statistics ─────────────────────────────────────────────────
class TestStats(unittest.TestCase):
    def test_writes_jsonl_and_rotates(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.jsonl")
            w = StatsWriter(path, max_bytes=200)
            for i in range(20):
                w.write(event="request", i=i)
            self.assertTrue(os.path.exists(path + ".1"))
            with open(path) as f:
                rows = [json.loads(l) for l in f]
            self.assertEqual(rows[-1]["i"], 19)
            self.assertIn("ts", rows[-1])

    def test_a_broken_observer_disturbs_nobody(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.jsonl")
            StatsWriter(path, 10_000, lambda **_: 1 / 0).write(event="request")
            with open(path) as f:
                self.assertEqual(json.loads(f.read())["event"], "request")


class TestWatchdog(unittest.TestCase):
    def test_dead_reply_detection(self):
        from gateway.watchdog import is_dead_reply
        self.assertTrue(is_dead_reply(404, b'{"error": "generation thread died"}'))
        self.assertFalse(is_dead_reply(200, b'generation thread died'))
        self.assertFalse(is_dead_reply(500, b'{"error": "other"}'))

    def test_restart_is_rate_limited(self):
        from gateway.watchdog import DailyWatchdog
        kills = []
        w = DailyWatchdog(1, kill=lambda: kills.append(1), min_gap_s=60)
        self.assertTrue(w.report_dead())
        self.assertFalse(w.report_dead())
        self.assertEqual(len(kills), 1)

    def test_gateway_answers_friendly_and_restarts(self):
        import http.server, urllib.error
        from gateway.server import App, GatewayServer
        from gateway.watchdog import DailyWatchdog

        class Dead(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = b'{"error": "generation thread died"}'
                self.send_response(404); self.send_header("Content-Length", str(len(body))); self.end_headers()
                self.wfile.write(body)
            def do_GET(self):   # /v1/models answers normally — just like the real hung Daily
                body = b'{"data": []}'
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
                self.wfile.write(body)
            def log_message(self, *a): pass
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Dead)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        kills = []
        self.addCleanup(up.server_close)
        self.addCleanup(up.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        stats = os.path.join(tmp.name, "s.jsonl")
        app = App(stats=StatsWriter(stats, max_bytes=1_000_000), watchdog=DailyWatchdog(0, kill=lambda: kills.append(1)))
        gateway = GatewayServer(("127.0.0.1", 0), app)
        self.addCleanup(gateway.server_close)
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        self.addCleanup(gateway.shutdown)
        with mock.patch.dict(config.TARGETS, daily=dataclasses.replace(config.DAILY, port=up.server_address[1])), \
                mock.patch.dict(os.environ, QWEN_AUTO_TRIAGE="0"):
            req = urllib.request.Request(f"http://127.0.0.1:{gateway.server_address[1]}/v1/chat/completions",
                                         json.dumps({"model": "qwen-daily", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                                         {"Content-Type": "application/json", "X-Qwen-Memory": "off"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(ctx.exception.code, 503)
            self.assertIn("neu gestartet", ctx.exception.read().decode())
            self.assertEqual(kills, [1])
            ctx.exception.close()


class TestConfig(unittest.TestCase):
    def test_server_cmd_is_local_and_complete(self):
        cmd = config.server_cmd(config.CODER)
        self.assertIn(config.CODER.hf_id, cmd)
        self.assertEqual(cmd[cmd.index("--host") + 1], "127.0.0.1")
        self.assertEqual(cmd[cmd.index("--max-tokens") + 1], str(config.CODER.max_tokens))

    def test_gateway_not_bound_to_all_interfaces(self):
        self.assertNotIn("0.0.0.0", config.GATEWAY_BIND_HOSTS)

    def test_cli_prints_daily_command(self):
        out = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "gateway", "config.py"),
                              "cmd", "daily"], capture_output=True, text=True, check=True, timeout=30).stdout
        self.assertIn(config.DAILY.hf_id, out)


if __name__ == "__main__":
    unittest.main()

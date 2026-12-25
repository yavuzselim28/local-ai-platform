"""Gateway tests: access keys."""
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

import gateway_fakes  # noqa: F401  (first: language)
from gateway import config
from gateway.stats import StatsWriter


class TestKeyRing(unittest.TestCase):
    """Several valid keys from a file that is re-read on change: rotation without restart or downtime."""
    def setUp(self):
        from gateway.auth import KeyRing
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "api-key")
        self.ring = KeyRing(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)
        os.utime(self.path, ns=(time.time_ns(), time.time_ns() + 1))   # make sure the change is seen

    def test_no_file_means_no_key_required(self):
        self.assertFalse(self.ring.required)

    def test_first_line_current_all_lines_valid(self):
        from gateway.auth import parse_keys
        self.assertEqual(parse_keys("# Kommentar\n neu \n\nalt\n"), ("neu", "alt"))
        self.write("neu\nalt\n")
        self.assertTrue(self.ring.valid("neu") and self.ring.valid("alt"))
        self.assertFalse(self.ring.valid("anders") or self.ring.valid(""))

    def test_change_is_picked_up_without_restart(self):
        self.write("alt\n")
        self.assertTrue(self.ring.valid("alt"))
        with self.assertLogs("gateway.auth", "INFO"):
            self.write("neu\n")
            self.assertTrue(self.ring.valid("neu"))
        self.assertFalse(self.ring.valid("alt"))

    def test_unreadable_file_never_opens_the_gateway(self):
        self.write("geheim\n")
        for name in ("os.stat", "builtins.open"):
            for error in (PermissionError("nein"), OSError("I/O")):
                self.ring.__init__(self.path)                      # nothing loaded yet
                with self.subTest(name, error=error), self.assertLogs("gateway.auth", "WARNING"):
                    with mock.patch(name, side_effect=error):
                        self.assertTrue(self.ring.required)
                        self.assertFalse(self.ring.valid("geheim") or self.ring.valid(""))
                    self.assertTrue(self.ring.valid("geheim"))     # readable again: works without a restart
                    self.write("neu\n")
                    with mock.patch(name, side_effect=error):
                        self.assertTrue(self.ring.required and self.ring.valid("geheim"))
                self.write("geheim\n")
        os.remove(self.path)
        self.assertFalse(self.ring.required)                       # deleted on purpose

    def test_static_keys_ignore_the_file(self):
        from gateway.auth import KeyRing
        self.write("aus-datei\n")
        ring = KeyRing(self.path, static=("fest",))
        self.assertEqual(ring.keys(), ("fest",))

    def test_current_key_for_clients_is_the_first_line(self):
        self.write("neu\nalt\n")
        with mock.patch.dict(os.environ, {"QWEN_GATEWAY_KEY_FILE": self.path}):
            os.environ.pop("QWEN_GATEWAY_KEY", None)
            with mock.patch.object(config, "GATEWAY_KEY_FILE", self.path):
                self.assertEqual(config.gateway_key(), "neu")
                self.assertEqual(config.auth_headers(), {"Authorization": "Bearer neu"})


class TestGatewayKey(unittest.TestCase):
    """With a key configured, nothing but /health works without it (user headers are only trusted then)."""
    KEY = "geheim-123"

    def setUp(self):
        from gateway.auth import KeyRing
        from gateway.server import App, GatewayServer
        self.tmp = tempfile.TemporaryDirectory()
        stats = StatsWriter(os.path.join(self.tmp.name, "s.jsonl"), max_bytes=1_000_000)
        self.gateway = GatewayServer(("127.0.0.1", 0), App(stats=stats, keys=KeyRing(static=(self.KEY,))))
        threading.Thread(target=self.gateway.serve_forever, args=(0.02,), daemon=True).start()

    def tearDown(self):
        self.gateway.shutdown(); self.gateway.server_close(); self.tmp.cleanup()

    def status(self, path, auth=None, post=False):
        import urllib.error
        import urllib.request
        headers = {"Content-Type": "application/json", **({"Authorization": auth} if auth else {})}
        req = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}{path}",
                                     b"{}" if post else None, headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_requests_without_valid_key_are_refused(self):
        with self.assertLogs("gateway", "WARNING"):
            self.assertEqual(self.status("/v1/chat/completions", post=True), 401)
            self.assertEqual(self.status("/v1/chat/completions", "Bearer falsch", post=True), 401)
            self.assertEqual(self.status("/layout-parsing", "Bearer", post=True), 401)
            self.assertEqual(self.status("/v1/models"), 401)

    def test_valid_key_passes(self):
        self.assertEqual(self.status("/v1/models", f"Bearer {self.KEY}"), 200)
        self.assertEqual(self.status("/v1/unbekannt", f"Bearer {self.KEY}", post=True), 404)   # past the check
        self.assertEqual(self.status("/v1/unbekannt", f"token {self.KEY}", post=True), 404)    # Open WebUI OCR

    def test_health_stays_open(self):
        self.assertEqual(self.status("/health"), 200)

    def test_auth_headers_follow_config(self):
        with mock.patch.dict(os.environ, {"QWEN_GATEWAY_KEY": " k1 "}):
            self.assertEqual(config.auth_headers(), {"Authorization": "Bearer k1"})
        with mock.patch.dict(os.environ, {"QWEN_GATEWAY_KEY": "", "QWEN_GATEWAY_KEY_FILE": "/nicht/da"}):
            self.assertEqual(config.auth_headers(), {})


if __name__ == "__main__":
    unittest.main()

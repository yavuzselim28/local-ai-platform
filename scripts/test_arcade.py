"""Offline checks for the local arcade dashboard."""
import contextlib
import errno
import http.client
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import arcade


class TestArcade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, value in ((arcade, {"TOKEN_FILE": Path(tmp.name) / "x/token"}), (arcade.Handler, {"token": ""})):
            p = patch.multiple(target, **value)
            p.start()
            self.addCleanup(p.stop)

    @patch("arcade.open_page")
    @patch("arcade.ThreadingHTTPServer")
    def test_dashboard_starts_without_browser(self, server, browser):
        with patch("builtins.print"):
            self.assertEqual(arcade.main(["--no-open"]), 0)
        server.assert_called_once_with(("127.0.0.1", arcade.PORT), arcade.Handler)
        server.return_value.serve_forever.assert_called_once()
        browser.assert_not_called()

    @patch("arcade.open_page")
    @patch("arcade.ThreadingHTTPServer", side_effect=OSError(errno.EADDRINUSE, "busy"))
    def test_reuse_only_the_dashboard(self, server, browser):
        with patch("builtins.print"), patch("arcade.already_running", side_effect=[False, True]):
            self.assertEqual(arcade.main([]), 1)
            browser.assert_not_called()
            self.assertEqual(arcade.main([]), 0)
            browser.assert_called_once_with(f"http://127.0.0.1:{arcade.PORT}/#")

    def test_only_known_jobs_in_this_checkout(self):
        ops = arcade.ROOT / "ops/ops.py"
        lines = [f"python3 {ops} patch --dry-run", f"Python {ops} admin-key", "python3 /other/ops/ops.py scan",
                 f"python3 {arcade.ROOT}/ops/agents/evaluation.py --last", f"echo python3 {ops} rotate"]
        self.assertEqual(arcade.jobs(lines), {"patch": "dry"})

    def test_review_ends_and_expires(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "progress.log"
            log.write_text("11:45:00 Claude prüft Teil 2 von 3 …\n")
            self.assertEqual(arcade.review(log), {"claude": "2/3"})
            log.write_text("11:45:01 Qwen reviews private_file.py …\n")
            self.assertEqual(arcade.review(log), {"qwen": ""})
            os.utime(log, (1, 1))
            self.assertEqual(arcade.review(log), {})
            log.write_text("11:45:00 Offline-tests running …\n11:46:00 Offline-tests passed\n")
            self.assertEqual(arcade.review(log), {})

    def test_events_do_not_expose_raw_logs(self):
        lines = ['{"ts":123,"event":"ocr","seconds":1.2,"error":"private text"}', '{"ts":1', '[]',
                 '{"ts":124,"event":"request","seconds":2,"target":"private"}']
        self.assertEqual(arcade.recent(lines), [[123, "ocr", 1.2, True]])

    def test_activity_is_filtered_and_optional(self):
        self.assertIsNone(arcade.activity(None))
        self.assertIsNone(arcade.activity({"active": []}))
        raw = {"active": {"chat": 2, "private": 3, "eval": True}, "recent": ["memory", "private"]}
        self.assertEqual(arcade.activity(raw), {"active": {"chat": 2}, "recent": ["memory"]})

    def test_offline_gateway(self):
        with patch("arcade.http.client.HTTPConnection", side_effect=ConnectionRefusedError):
            self.assertIsNone(arcade.health())

    @contextlib.contextmanager
    def running(self):
        server = arcade.ThreadingHTTPServer(("127.0.0.1", 0), arcade.Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.object(arcade, "PORT", port):
                yield port
        finally:
            server.shutdown()
            server.server_close()

    def test_a_silent_connection_blocks_nobody(self):
        with self.running() as port, socket.create_connection(("127.0.0.1", port)):
            self.assertTrue(arcade.already_running())
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                conn.request("GET", "/", headers={"Host": "example.org"})
                self.assertEqual(conn.getresponse().status, 403)
        self.assertTrue(arcade.Handler.timeout)

    def test_state_only_with_the_token_of_this_start(self):
        with patch.object(arcade, "snapshot", dict), self.running() as port:
            def status(token):
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                    conn.request("GET", "/state", headers={"X-Arcade-Token": token})
                    return conn.getresponse().status
            self.assertEqual(status(""), 403)
            old, arcade.Handler.token = arcade.new_token(), arcade.new_token()
            self.assertEqual([status(t) for t in ("", old, arcade.TOKEN_FILE.read_text())], [403, 403, 200])
            self.assertEqual(arcade.TOKEN_FILE.stat().st_mode & 0o777, 0o600)

    def test_token_is_not_in_the_arguments_of_a_process(self):
        with patch("arcade.subprocess.run") as run:
            arcade.open_page("http://127.0.0.1/#secret")
        self.assertNotIn("secret", str(run.call_args.args))
        self.assertIn("secret", run.call_args.kwargs["input"])

    def test_page_in_both_languages(self):
        for code, text in (("en", "const texts={};"), ("de", "Einsatzplan")):
            with self.subTest(code), patch.dict(os.environ, AI_LANG=code):
                page = arcade.page().decode()
                self.assertIn(text, page)
                self.assertIn(f'<html lang="{code}">', page)
                self.assertEqual(page.count("</script>"), 1)

    def test_steps_of_a_run_in_another_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "ops/agents").mkdir(parents=True)
            (root / "ops/agents/patch.py").touch()
            (root / "ops/state").mkdir()
            line = [f"python3 {root}/ops/ops.py patch"]
            self.assertEqual(arcade.jobs(line), {"patch": ""})
            for step, seen in (("webui", {"patch": "webui"}), ("scan", {"patch": "", "scan": ""}), ("private", {"patch": ""}), (["scan"], {"patch": ""})):
                (root / "ops/state/step.json").write_text(json.dumps({"step": step}))
                self.assertEqual(arcade.jobs(line), seen)
            self.assertEqual(arcade.jobs([line[0] + " --dry-run"]), {"patch": "dry"})

    def test_an_aborted_review_is_over(self):
        self.assertTrue(arcade.reviewing(["python3 ops/agents/quality.py --pre-push"]))
        self.assertEqual((arcade.jobs(["python3  "]), arcade.reviewing(["python3  "])), ({}, False))
        with patch.multiple(arcade, observe=lambda: ({}, None), health=lambda: None, review=lambda path: {"codex": ""}):
            self.assertEqual(arcade.snapshot()["review"], {}, "without the process list nobody knows")
        self.assertFalse(arcade.reviewing([f"python3 {arcade.ROOT}/ops/agents/quality.py --watch", "vim ops/agents/quality.py"]))


if __name__ == "__main__":
    unittest.main()

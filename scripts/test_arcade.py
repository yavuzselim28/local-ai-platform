"""Offline checks for the local arcade dashboard."""
import contextlib
import errno
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import arcade


class TestArcade(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, value in ((arcade, {"room_file": lambda: Path(tmp.name) / "x/room.sqlite"}), (arcade.Handler, {"token": ""})):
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
        with patch("builtins.print"), patch("arcade.already_running", side_effect=lambda token: token == "good"):
            self.assertEqual(arcade.main([]), 1)            # no token, so it is not ours
            arcade.token_file().parent.mkdir()
            arcade.token_file().write_text("good")
            browser.assert_not_called()
            self.assertEqual(arcade.main([]), 0)
            browser.assert_called_once_with(f"http://127.0.0.1:{arcade.PORT}/#good")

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

    def test_meeting_is_shown(self):
        with tempfile.TemporaryDirectory() as d, patch.object(arcade, "room_file", lambda: Path(d) / "room.sqlite"):
            self.assertEqual(arcade.meeting(), {"id": 0, "open": False, "topics": 0, "messages": [], "answering": [], "informed": [], "failed": []})
            self.assertFalse(arcade.room_file().exists())
            room = arcade.Room(arcade.room_file())
            topic = room.start("one")
            for i in range(31):
                room.post(topic, f"<b>{i}</b>", "codex")
            view = arcade.meeting()
            self.assertEqual((view["id"], view["open"], [m[3] for m in view["messages"]]), (topic, True, [f"<b>{i}</b>" for i in range(1, 31)]))
            arcade.room_file().write_text("damaged" * 1000)
            self.assertIsNone(arcade.meeting())

    def test_only_the_page_of_this_start_can_write(self):
        with tempfile.TemporaryDirectory() as d, patch.object(arcade, "room_file", lambda: Path(d) / "room.sqlite"), self.running() as port:
            arcade.Handler.token = "good"
            here = f"http://127.0.0.1:{port}"

            def post(data, token="good", origin=here, path="/meeting"):
                body = data if isinstance(data, str) else json.dumps(data)
                with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                    conn.request("POST", path, body, {"X-Arcade-Token": token, "Origin": origin})
                    response = conn.getresponse()
                    return response.status, response.read()
            start = {"action": "start", "text": "one"}
            for more, code in (({"token": ""}, 403), ({"token": "old"}, 403), ({"origin": "http://example.org"}, 403), ({"path": "/state"}, 400)):
                self.assertEqual(post(start, **more)[0], code)
            self.assertEqual([post(bad)[0] for bad in ("", "{", "x" * 32769, "x" * 65000)], [400] * 4)
            self.assertFalse(arcade.room_file().exists())
            self.assertEqual(post(start)[0], 200)
            code, reply = post({"action": "send", "topic": 1, "text": "two"})
            self.assertEqual((code, [m[1:] for m in json.loads(reply)["meeting"]["messages"]]), (200, [["user", "topic", "one"], ["user", "message", "two"]]))
            for bad in ([], {"action": "decide", "topic": 1, "text": "x"}, {"action": "send", "topic": "1", "text": "x"}, {"action": "send", "topic": 1},
                        {"action": "stop"}, {"action": "stop", "topic": 10**20}, {"action": "send", "topic": 9, "text": "x"}, {"action": "send", "topic": 10**20, "text": "x"}):
                with self.subTest(bad):
                    code, reply = post(bad)
                    self.assertEqual((code, bool(json.loads(reply)["error"])), (409, True))
            self.assertEqual([m[3] for m in arcade.meeting()["messages"]], ["one", "two"])
            with patch.object(arcade.answers, "cancel") as cancel:
                self.assertEqual(post({"action": "stop", "topic": 1})[0], 200)
            cancel.assert_called_once_with(1)
            self.assertFalse(arcade.meeting()["open"])

    def test_nobody_keeps_a_connection_by_sending_slowly(self):
        with self.running() as port, patch.object(arcade, "REQUEST_S", 0.5), contextlib.closing(socket.create_connection(("127.0.0.1", port), timeout=5)) as conn:
            arcade.Handler.token = "good"
            conn.sendall(f"POST /meeting HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: http://127.0.0.1:{port}\r\nX-Arcade-Token: good\r\nContent-Length: 9999\r\n\r\n".encode())
            start = time.monotonic()
            with self.assertRaises(OSError):
                while time.monotonic() - start < 5:
                    conn.sendall(b"x")
                    time.sleep(0.05)
            self.assertTrue(0.4 < time.monotonic() - start < 5)

    def test_who_answers(self):
        asked = []          # the room is the temporary one of setUp
        with patch.object(arcade.answers, "ask", lambda *question: asked.append(question)):
            arcade.write_meeting({"action": "start", "text": "one", "agents": ["claude", "codex"]})
            arcade.write_meeting({"action": "send", "topic": 1, "text": "two", "agents": ["codex"]})
            arcade.write_meeting({"action": "send", "topic": 1, "text": "three"})
            for agents in ("claude", ["user"], [["claude"]], [1], None):
                with self.assertRaises(ValueError):
                    arcade.write_meeting({"action": "send", "topic": 1, "text": "no", "agents": agents})
            with self.assertRaises(ValueError):
                arcade.write_meeting({"action": "send", "topic": 7, "text": "no such topic", "agents": ["codex"]})
        self.assertEqual(asked, [(1, 1, ["claude", "codex"]), (1, 2, ["codex"]), (1, 3, [])])
        self.assertEqual([m[3] for m in arcade.meeting()["messages"]], ["one", "two", "three"])

    def test_events_do_not_expose_raw_logs(self):
        lines = ['{"ts":123,"event":"ocr","seconds":1.2,"error":"private text"}', '{"ts":1', '[]',
                 '{"ts":124,"event":"request","seconds":2,"target":"private"}']
        self.assertEqual(arcade.recent(lines), [[123, "ocr", 1.2, True]])

    def test_activity_is_filtered_and_optional(self):
        self.assertIsNone(arcade.activity(None))
        self.assertIsNone(arcade.activity({"active": []}))
        raw = {"active": {"chat": 2, "private": 3, "eval": True}, "recent": ["memory", "private"]}
        self.assertEqual(arcade.activity(raw), {"active": {"chat": 2}, "recent": ["memory"]})

    def test_gateway_that_never_finishes(self):
        got = []

        class Slow(arcade.BaseHTTPRequestHandler):
            def do_GET(self):
                got.append(dict(self.headers))
                self.send_response(200)
                self.end_headers()
                with contextlib.suppress(OSError):
                    for _ in range(100):
                        self.wfile.write(b" ")
                        time.sleep(.1)

            def log_message(self, *args):
                pass
        server = arcade.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        start = time.monotonic()
        with patch.multiple(arcade.config, GATEWAY_PORT=server.server_address[1], gateway_key=lambda: "the-key"), patch.object(arcade, "HEALTH_S", .5):
            self.assertIsNone(arcade.health())
        self.assertLess(time.monotonic() - start, 5)
        self.assertNotIn("the-key", str(got))
        self.assertIn("X-Qwen-Dashboard", got[0])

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
            arcade.Handler.token = "good"
            self.assertEqual([arcade.already_running(t) for t in ("good", "old", "")], [True, False, False])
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
            self.assertEqual([status(t) for t in ("", old, arcade.token_file().read_text())], [403, 403, 200])
            self.assertEqual(arcade.token_file().stat().st_mode & 0o777, 0o600)

    def test_token_is_not_in_the_arguments_of_a_process(self):
        with patch("arcade.subprocess.run") as run:
            arcade.open_page("http://127.0.0.1/#secret")
        self.assertNotIn("secret", str(run.call_args.args))
        self.assertIn("secret", run.call_args.kwargs["input"])

    def test_a_foreign_listener_is_not_ours(self):
        asked = []

        class Foreign(arcade.BaseHTTPRequestHandler):
            def do_GET(self):
                asked.append(self.path + str(self.headers))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"yes")

            def log_message(self, *args):
                pass
        server = arcade.ThreadingHTTPServer(("127.0.0.1", 0), Foreign)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with patch.object(arcade, "PORT", server.server_address[1]):
            self.assertFalse(arcade.already_running("the-token"))
        self.assertEqual((len(asked), "the-token" in str(asked)), (1, False))

    def test_dashboard_of_another_clone_is_not_ours(self):
        with self.running():
            arcade.Handler.token = arcade.new_token()
            self.assertTrue(arcade.already_running(arcade.token_file().read_text()))
            with tempfile.TemporaryDirectory() as d, patch.object(arcade, "room_file", lambda: Path(d) / "room.sqlite"), \
                    patch("arcade.open_page") as browser, patch("builtins.print"):
                self.assertEqual(arcade.main([]), 1)
                browser.assert_not_called()

    def test_token_ends_with_the_server(self):
        seen = []

        class Server(arcade.ThreadingHTTPServer):
            def serve_forever(self):
                seen.append(arcade.token_file().read_text())
                raise KeyboardInterrupt
        with patch("arcade.ThreadingHTTPServer", Server), patch.object(arcade, "PORT", 0), patch("builtins.print"):
            self.assertEqual(arcade.main(["--no-open"]), 0)
        self.assertTrue(seen[0])
        self.assertFalse(arcade.token_file().exists())

    def test_end_of_the_terminal_ends_it_properly(self):
        code = ("import sys, pathlib, time, socket; socket.getfqdn = lambda *a: 'x'; sys.path.insert(0, sys.argv[1]); import arcade; arcade.PORT = 0; "
                "arcade.room_file = lambda: pathlib.Path(sys.argv[2]) / 'room.sqlite'; "
                "arcade.answers.close = lambda: (print('closing', flush=True), time.sleep(0.5), print('closed', flush=True)); arcade.open_page = lambda url: time.sleep(30); sys.exit(arcade.main(sys.argv[3:]))")
        for sig, more in ((signal.SIGTERM, ["--no-open"]), (signal.SIGHUP, ["--no-open"]), (signal.SIGHUP, [])):      # also while the browser opens
            with self.subTest(sig, more=more), tempfile.TemporaryDirectory() as d:
                proc = subprocess.Popen([sys.executable, "-c", code, str(arcade.ROOT / "scripts"), d, *more], stdout=subprocess.PIPE, text=True)
                stuck = threading.Timer(20, proc.kill)
                stuck.start()
                self.addCleanup(stuck.cancel)
                with proc.stdout:
                    proc.stdout.readline()
                    time.sleep(0.2)
                    proc.send_signal(sig)
                    self.assertEqual(proc.stdout.readline(), "closing\n")
                    proc.send_signal(sig)           # impatient
                    self.assertEqual(proc.stdout.read(), "closed\n")
                self.assertEqual(proc.wait(10), 0)
                self.assertFalse((Path(d) / "arcade-token").exists())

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

    def test_checkout_with_spaces_in_its_path(self):
        with tempfile.TemporaryDirectory(suffix=" my projects") as d:
            root = Path(d)
            (root / "ops/agents").mkdir(parents=True)
            for name in ("ops/ops.py", "ops/agents/patch.py", "ops/agents/quality.py"):
                (root / name).touch()
            self.assertEqual(arcade.jobs([f"/usr/bin/python3 {root}/ops/ops.py patch --dry-run"]), {"patch": "dry"})
            self.assertTrue(arcade.reviewing([f"python3 {root}/ops/agents/quality.py --release"]))
            self.assertFalse(arcade.reviewing([f"python3 {root}/ops/agents/quality.py --status"]))
        self.assertEqual(arcade.jobs([f"python3 /x/other.py {root}/ops/ops.py patch"]), {})

    def test_an_aborted_review_is_over(self):
        self.assertTrue(arcade.reviewing(["python3 ops/agents/quality.py --pre-push"]))
        self.assertEqual((arcade.jobs(["python3  "]), arcade.reviewing(["python3  "])), ({}, False))
        with patch.multiple(arcade, observe=lambda: ({}, None), health=lambda: None, review=lambda path: {"codex": ""}):
            self.assertEqual(arcade.snapshot()["review"], {}, "without the process list nobody knows")
        self.assertFalse(arcade.reviewing([f"python3 {arcade.ROOT}/ops/agents/quality.py --watch", "vim ops/agents/quality.py"]))


if __name__ == "__main__":
    unittest.main()

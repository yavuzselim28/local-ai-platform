#!/usr/bin/env python3
"""Tests for the small command line tools ai_remote.py and memory_cli.py. No network, no services.

python3 scripts/test_tools.py"""
import contextlib
import io
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_remote  # noqa: E402
import memory_cli  # noqa: E402


class TestRemote(unittest.TestCase):
    """Sharing needs proof that the initial password no longer works."""
    def turn_on(self, answer):
        calls = []
        state = {"BackendState": "Running", "CertDomains": ["x"], "Self": {"DNSName": "mac.example.ts.net."}}
        with mock.patch.object(ai_remote.urllib.request, "urlopen", **answer), mock.patch.object(ai_remote, "webui_auth", lambda: True), \
                mock.patch.object(ai_remote, "status", lambda: state), contextlib.redirect_stdout(io.StringIO()) as out, \
                mock.patch.object(ai_remote, "ts", lambda *a, **k: calls.append(a) or (0, "")):
            return ai_remote.turn_on(), calls, out.getvalue()

    def error(self, code):
        return {"side_effect": urllib.error.HTTPError("u", code, "x", {}, io.BytesIO())}

    def test_unclear_answer_is_not_shared(self):
        for answer in (self.error(500), self.error(429), self.error(404), {"side_effect": TimeoutError()},
                       {"side_effect": ConnectionResetError()}):
            rc, calls, out = self.turn_on(answer)
            self.assertEqual((rc, calls), (1, []), answer)
            self.assertIn("Nicht prüfbar", out)

    def test_initial_password_is_not_shared(self):
        ok = mock.MagicMock()
        ok.__enter__.return_value.status = 200
        rc, calls, out = self.turn_on({"return_value": ok})
        self.assertEqual((rc, calls), (1, []))
        self.assertIn("Startpasswort", out)

    def test_rejected_password_is_shared(self):
        for code in (400, 401, 403):
            rc, calls, _ = self.turn_on(self.error(code))
            self.assertEqual((rc, calls[0][0]), (0, "serve"))


class TestPurge(unittest.TestCase):
    """The old state is deleted only if every memory of every user is there again, unchanged."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.palace = self.home / "palace"
        self.palace.mkdir()
        (self.palace / "old").touch()
        self.backup = self.home / "mempalace-1.tar.gz"
        self.backup.touch()
        self.store = {f"d{i}": ("chats" if i % 2 else "chats-other", f"text {i}") for i in range(230)}
        self.launchctl = []

    def call(self, tool, **args):
        if tool == "mempalace_list_drawers":
            ids = [i for i in self.store if args.get("wing") in (None, self.store[i][0])]
            return {"drawers": [{"drawer_id": i} for i in ids[args["offset"]:args["offset"] + 100]], "total": len(ids)}
        return {"results": [{"drawer_id": i, "wing": self.store[i][0], "room": "r", "content": self.store[i][1]} for i in args["drawer_ids"]],
                "errors": 0}

    def purge(self, rebuilt, gone=113, call=None):
        def rebuild(*a, **k):
            self.palace.rename(self.home / "palace.pre-rebuild-1")
            self.palace.mkdir()
            rebuilt()
            return mock.Mock(returncode=0, stdout="Rebuild complete", stderr="")

        def launchctl(*args):
            self.launchctl.append(args[0])
            return gone if args[0] == "print" else 0
        with mock.patch.multiple(memory_cli, call=call or self.call, _launchctl=launchctl, _wait=lambda check, s: check(),
                                 service_start=lambda: True, confirm=lambda *a: True, BACKUP_DIR=self.home, PALACE_DB=self.palace / "db"), \
                mock.patch.object(memory_cli.subprocess, "run", rebuild), contextlib.redirect_stdout(io.StringIO()):
            try:
                memory_cli.cmd_purge(None)
                return True
            except SystemExit:
                return False

    def assert_old_state(self):
        self.assertTrue((self.palace / "old").exists() and self.backup.exists())

    def test_complete_rebuild(self):
        self.assertTrue(self.purge(lambda: self.store.update(new=("chats", "written meanwhile"))))
        self.assertEqual([p.name for p in self.home.iterdir()], ["palace"])

    def test_loss_in_another_area_and_changed_content(self):
        for name, change in (("lost", lambda: self.store.pop("d0")), ("changed", lambda: self.store.update(d0=("chats-other", "x"))),
                             ("moved", lambda: self.store.update(d0=("chats", "text 0")))):
            with self.subTest(name):
                self.setUp()
                self.assertFalse(self.purge(change))
                self.assert_old_state()

    def test_unreadable_list_changes_nothing(self):
        self.assertFalse(self.purge(lambda: None, call=lambda tool, **a: {"error": "broken"}))
        self.assertEqual(self.launchctl, [])
        self.assert_old_state()

    def test_unconfirmed_stop_never_rebuilds(self):
        for rc in (0, 1, 5, 125):
            self.assertFalse(self.purge(lambda: self.fail("rebuilt"), gone=rc))
            self.assert_old_state()


if __name__ == "__main__":
    unittest.main()

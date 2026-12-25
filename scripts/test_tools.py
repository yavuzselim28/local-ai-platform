#!/usr/bin/env python3
"""Tests for the small command line tools ai_remote.py and memory_cli.py. No network, no services.

python3 scripts/test_tools.py"""
import contextlib
import io
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

os.environ["AI_LANG"] = "de"   # this way the translations are checked as well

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


    def test_off_needs_proof(self):
        for off, state, rc in (((1, "could not connect to daemon"), (1, "not running"), 1), ((0, ""), (0, '{"TCP": {":8443": {}}}'), 1),
                               ((1, "handler does not exist"), (0, "{}"), 0), ((0, ""), (0, "{}"), 0)):
            with mock.patch.object(ai_remote, "ts", lambda *a, off=off, state=state, **k: state if "status" in a else off), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(ai_remote.turn_off(), rc)
                self.assertEqual("Freigabe aus." in out.getvalue(), not rc)


class TestConfirm(unittest.TestCase):
    """What counts as a yes before something is deleted for good — in both languages."""
    def test_answers(self):
        for lang in ("en", "de"):
            for answer, short, full in (("y", 1, 0), ("j", 1, 0), ("yes", 1, 1), ("ja", 1, 1), (" JA ", 1, 1), ("", 0, 0), ("n", 0, 0), ("yess", 0, 0), (EOFError, 0, 0)):
                with self.subTest(lang=lang, answer=answer), mock.patch.dict(os.environ, {"AI_LANG": lang}), mock.patch("builtins.input", side_effect=[answer, answer]):
                    self.assertEqual((memory_cli.confirm("?"), memory_cli.confirm("?", full=True)), (bool(short), bool(full)))

    def test_choice(self):
        rows = [{"n": 1}, {"n": 2}]
        for answer, chosen in (("all", rows), ("alle", rows), ("2", rows[1:]), ("", []), ("3", None), ("x", None)):
            with self.subTest(answer), mock.patch("builtins.input", return_value=answer):
                if chosen is None:
                    self.assertRaises(SystemExit, memory_cli.choose, rows)
                else:
                    self.assertEqual(memory_cli.choose(rows), chosen)


class TestDelete(unittest.TestCase):
    """Private memories: "deleted" is said only about what the service confirmed."""
    def test_only_confirmed_deletions_count(self):
        ids = [str(n) for n in range(600)]
        for answers, ok, said in (([{"deleted": 500, "errors": 0}, {"deleted": 100}], True, ["✓ 600 "]),
                                  ([{"deleted": 497, "errors": 3}, {"deleted": 100}], False, ["✓ 597 ", "3 NICHT als gelöscht"]),
                                  ([{"error": "no palace"}, {"error": "no palace"}], False, ["600 NICHT als gelöscht"]),
                                  ([{"deleted": 500, "errors": 1}, {"deleted": 100}], False, ["✓ 600 ", "1 NICHT als gelöscht"]),
                                  ([{"deleted": 500}, {"deleted": 100, "revisions_error": "x"}], False, ["✓ 600 ", "Frühere Fassungen"])):
            with self.subTest(answers), mock.patch.object(memory_cli, "call", side_effect=answers) as call, contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(memory_cli.delete(ids), ok)
                self.assertEqual([c.kwargs["drawer_ids"] for c in call.call_args_list], [ids[:500], ids[500:]])
                for part in said:
                    self.assertIn(part, out.getvalue())
                self.assertEqual("✓" in out.getvalue(), "✓" in said[0])

    def test_command(self):
        """--yes or a confirmed question deletes, "no" does not; what is left over is an error for scripts too."""
        for yes, answer, deleted, calls, code in ((True, None, 2, 1, 0), (True, None, 1, 1, 1), (False, True, 2, 1, 0),
                                                  (False, True, 1, 1, 1), (False, False, 2, 0, 0)):
            with self.subTest(yes=yes, answer=answer, deleted=deleted), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.multiple(memory_cli, resolve=lambda ids: ids, confirm=lambda *a, answer=answer, **k: answer), \
                    mock.patch.object(memory_cli, "call", return_value={"deleted": deleted}) as call:
                got = 0
                try:
                    memory_cli.cmd_delete(mock.Mock(ids=["a", "b"], yes=yes))
                except SystemExit as e:
                    got = e.code
                self.assertEqual((call.call_count, got), (calls, code))


class TestPurge(unittest.TestCase):
    """The old state is deleted only if every memory of every user is there again, unchanged; the service is off until then."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.palace = self.home / "palace"
        self.backup = self.home / "mempalace-1.tar.gz"
        self.backup.touch()
        self.write(self.palace)
        self.old, self.calls = memory_cli.snapshot(self.palace), []

    def write(self, folder, change=lambda rows: None):
        rows = {f"d{i}": ["chats" if i % 2 else "chats-other", f"text {i}", "2026-12-01", i] for i in range(20)}
        change(rows)
        folder.mkdir()
        with contextlib.closing(sqlite3.connect(folder / "chroma.sqlite3")) as c:
            c.executescript("create table collections(id, name); create table segments(id, collection); insert into collections values (1, 'x');"
                            "insert into segments values (1, 1); create table embeddings(id, segment_id, embedding_id);"
                            "create table embedding_metadata(id, key, string_value, int_value, float_value, bool_value);")
            for n, (i, (wing, text, filed, chunk)) in enumerate(rows.items()):
                c.execute("insert into embeddings values (?, 1, ?)", (n, i))
                c.executemany("insert into embedding_metadata values (?, ?, ?, ?, null, null)", [(n, "wing", wing, None), (n, "chroma:document", text, None),
                                                                                                      (n, "filed_at", filed, None), (n, "chunk_index", None, chunk)])
            c.commit()

    def purge(self, new=lambda rows: None, error=None, gone=113, starts=True):
        """new: what the rebuild changes, None = it does not get that far, False = nothing in the place of the old one."""
        def rebuild(*a, **k):
            self.assertIn("timeout", k)
            self.calls.append("rebuild")
            if new is not None:
                self.palace.rename(self.home / "palace.pre-rebuild-1")
            if new:
                self.write(self.palace, new)
            if error:
                raise error
            return mock.Mock(returncode=0, stdout="Rebuild complete", stderr="")
        with mock.patch.multiple(memory_cli, all_drawers=lambda: [], _launchctl=lambda *a: gone if a[0] == "print" else 0,
                                 _wait=lambda check, s: check(), service_start=lambda: self.calls.append("start") or starts,
                                 confirm=lambda *a, **k: True, BACKUP_DIR=self.home, PALACE_DB=self.palace / "chroma.sqlite3"), \
                mock.patch.object(memory_cli.subprocess, "run", rebuild), contextlib.redirect_stdout(io.StringIO()):
            try:
                memory_cli.cmd_purge(None)
                return True
            except SystemExit:
                return False

    def assert_old_state(self):
        self.assertEqual(memory_cli.snapshot(self.palace), self.old)
        self.assertTrue(self.backup.exists())

    def test_unconfirmed_stop_starts_the_service_again(self):
        for starts, said in ((True, "antwortet noch"), (False, "antwortet nicht")):
            with self.subTest(starts), mock.patch.multiple(memory_cli, _launchctl=lambda *a: 1, _wait=lambda check, s: check(),
                                                           service_start=lambda starts=starts: self.calls.append("start") or starts):
                with self.assertRaises(SystemExit) as stop:
                    memory_cli.service_stop()
                self.assertIn(said, str(stop.exception))
        self.assertEqual(self.calls, ["start", "start"])

    def test_complete_rebuild(self):
        self.assertTrue(self.purge())
        self.assertEqual(([p.name for p in self.home.iterdir()], self.calls), (["palace"], ["rebuild", "start"]))
        self.assertEqual(memory_cli.snapshot(self.palace), self.old)

    def test_loss_and_changes_in_any_area(self):
        for name, change in (("lost", lambda r: r.pop("d0")), ("changed", lambda r: r.update(d0=["chats-other", "x", "2026-12-01", 0])),
                             ("date lost", lambda r: r.update(d0=["chats-other", "text 0", None, 0])),
                             ("number changed", lambda r: r.update(d0=["chats-other", "text 0", "2026-12-01", 7])),
                             ("moved", lambda r: r.update(d0=["chats", "text 0", "2026-12-01", 0])), ("added", lambda r: r.update(new=["chats", "x", None, 1]))):
            with self.subTest(name):
                self.setUp()
                self.assertFalse(self.purge(change))
                self.assert_old_state()
                self.assertEqual(self.calls, ["rebuild", "start"])         # started only once the old state is back

    def test_crash_and_timeout(self):
        for error in (OSError("not installed"), memory_cli.subprocess.TimeoutExpired("x", 1), KeyboardInterrupt()):
            for new in (None, lambda r: r.clear(), False):
                self.setUp()
                self.assertFalse(self.purge(new, error))
                self.assert_old_state()

    def test_failed_way_back_leaves_the_service_off(self):
        real = Path.rename

        def rename(path, target):
            if path.name.startswith("palace.pre-rebuild") and path.parent == self.home:
                raise OSError("I/O")
            return real(path, target)
        with mock.patch.object(Path, "rename", rename):
            self.assertFalse(self.purge(lambda r: r.clear()))
        self.assertEqual(self.calls, ["rebuild"])
        self.assertEqual(memory_cli.snapshot(self.home / "palace.pre-rebuild-1"), self.old)
        self.assertTrue(self.backup.exists())

    def test_old_state_stays_if_the_service_does_not_start(self):
        self.assertFalse(self.purge(starts=False))
        self.assertTrue((self.home / "palace.pre-rebuild-1").exists() and self.backup.exists())

    def test_second_interrupt_leaves_the_service_off(self):
        with mock.patch.object(memory_cli, "rebuild", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.purge()
        self.assertEqual(self.calls, [])

    def test_unreadable_database_changes_nothing(self):
        (self.palace / "chroma.sqlite3").write_bytes(b"damaged" * 100)
        self.assertFalse(self.purge())
        self.assertEqual(self.calls, ["start"])
        self.assertTrue(self.backup.exists())

    def test_unconfirmed_stop_never_rebuilds(self):
        for rc in (0, 1, 5, 125):
            self.calls.clear()
            self.assertFalse(self.purge(gone=rc))
            self.assertEqual(self.calls, ["start"])      # the bootout may have worked
            self.assert_old_state()


if __name__ == "__main__":
    unittest.main()

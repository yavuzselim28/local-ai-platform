"""Recovery agent: when it backs up and tries, and what a trial may say about a backup."""
import contextlib
import json
import os
import sqlite3
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: no real backups)
import lib
from agents import recovery as rec
from agents.patch import PatchAgent
from agents.patch_base import Job

DAY = 86400


class RecoveryCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.state = {}
        self.use(BACKUP_DIR=self.folder, load_state=lambda n: self.state, save_state=lambda n, d: setattr(self, "state", d))
        self.job = Job(lib.Result(agent="recovery"))
        self.job.k8s_ready = lambda: True

    def use(self, **values):
        p = mock.patch.multiple(rec, **values)
        p.start()
        self.addCleanup(p.stop)

    def database(self, name="webui-2026-12-20_093000.db", users=1, chats=3, days_old=0.0):
        path = self.folder / name
        with contextlib.closing(sqlite3.connect(path)) as db:
            for table, rows in (("user", users), ("auth", users), ("chat", chats)):
                db.execute(f'create table "{table}" (id integer)')
                db.executemany(f'insert into "{table}" values (?)', [(n,) for n in range(rows)])
            db.commit()
        os.utime(path, (time.time() - days_old * DAY,) * 2)
        return path

    def checks(self):
        return [(c.area, c.level) for c in self.job.r.checks]


class TestSchedule(RecoveryCase):
    def test_backup_once_a_day(self):
        made = mock.Mock(return_value=Path("webui-new.db"))
        with mock.patch.object(rec.webui_db, "backup", made):
            rec.Recovery(self.job).backup()                     # none yet
            self.database(days_old=.5)
            rec.Recovery(self.job).backup()                     # e.g. the one before today's update
            self.assertEqual(made.call_count, 1)
            os.utime(self.folder / "webui-2026-12-20_093000.db", (time.time() - DAY,) * 2)
            rec.Recovery(self.job).backup()
            self.assertEqual((made.call_count, self.checks()), (2, [("Open WebUI", lib.OK)] * 2))
            self.job.dry_run = True
            rec.Recovery(self.job).backup()
            self.assertEqual(made.call_count, 2)

    def test_no_backup_is_said(self):
        with mock.patch.object(rec.webui_db, "backup", lambda: None):
            rec.Recovery(self.job).backup()
        self.job.k8s_ready = lambda: False
        rec.Recovery(self.job).backup()
        self.database(days_old=1)
        rec.Recovery(self.job).backup()                         # Docker is off today: no alarm yet
        self.assertEqual([level for _, level in self.checks()], [lib.FAIL, lib.WARN, lib.INFO])

    def test_trial_once_a_week_and_again_if_it_could_not_take_place(self):
        agent = rec.Recovery(self.job)
        for state, complete, runs, saved in (({}, True, 1, True), ({}, False, 1, False), ({"trial": time.time() - 3 * DAY}, True, 0, True),
                                             ({"trial": time.time() - 7 * DAY}, True, 1, True)):
            self.state = state
            with self.subTest(state=state, complete=complete), mock.patch.object(agent, "backup"), \
                    mock.patch.object(agent, "trials", return_value=complete) as trials:
                agent.update()
                self.assertEqual((trials.call_count, bool(self.state)), (runs, saved))

    def test_newest_by_name_and_only_automatic_ones(self):
        for name in ("webui-2026-12-08_2059.db", "webui-2026-12-25_115554.db", "webui-2026-12-26_0900-before-x.db", "webui-2026-12-25_115554-2.db"):
            (self.folder / name).touch()
        self.assertEqual(rec.newest("webui", ".db").name, "webui-2026-12-25_115554.db")
        self.assertIsNone(rec.newest("mempalace", ".tar.gz"))

    def test_a_crash_does_not_cost_the_report(self):
        a = PatchAgent("daily")
        with mock.patch.object(a, "updates"), mock.patch.object(a.recovery, "update", side_effect=KeyError("x")), mock.patch.object(a.scan, "update") as scan:
            self.assertEqual(a.run().level, lib.FAIL)
            scan.assert_called_once()


class TestTrials(RecoveryCase):
    def trial(self, kind, outcome):
        with mock.patch.object(rec, "TRIALS", ((kind, ".db", "Open WebUI", mock.Mock(side_effect=[outcome])),)):
            return rec.Recovery(self.job).trials()

    def test_bad_backup_is_an_error_a_missing_program_is_not(self):
        self.assertTrue(self.trial("webui", "never asked"))                     # no backup at all
        self.database()
        self.assertTrue(self.trial("webui", "fine"))
        self.assertTrue(self.trial("webui", ValueError("damaged")))
        self.assertFalse(self.trial("webui", rec.CannotTry("no Docker")))
        self.assertFalse(self.trial("webui", OSError("disk full")))
        self.assertEqual([level for _, level in self.checks()], [lib.FAIL, lib.OK, lib.FAIL, lib.WARN, lib.WARN])

    def webui(self, backup, answer=(0, '{"user": 1, "chat": 3}'), image=0, pull=0, start=0):
        self.commands = []

        def run(cmd, **k):
            self.commands.append(cmd)
            if cmd[1] == "run":
                self.volume = Path(cmd[cmd.index("-v") + 1].split(":")[0])
                self.assertEqual((self.volume / "webui.db").read_bytes(), backup.read_bytes())
            return {"image": (image, ""), "pull": (pull, "no network"), "run": (start, "id"), "exec": answer, "logs": (0, "Traceback\nno such table")}.get(cmd[1], (0, ""))
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(rec, run=run, _image_tag=lambda *a: "0.14.3", START_S=0):
            return rec.try_webui(backup, Path(d))

    def test_open_webui(self):
        backup = self.database()
        content = backup.read_bytes()
        self.assertIn("3 Chats", self.webui(backup))
        started = next(c for c in self.commands if c[1] == "run")
        self.assertEqual(started[started.index("--network") + 1], "none")       # it must not reach the models or the internet
        self.assertEqual(self.commands[-1][:3], ["docker", "rm", "-f"])
        self.assertEqual((backup.read_bytes(), sorted(p.name for p in self.folder.iterdir())), (content, [backup.name]))

    def test_open_webui_backup_that_does_not_work(self):
        backup = self.database()
        for answer in ((1, ""), (0, '{"user": 1, "chat": 2}')):
            with self.subTest(answer), self.assertRaises(ValueError):
                self.webui(backup, answer)
            self.assertEqual(self.commands[-1][:3], ["docker", "rm", "-f"])      # whatever happened, the container goes
        with self.assertRaises(ValueError):
            self.webui(self.database("webui-2026-12-21_093000.db", users=0), (0, '{"user": 0, "chat": 3}'))
        broken = self.folder / "webui-2026-12-22_093000.db"
        broken.write_bytes(b"x" * 4096)
        with self.assertRaises(ValueError):
            self.webui(broken)
        self.assertEqual(self.commands, [])

    def test_open_webui_cannot_be_tried(self):
        backup = self.database()
        for more in ({"image": 1, "pull": 1}, {"start": 125}):
            with self.subTest(more), self.assertRaises(rec.CannotTry):
                self.webui(backup, **more)
        self.assertIn("3 Chats", self.webui(backup, image=1))                   # loaded first
        with mock.patch.object(rec, "_image_tag", lambda *a: ""), self.assertRaises(rec.CannotTry), tempfile.TemporaryDirectory() as d:
            rec.try_webui(backup, Path(d))

    SERVER = """#!/usr/bin/env python3
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
args = sys.argv
assert "--read-only" in args
mode = Path(args[args.index("--palace") + 1], "chroma.sqlite3").read_text()
if mode == "crash": sys.exit("cannot open the palace")
class H(BaseHTTPRequestHandler):
    def send(self, data):
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(data).encode())
    def do_GET(self): self.send({"palace": {"sqlite_integrity": {"ok": mode != "damaged"}}})
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))        # answering earlier can break the connection
        self.send({"result": {"isError": mode == "search"}})
    def log_message(self, *a): pass
HTTPServer(("127.0.0.1", int(args[args.index("--port") + 1])), H).serve_forever()
"""

    def palace(self, mode, member="palace/chroma.sqlite3"):
        path = self.folder / "mempalace-2026-12-25_093000.tar.gz"
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "f").write_text(mode)
            with tarfile.open(path, "w:gz") as tar:
                tar.add(Path(d) / "f", arcname=".mempalace/" + member)
        return path

    def test_mempalace_with_a_real_process(self):
        program = self.folder / "mempalace"
        program.write_text(self.SERVER)
        program.chmod(0o755)
        started = []
        popen = rec.subprocess.Popen

        def start(cmd, *a, **k):
            proc = popen(cmd, *a, **k)
            if "serve" in cmd:                  # ending it starts helpers such as ps
                started.append(proc)
            return proc
        self.use(MEMPALACE_PY=self.folder / "python")
        with mock.patch.object(rec.subprocess, "Popen", side_effect=start):
            for mode, good in (("fine", True), ("crash", False), ("damaged", False), ("search", False)):
                with self.subTest(mode), tempfile.TemporaryDirectory() as d:
                    context = contextlib.nullcontext() if good else self.assertRaises(ValueError)
                    with context:
                        rec.try_mempalace(self.palace(mode), Path(d))
        self.assertEqual(len(started), 4)
        self.assertTrue(all(p.returncode is not None for p in started), "nothing may keep running")

    def test_archive_that_is_none(self):
        cut = self.folder / "mempalace-2026-12-24_093000.tar.gz"
        cut.write_bytes(self.palace("fine").read_bytes()[:60])
        for path in (cut, self.palace("x", member="config.json")):
            with self.subTest(path), tempfile.TemporaryDirectory() as d, self.assertRaises(ValueError):
                rec.try_mempalace(path, Path(d))

    def test_what_runs_in_the_container_is_valid(self):
        compile(rec.COUNT_PY, "count", "exec")
        self.assertEqual(rec.counts(self.database()), json.loads('{"user": 1, "chat": 3}'))


if __name__ == "__main__":
    unittest.main()

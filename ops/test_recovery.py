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
        self.use(BACKUP_DIR=self.folder, load_state=lambda n: self.state or {}, proven_backups=lambda: None if self.state is None else self.state.get("good", {}), save_state=lambda n, d: setattr(self, "state", d))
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


class TestPruning(RecoveryCase):
    def test_all_stay_if_the_proven_one_is_gone(self):
        for day in range(20, 25):
            self.database(f"webui-2026-12-{day}_093000.db")
        left = lambda: sorted(p.name[14:16] for p in self.folder.glob("webui-*.db"))  # noqa: E731
        with mock.patch.object(lib, "proven_backups", lambda: {"webui": "webui-2026-12-01_093000.db"}):
            lib.prune_backups(self.folder, "webui", ".db", 2)
        self.assertEqual(left(), ["20", "21", "22", "23", "24"])
        with mock.patch.object(lib, "proven_backups", lambda: {"webui": "webui-2026-12-21_093000.db"}):
            lib.prune_backups(self.folder, "webui", ".db", 2)
        self.assertEqual(left(), ["21", "23", "24"])


class TestSteps(unittest.TestCase):
    def test_the_step_inside_ends_first(self):
        now = lambda: lib.load_state("step").get("step")  # noqa: E731
        with lib.step("mlx"):
            with self.assertRaises(ValueError), lib.step("eval"):
                self.assertEqual(now(), "eval")
                raise ValueError
            self.assertEqual(now(), "mlx")
        self.assertIsNone(now())
        with mock.patch.object(lib, "save_state", side_effect=OSError("disk full")), lib.step("mlx"):
            pass


class TestDisplayStopsNothing(unittest.TestCase):
    def test_full_disk_at_the_start_of_a_run(self):
        with mock.patch.object(lib, "save_state", side_effect=OSError("disk full")):
            lib.set_step({})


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
        for name in ("webui-2026-12-08_2059.db", "webui-2026-12-25_115554.db", "webui-2026-12-26_0900-before-x.db", "webui-2026-12-25_115554-2.db", "webui-2026-12-25_115554-10.db"):
            (self.folder / name).touch()
        self.assertEqual(rec.newest("webui", ".db").name, "webui-2026-12-25_115554-10.db")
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
        self.assertFalse(self.trial("webui", "never asked"))                    # no backup at all: again tomorrow
        self.database()
        self.assertTrue(self.trial("webui", "fine"))
        self.assertEqual(self.state["good"], {"webui": "webui-2026-12-20_093000.db"})
        self.database("webui-2026-12-21_093000.db")
        self.assertFalse(self.trial("webui", ValueError("damaged")))            # again tomorrow
        self.assertEqual(self.state["good"], {"webui": "webui-2026-12-20_093000.db"})
        self.assertFalse(self.trial("webui", rec.CannotTry("no Docker")))
        self.assertFalse(self.trial("webui", OSError("disk full")))
        self.assertEqual([level for _, level in self.checks()], [lib.FAIL, lib.OK, lib.FAIL, lib.WARN, lib.WARN])

    def test_a_copy_that_stays_is_said(self):
        self.database()
        folders = []
        with mock.patch.object(rec, "TRIALS", (("webui", ".db", "Open WebUI", lambda source, d: folders.append(d) or "fine"),)):
            rec.Recovery(self.job).trials()
            self.assertFalse(folders[0].exists())
            with mock.patch.object(rec.shutil, "rmtree"), mock.patch.object(rec, "wait_until", lambda check, *a: check()):
                rec.Recovery(self.job).trials()
        self.addCleanup(folders[1].rmdir)
        self.assertEqual([level for _, level in self.checks()], [lib.OK, lib.OK, lib.WARN])
        self.assertIn(str(folders[1]), self.job.r.checks[-1].message)

    def test_unreadable_notes_are_only_replaced_by_complete_ones(self):
        self.database()
        self.state = None
        self.assertFalse(self.trial("webui", ValueError("damaged")))
        self.assertIsNone(self.state)
        with mock.patch.object(rec.Recovery, "backup"), mock.patch.object(rec, "TRIALS", (("webui", ".db", "Open WebUI", lambda *a: "fine"),)):
            rec.Recovery(self.job).update()
        self.assertEqual(self.state["good"], {"webui": "webui-2026-12-20_093000.db"})
        self.assertIn(lib.WARN, [level for _, level in self.checks()])

    def test_no_room_for_a_copy_does_not_stop_the_others(self):
        self.database()
        with mock.patch.object(rec, "TRIALS", (("webui", ".db", "Open WebUI", lambda *a: "fine"),) * 2), \
                mock.patch.object(rec.tempfile, "mkdtemp", side_effect=[OSError("disk full"), tempfile.mkdtemp()]):
            self.assertFalse(rec.Recovery(self.job).trials())
        self.assertEqual([level for _, level in self.checks()], [lib.WARN, lib.OK])
        self.assertIn("webui", self.state["good"])

    def test_damaged_notes_are_renewed_at_once(self):
        self.state = None
        with mock.patch.multiple(rec.Recovery, backup=mock.DEFAULT, trials=mock.DEFAULT) as m, mock.patch.object(rec, "load_state", return_value={"trial": rec.time.time()}):
            rec.Recovery(self.job).update()
            m["trials"].assert_called_once()

    def test_damaged_notes_stay_while_a_kind_cannot_be_tried(self):
        """Otherwise the new notes would say that there is no proven backup of it, and pruning would start again."""
        self.database()
        (self.folder / "mempalace-2026-12-01_093000.tar.gz").write_text("x")
        self.state = None
        trials = (("webui", ".db", "Open WebUI", lambda *a: "fine"), ("mempalace", ".tar.gz", "MemPalace", lambda *a: self.fail("not installed")))
        with mock.patch.multiple(rec, TRIALS=trials, MEMPALACE_PY=self.folder / "missing"), mock.patch.object(rec.Recovery, "backup"):
            rec.Recovery(self.job).update()
            self.assertIsNone(self.state)
            self.state = {}                                     # readable notes: the others count
            rec.Recovery(self.job).update()
        self.assertIn("webui", self.state["good"])

    def test_only_a_refusal_proves_the_password(self):
        self.assertIsNone(rec.post_status(f"http://127.0.0.1:{rec.free_port()}/mcp", {}))        # nobody there is no refusal

    def webui(self, backup, answer=(0, '{"user": 1, "chat": 3}'), image=0, pull=0, start=0, running="true false", left=""):
        self.commands = []

        def run(cmd, **k):
            self.commands.append(cmd)
            if cmd[1] == "run":
                self.volume = Path(cmd[cmd.index("-v") + 1].split(":")[0])
                self.assertEqual((self.volume / "webui.db").read_bytes(), backup.read_bytes())
            if cmd[:3] == ["docker", "image", "rm"]:
                return 0, ""
            return {"inspect": (0, running), "ps": (0, left), "image": (image, ""), "pull": (pull, "no network"), "run": (start, "id"), "exec": answer, "logs": (0, "Traceback\nno such table")}.get(cmd[1], (0, ""))
        with tempfile.TemporaryDirectory() as d, mock.patch.multiple(rec, run=run, _image_tag=lambda *a: "0.14.3", START_S=0):
            return rec.try_webui(backup, Path(d))

    def test_open_webui(self):
        backup = self.database()
        content = backup.read_bytes()
        self.assertIn("3 Chats", self.webui(backup))
        started = next(c for c in self.commands if c[1] == "run")
        self.assertEqual(started[started.index("--network") + 1], "none")       # it must not reach the models or the internet
        self.assertIn(["docker", "rm", "-f", started[started.index("--name") + 1]], self.commands)
        self.assertNotIn("--rm", started)                                       # its log would be gone with it
        self.assertEqual((backup.read_bytes(), sorted(p.name for p in self.folder.iterdir())), (content, [backup.name]))

    def test_open_webui_backup_that_does_not_work(self):
        backup = self.database()
        for answer in ((1, ""), (0, '{"user": 1, "chat": 2}')):
            with self.subTest(answer), self.assertRaises(ValueError):
                self.webui(backup, answer, running="false false")
            self.assertIn(["docker", "rm", "-f"], [c[:3] for c in self.commands])      # whatever happened, the container goes
        with self.assertRaisesRegex(ValueError, "no such table"):
            self.webui(backup, (1, ""), running="false false")                       # ended by itself: its log says why
        with self.assertRaises(ValueError):
            self.webui(self.database("webui-2026-12-21_093000.db", users=0), (0, '{"user": 0, "chat": 3}'))
        broken = self.folder / "webui-2026-12-22_093000.db"
        broken.write_bytes(b"x" * 4096)
        with self.assertRaises(ValueError):
            self.webui(broken)
        self.assertEqual(self.commands, [])

    def test_open_webui_cannot_be_tried(self):
        backup = self.database()
        for state in ("true false", "false true", "Cannot connect to the Docker daemon"):       # no proof against the backup
            with self.subTest(state), self.assertRaises(rec.CannotTry):
                self.webui(backup, (1, ""), running=state)
        for more in ({"image": 1, "pull": 1}, {"start": 125}):
            with self.subTest(more), self.assertRaises(rec.CannotTry):
                self.webui(backup, **more)
            if "start" in more:
                self.assertIn(["docker", "rm", "-f"], [c[:3] for c in self.commands])  # it can exist although docker gave up
        self.assertIn("3 Chats", self.webui(backup, image=1))                   # loaded first, and only then removed again
        self.assertEqual(self.commands[-1][:3], ["docker", "image", "rm"])
        self.webui(backup)
        self.assertNotIn(["docker", "image", "rm"], [c[:3] for c in self.commands])
        with mock.patch.object(rec, "wait_until", lambda check, *a: check()):
            for answer in ((0, '{"user": 1, "chat": 3}'), (0, '{"user": 1, "chat": 2}')):
                with self.subTest(answer), self.assertRaisesRegex((rec.CannotTry, ValueError), "ai-recovery-.*ließ sich nicht entfernen"):
                    self.webui(backup, answer, left="abc")
        with mock.patch.object(rec, "_image_tag", lambda *a: ""), self.assertRaises(rec.CannotTry), tempfile.TemporaryDirectory() as d:
            rec.try_webui(backup, Path(d))

    SERVER = """#!/usr/bin/env python3
import json, os, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
args = sys.argv
assert "--read-only" in args
mode = Path(args[args.index("--palace") + 1], "chroma.sqlite3").read_text()
if mode == "crash": sys.exit("cannot open the palace")
class H(BaseHTTPRequestHandler):
    def send(self, data):
        self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(data).encode())
    def allowed(self):
        if self.headers["Authorization"] == "Bearer " + os.environ["MEMPALACE_MCP_HTTP_TOKEN"] or mode == "open" or self.path == "/healthz": return True
        self.send_response(401); self.end_headers()
    def do_GET(self): self.allowed() and self.send({"palace": {"sqlite_integrity": {"ok": mode != "damaged"}}})
    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))        # answering earlier can break the connection
        self.allowed() and self.send({"result": {"isError": mode == "search"}})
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
        popen, rec_end = rec.subprocess.Popen, rec.end_group

        def start(cmd, *a, **k):
            proc = popen(cmd, *a, **k)
            if "serve" in cmd:                  # ending it starts helpers such as ps
                started.append(proc)
            return proc
        self.use(MEMPALACE_PY=self.folder / "python")
        with mock.patch.object(rec.subprocess, "Popen", side_effect=start):
            for mode, good in (("fine", True), ("crash", False), ("damaged", False), ("search", False), ("open", None)):
                with self.subTest(mode), tempfile.TemporaryDirectory() as d:
                    context = contextlib.nullcontext() if good else self.assertRaises(rec.CannotTry if good is None else ValueError)
                    with context:
                        rec.try_mempalace(self.palace(mode), Path(d))
            with tempfile.TemporaryDirectory() as d, mock.patch.object(rec, "end_group", lambda *a: rec_end(*a) and False), \
                    self.assertRaisesRegex(ValueError, "(?s)Integrität.*ließ sich nicht beenden"):        # both are said
                rec.try_mempalace(self.palace("damaged"), Path(d))
        self.assertEqual(len(started), 6)
        self.assertTrue(all(p.returncode is not None for p in started), "nothing may keep running")

    def test_archive_that_is_none(self):
        self.use(MEMPALACE_PY=self.folder / "python")         # not the installed one: there is none on GitHub
        (self.folder / "mempalace").write_text(self.SERVER)
        (self.folder / "mempalace").chmod(0o755)
        cut = self.folder / "mempalace-2026-12-24_093000.tar.gz"
        cut.write_bytes(self.palace("fine").read_bytes()[:60])
        damaged = self.folder / "mempalace-2026-12-23_093000.tar.gz"
        data = bytearray(self.palace("fine" * 5000).read_bytes())
        data[-8:-4] = b"0000"                                       # the checksum of gzip
        damaged.write_bytes(data)
        for path in (cut, damaged, self.palace("x", member="config.json")):
            with self.subTest(path), tempfile.TemporaryDirectory() as d, self.assertRaises(ValueError):
                rec.try_mempalace(path, Path(d))

    def test_what_runs_in_the_container_is_valid(self):
        compile(rec.COUNT_PY, "count", "exec")
        self.assertEqual(rec.counts(self.database()), json.loads('{"user": 1, "chat": 3}'))


if __name__ == "__main__":
    unittest.main()

"""Tests for backup and restore of the Open WebUI database, with a simulated cluster."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import lib


class FakeCluster:
    """kubectl for webui_db.restore(): keeps replicas, annotations and helper pods.
    fail: {part of the command: (rc, output)}, refused; hidden: parts that report an error although they were applied."""
    def __init__(self, replicas=1, pause=None, fail=(), hidden=(), on=None):
        self.notes = {"other": "x"} | ({} if pause is None else {SKIP: pause})
        self.replicas, self.fail, self.hidden, self.on = replicas, dict(fail), hidden, on or {}
        self.calls, self.pods, self.image = [], {"someone-elses": ""}, "img:1"
        self.touched = 0
        self.marks, self.answer, self.result = {"deployment.kubernetes.io/revision": "7"}, "restored", ""

    @property
    def pause(self):
        return self.notes.get(SKIP)

    def __call__(self, cmd, **kw):
        line = " ".join(cmd)
        self.calls.append(line)
        self.refused = 0
        for part, rc in self.fail.items():
            if part in line:
                return rc if isinstance(rc, tuple) else (rc, "refused")
        out = self.apply(cmd, line)
        for part, change in self.on.items():
            if part in line:
                change(self)
        return (124, "Timeout") if any(p in line for p in self.hidden) else (self.refused, out)

    def version(self):
        """Changes with every change of the application, like resourceVersion."""
        return str(self.touched) + json.dumps(self.notes, sort_keys=True)

    def json_patch(self, cmd):
        """All steps or none, like the API server."""
        app = cmd[cmd.index("patch") + 1] == "application"
        notes, replicas = dict(self.notes if app else self.marks), self.replicas
        for op in json.loads(cmd[-1]):
            key = op["path"].removeprefix("/metadata/annotations/").replace("~1", "/")
            now = replicas if key == "/spec/replicas" else notes.get(key)
            if (op["op"] == "test" and now != op["value"]) or (op["op"] in ("remove", "replace") and now is None):
                self.refused = 1
                return "the server rejected our request due to an error in our request"
            if key == "/spec/replicas":
                replicas = op.get("value")
            elif op["op"] == "remove":
                del notes[key]
            else:
                notes[key] = op["value"]
        self.replicas = replicas
        if app:
            self.notes = notes
            self.touched += 1       # never the same version again, even if everything looks as before
        else:
            self.marks = notes
        return ""

    def apply(self, cmd, line):
        if "get application" in line:
            return json.dumps({"metadata": {"annotations": self.notes, "resourceVersion": self.version()}})
        if "get deployment" in line:
            return json.dumps({"metadata": {"annotations": self.marks}, "spec": {
                "replicas": self.replicas, "template": {"spec": {"containers": [{"image": self.image}]}}}})
        if "get pod -l local-ai-platform/restore" in line:
            return "\n".join(f"pod/{p}" for p in self.pods if p != "someone-elses")
        if "get pod" in line:
            return "pod/open-webui-1" if self.replicas else ""
        if " patch " in line:
            return self.json_patch(cmd)
        elif "annotate" in line:
            wanted = [arg.split("=", 1)[1] for arg in cmd if arg.startswith("--resource-version=")]
            if wanted and wanted[0] != self.version():      # refused as a whole, wherever the option stands
                self.refused = 1
                return "the object has been modified; please apply your changes to the latest version"
            self.touched += 1
            for arg in cmd[cmd.index("--overwrite") + 1:]:
                if arg.startswith("--resource-version="):
                    continue
                if arg.endswith("-"):
                    self.notes.pop(arg[:-1], None)
                else:
                    self.notes.__setitem__(*arg.split("=", 1))
        elif " run " in line:
            self.pods[cmd[cmd.index("run") + 1]] = next(a for a in cmd if a.startswith("--labels=")).removeprefix("--labels=")
        elif "delete pod" in line:
            self.pods = {p: label for p, label in self.pods.items() if label != cmd[cmd.index("-l") + 1]}
        elif "python3 -c" in line:
            return self.answer
        elif " cat " in line:
            return self.result
        return ""

    @property
    def changes(self):
        return [c for c in self.calls if " get " not in c]


SKIP = "argocd.argoproj.io/skip-reconcile"
# parts of the commands that stop Open WebUI, start it again and take the pause back
STOP, START, UNPAUSE = '"value": 0}, {"op": "add"', '"value": 0}, {"op": "replace"', "patch application"


class TestRestoreLeavesNoTraces(unittest.TestCase):
    """restore() takes back its own changes and nothing else."""
    def setUp(self):
        import sqlite3
        from agents import webui_db
        self.db = webui_db
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "webui.db"
        with contextlib.closing(sqlite3.connect(self.path)) as c:
            for table in ("user", "auth", "chat"):
                c.execute(f"create table {table}(x)")
        self.refreshed = []
        for obj, name, fake in ((webui_db, "argo_refresh", self.refreshed.append), (webui_db.time, "sleep", lambda s: None),
                                (webui_db, "_wait", lambda check, *a: check()), (webui_db, "run", None)):
            self.addCleanup(setattr, obj, name, getattr(obj, name))
            setattr(obj, name, fake)

    def restore(self, version="", **kw):
        self.cluster = self.db.run = FakeCluster(**kw)
        return self.db.restore(self.path, version)

    def test_normal_restore(self):
        self.assertEqual(self.restore(), (True, "webui.db"))
        self.assertEqual((self.cluster.replicas, self.cluster.pause, self.cluster.pods), (1, None, {"someone-elses": ""}))
        self.assertEqual(list(self.cluster.marks), ["deployment.kubernetes.io/revision"])
        self.assertEqual((self.refreshed, self.cluster.notes), (["open-webui"], {"other": "x"}))

    def test_refused_steps_are_not_taken_back(self):
        """Only what we changed: nothing was scaled or created, so there is nothing to undo."""
        self.assertFalse(self.restore(fail={STOP: 1})[0])
        self.assertEqual([c for c in self.cluster.calls if START in c], [])
        self.restore(fail={" run ": (1, 'Error from server (AlreadyExists): pods "x" already exists')})
        self.assertEqual(self.cluster.pods, {"someone-elses": ""})

    def test_helper_pod_is_only_ever_deleted_by_the_mark_of_this_run(self):
        """Also if "run" timed out and nobody can tell whose pod has that name."""
        for how in ({"hidden": (" run ",)}, {"fail": {" run ": 124}}, {}):
            self.restore(**how)
            delete = [c for c in self.cluster.calls if "delete pod" in c]
            self.assertRegex(delete[0], r"delete pod -l local-ai-platform/restore=[0-9a-f]{32}$")
            self.assertEqual(self.cluster.pods, {"someone-elses": ""})

    def test_stop_by_somebody_else_stays(self):
        """Both set replicas to 0; ours was refused, so starting again is not up to us."""
        def stopped(c):
            c.replicas = 0 if c.pause else c.replicas       # after our second look, just before our own stop
        ok, why = self.restore(on={"get pod -l local-ai-platform/restore": stopped})
        self.assertEqual((ok, self.cluster.replicas, self.cluster.pause), (False, 0, None))
        self.assertIn("ließ sich nicht stoppen", why)
        self.assertNotIn("Aufräumen", why)

    def test_unknown_outcome_leaves_everything_stopped(self):
        """The exchange may be half done or still running: neither start Open WebUI nor end the helper pod."""
        for rc in ((124, "Timeout"), (1, "error: connection reset"), (0, "")):
            with self.subTest(rc):
                ok, why = self.restore(fail={"python3 -c": rc})
                self.assertEqual((ok, self.cluster.replicas, self.cluster.pause, len(self.cluster.pods)), (False, 0, "true", 2))
                self.assertIn("unklar", why)
                self.assertFalse([c for c in self.cluster.calls if "rm -f" in c])

    def test_open_case_is_never_restored_over(self):
        self.restore(fail={"python3 -c": (124, "Timeout")})
        self.cluster.fail, before = {}, (dict(self.cluster.pods), dict(self.cluster.marks), dict(self.cluster.notes))
        for solved in (lambda: None, lambda: self.cluster.marks.pop(self.db.STOPPED_BY)):       # second: helper pod still there
            solved()
            before[1].update(self.cluster.marks) if self.db.STOPPED_BY in self.cluster.marks else before[1].pop(self.db.STOPPED_BY)
            self.cluster.calls.clear()
            ok, why = self.db.restore(self.path)
            self.assertFalse(ok)
            self.assertIn("nicht abgeschlossen", why)
            self.assertEqual(self.cluster.changes, [])
            self.assertEqual((self.cluster.pods, self.cluster.marks, self.cluster.notes), before)
        self.assertFalse(self.restore(fail={"get pod -l": 1})[0])
        self.assertEqual(self.cluster.changes, [])

    def test_what_another_restore_left_behind_is_seen_under_the_lock(self):
        """It ran between the first look and our pause; its helper pod could not be deleted and may still be writing."""
        def left(c):
            c.pods["webui-db-restore-old"] = "local-ai-platform/restore=old"
        self.assertEqual(self.restore(on={"get pod -l local-ai-platform/restore": left}), (False, self.db.BUSY))
        self.assertEqual([c for c in self.cluster.calls if STOP in c or " run " in c], [])
        self.assertEqual((self.cluster.replicas, self.cluster.pause, len(self.cluster.pods)), (1, None, 2))

        def scaled(c):
            c.replicas = 2
        self.assertTrue(self.restore(on={"annotate": scaled})[0])
        self.assertEqual(self.cluster.replicas, 2)          # the number under the lock counts, not the one before

    def test_second_restore_changes_nothing_while_one_is_running(self):
        """Wherever the first one is: the second neither ends its pause nor starts Open WebUI, and the first one succeeds."""
        for part in (f"{SKIP}=true", STOP, " run ", "python3 -c"):
            for pause in (None, "true"):
                with self.subTest(part, pause=pause):
                    seen = []

                    def second(c, seen=seen):
                        c.on, before = {}, (c.replicas, dict(c.notes), dict(c.marks), dict(c.pods))
                        seen.append(self.db.restore(self.path)[0])
                        self.assertEqual((c.replicas, c.notes, c.marks, c.pods), before)
                    self.assertTrue(self.restore(pause=pause, on={part: second})[0])
                    self.assertEqual(seen, [False])
                    self.assertEqual((self.cluster.replicas, self.cluster.pause), (1, pause))

    def test_pause_that_nobody_could_confirm_is_taken_back(self):
        """Applied, answer lost, and the API server does not answer for a while: ArgoCD must not stay paused unnoticed."""
        def outage(c):
            c.fail = {"get application": 1}
        self.db.time.sleep = lambda s: self.cluster.fail.clear()        # back before the second try
        ok, why = self.restore(hidden=(f"{SKIP}=true",), on={f"{SKIP}=true": outage})
        self.assertEqual((ok, self.cluster.notes, self.cluster.replicas), (False, {"other": "x"}, 1))
        self.db.time.sleep = lambda s: None                             # stays away: at least the report says so
        ok, why = self.restore(hidden=(f"{SKIP}=true",), on={f"{SKIP}=true": outage})
        self.assertFalse(ok)
        self.assertIn("ArgoCD weiterhin pausiert", why)

    def test_own_pause_is_recognized_when_its_answer_was_a_conflict(self):
        """kubectl repeats a request whose answer got lost; the second one then conflicts with the first."""
        cluster = self.cluster = self.db.run = FakeCluster()
        inner, first = cluster.apply, [True]

        def twice(cmd, line):
            out = inner(cmd, line)
            if f"{SKIP}=true" in line and first:
                first.clear()
                cluster.refused = 1
                return "the object has been modified; please apply your changes to the latest version"
            return out
        cluster.apply = twice
        self.assertTrue(self.db.restore(self.path)[0])
        self.assertEqual((cluster.notes, cluster.replicas), ({"other": "x"}, 1))

    def test_only_one_of_two_restores_gets_the_pause(self):
        """Both have seen an idle cluster; the other one writes its pause first."""
        def other(c):
            c.on = {}
            c.notes.update({SKIP: "true", self.db.OWNER: "other"})
        ok, why = self.restore(on={"get pod -l": other})
        self.assertFalse(ok)
        self.assertIn("anderes Rückspielen", why)
        self.assertEqual((self.cluster.notes[self.db.OWNER], self.cluster.pause, self.cluster.replicas), ("other", "true", 1))

    def test_status_written_by_argocd_does_not_stop_the_restore(self):
        def status(c):
            c.touched += 1
            if c.touched > 2:
                c.on = {}
        self.assertTrue(self.restore(on={"get application": status})[0])

    def test_lost_answer_is_read_from_the_pod(self):
        for result, ok, replicas in (("restored", True, 1), (self.db.UNTOUCHED + ": x", False, 1), (self.db.INCOMPLETE + ": x", False, 0)):
            with self.subTest(result):
                def broken(c, result=result):
                    c.result = result
                self.assertEqual(self.restore(hidden=("python3 -c",), on={"python3 -c": broken})[0], ok)
                self.assertEqual((self.cluster.replicas, self.cluster.pods), (replicas, {"someone-elses": ""}))

    def test_interrupted_program_does_not_start_open_webui(self):
        def interrupt(c):
            raise KeyboardInterrupt
        for part, state in (("python3 -c", (0, "true")), (" cp ", (1, None))):    # before the exchange everything goes back
            with self.subTest(part), self.assertRaises(KeyboardInterrupt):
                self.restore(on={part: interrupt})
            self.assertEqual((self.cluster.replicas, self.cluster.pause), state)

    def test_steps_applied_despite_an_error_are_taken_back(self):
        for part in (f"{SKIP}=true", STOP, " run "):
            with self.subTest(part):
                self.assertFalse(self.restore(hidden=(part,))[0])
                self.assertEqual((self.cluster.replicas, self.cluster.notes, self.cluster.pods),
                                 (1, {"other": "x"}, {"someone-elses": ""}))

    def test_pause_of_somebody_else_stays(self):
        def foreign(c):
            c.notes[SKIP] = "true"
        self.cluster = self.db.run = FakeCluster(fail={f"{SKIP}=true": 124})
        inner = self.cluster.apply
        self.cluster.apply = lambda cmd, line: (foreign(self.cluster) if len(self.cluster.calls) > 3 else None, inner(cmd, line))[1]
        self.assertFalse(self.db.restore(self.path)[0])
        self.assertEqual(self.cluster.pause, "true")

    def test_changes_of_somebody_else_meanwhile_stay(self):
        def taken_over(c):
            c.notes["local-ai-platform/paused-by"], c.replicas = "somebody", 2
        self.assertTrue(self.restore(on={"python3 -c": taken_over})[0])
        self.assertEqual((self.cluster.pause, self.cluster.replicas), ("true", 2))

    def test_incomplete_live_database_stays_stopped(self):
        """Open WebUI must not start on it, and ArgoCD would start it."""
        ok, why = self.restore(fail={"python3 -c": (1, self.db.INCOMPLETE + ": no space" + "x" * 300 + "\nexit code 1")})
        self.assertFalse(ok)
        self.assertEqual((self.cluster.replicas, self.cluster.pause, self.cluster.pods), (0, "true", {"someone-elses": ""}))
        self.assertIn("webui.db.failed", why)

    def test_partial_copies_do_not_stay_on_the_volume(self):
        for part, rc in ((" cp ", 1), (" cp ", 124), ("python3 -c", (1, self.db.UNTOUCHED + ": disk full"))):
            with self.subTest(part, rc=rc):
                ok, why = self.restore(fail={part: rc})
                self.assertEqual((ok, self.cluster.replicas), (False, 1))
                self.assertTrue(any("rm -f" in c and "webui.db.restore" in c for c in self.cluster.calls))
                self.assertNotIn("Teilkopien", why)
                self.assertIn("Teilkopien", self.restore(fail={part: rc, "rm -f": 1})[1])

    def test_did_the_new_version_start(self):
        failed_pull = {"reason": "Failed", "message": 'Failed to pull image "x/open-webui:0.14.3": not found',
                       "involvedObject": {"name": "open-webui-1"}}
        events, age = [failed_pull], [5]

        def pods(*states):
            born = (datetime.now(timezone.utc) - timedelta(minutes=age[0])).strftime("%Y-%m-%dT%H:%M:%SZ")
            sets = [{"metadata": {"creationTimestamp": born}, "spec": {"template": {"spec": {"containers": [
                {"name": "open-webui", "image": "x/open-webui:v0.14.3"}]}}}}]
            items = [{"spec": {"containers": [{"name": "sidecar", "image": "x/proxy:1"}, {"name": "open-webui", "image": f"x/open-webui:{tag}"}]},
                      "status": {"containerStatuses": [{"name": "sidecar", "containerID": "containerd://9"}, *([{"name": "open-webui"} | s] if s else [])]}}
                     for tag, s in states]
            self.db.run = lambda cmd, **k: (0, json.dumps({"items": events if "events" in cmd else sets if "replicaset" in cmd else items}))
            return self.db.started("0.14.3")
        no_image = {"restartCount": 0, "state": {"waiting": {"reason": "ImagePullBackOff"}}}
        self.assertTrue(pods(("v0.14.3", {"containerID": "containerd://1"})))
        self.assertTrue(pods(("0.14.3", {"restartCount": 2})))
        self.assertIs(pods(("0.14.3", no_image)), False)          # the sidecar runs, that proves nothing
        age[0] = 90                                               # the events of its first pod are gone, it may have run
        self.assertIsNone(pods(("0.14.3", no_image)))
        age[0], events[:] = 5, []                                 # no events at all prove nothing
        self.assertIsNone(pods(("0.14.3", no_image)))
        events[:] = [failed_pull]
        self.assertIsNone(pods(("0.14.3", None)))                 # maybe a replacement of a pod that ran
        self.assertIsNone(pods(("0.14.3", {"state": {"waiting": {"reason": "ContainerCreating"}}})))
        for image, result in (("x/open-webui:v0.14.3", None), ("x/open-webui:0.14.3@sha256:1", None), ("x/open-webui:0.14.0", False),
                              ("x/open-webui:0.14.30", False)):
            events[:] = [failed_pull, {"reason": "Pulled", "message": f'Container image "{image}" already present on machine', "involvedObject": {"name": "open-webui-1"}}]
            self.assertIs(pods(("0.14.3", no_image)), result, image)
        events[:] = [failed_pull, {"reason": "Pulled", "message": 'pulled image "x/other:0.14.3"', "involvedObject": {"name": "searxng-1"}}]
        self.assertIs(pods(("0.14.3", no_image)), False)
        self.assertIsNone(pods(("0.14.0", {"containerID": "containerd://1"})))
        self.assertIsNone(pods())
        self.db.run = lambda *a, **k: (124, "Timeout")
        self.assertIsNone(self.db.started("0.14.3"))

    def test_version_changed_between_check_and_pause(self):
        def new_image(c):
            c.image = "img:2"
        ok, why = self.restore(version="1", on={f"{SKIP}=true": new_image})
        self.assertFalse(ok)
        self.assertIn("inzwischen auf 2", why)
        self.assertEqual([c for c in self.cluster.changes if "-n argocd" not in c], [])       # only the pause and its end
        self.assertIsNone(self.cluster.pause)
        ok, why = self.restore(version="1", on={'"op": "add"': new_image})              # while waiting for the pods to end
        self.assertEqual((ok, "inzwischen auf 2" in why, self.cluster.replicas, self.cluster.pause), (False, True, 1, None))
        self.assertFalse([c for c in self.cluster.changes if " run " in c])              # no helper pod, the file is untouched
        self.assertFalse(self.restore(version="0.9")[0])     # never was on the expected version
        self.assertTrue(self.restore(version="1")[0])

    def test_rollout_number(self):
        self.db.run = FakeCluster()
        self.assertEqual(self.db.rollout(), "7")
        self.db.run = FakeCluster(fail={"get deployment": 1})
        self.assertEqual(self.db.rollout(), "")

    def test_refused_pause_changes_nothing_else(self):
        ok, why = self.restore(fail={f"{SKIP}=true": 1})
        self.assertFalse(ok)
        self.assertEqual([c for c in self.cluster.changes if not c.endswith("=true")], [])
        self.assertEqual(self.refreshed, [])

    def test_foreign_state_is_kept(self):
        self.assertTrue(self.restore(replicas=0, pause="true")[0])
        self.assertEqual((self.cluster.replicas, self.cluster.pause), (0, "true"))
        self.restore(replicas=3, pause="false")
        self.assertEqual((self.cluster.replicas, self.cluster.pause), (3, "false"))

    def test_unreadable_state_changes_nothing(self):
        for part in ("get application", "get deployment"):
            self.assertFalse(self.restore(fail={part: 1})[0])
            self.assertEqual(self.cluster.changes, [])

    def test_failed_swap_still_cleans_up(self):
        for part in (" run ", "wait --for", " cp ", STOP):
            with self.subTest(part=part):
                self.assertFalse(self.restore(fail={part: 1})[0])
                self.assertEqual((self.cluster.replicas, self.cluster.pause, self.cluster.pods), (1, None, {"someone-elses": ""}))

    def test_failed_cleanup_is_reported(self):
        for part, word in ((START, "gestoppt"), (UNPAUSE, "ArgoCD weiterhin pausiert"), ("delete pod", "Hilfs-Pod")):
            with self.subTest(part=part):
                ok, why = self.restore(fail={part: 1})
                self.assertFalse(ok)
                self.assertIn("ist eingespielt", why)
                self.assertIn(word, why)
        self.assertIsNone(self.cluster.pause)              # the other steps ran nevertheless


class TestMigrated(unittest.TestCase):
    """Only a proven "same structure" may prevent a restore."""
    def test_answers(self):
        from agents import webui_db as db
        with tempfile.TemporaryDirectory() as d:
            good, old = Path(d) / "good.db", Path(d) / "old.db"
            for path, sql in ((good, "create table alembic_version(version_num); insert into alembic_version values ('a1')"), (old, "create table x(y)")):
                with contextlib.closing(sqlite3.connect(path)) as c:
                    c.executescript(sql)
            with contextlib.closing(sqlite3.connect(good)) as c:
                layout = json.dumps([list(r) for r in c.execute(db.LAYOUT)])
            ok = lambda version, layout=layout: (0, f'["ok", {version}, {layout}]')  # noqa: E731
            for backup, pod, answer, want in ((good, "p", ok('["a1"]'), False), (good, "p", ok('["b2"]'), True),
                                              (good, "p", ok('["a1"]', '[["table", "half", "create table half(x)"]]'), True),      # stopped halfway
                                              (good, "p", (0, f'["row missing", ["a1"], {layout}]'), None), (good, "p", ok("[]"), None),
                                              (good, "p", (1, "Error"), None), (good, "p", (0, "warning"), None), (good, "?", ok('["a1"]'), None),
                                              (old, "p", ok('["a1"]'), None), (Path(d) / "none.db", "p", ok('["a1"]'), None)):
                with self.subTest(backup=backup.name, pod=pod, answer=answer), \
                        mock.patch.multiple(db, run=lambda *a, answer=answer, **k: answer, _pods=lambda pod=pod: [pod]):
                    self.assertIs(db.migrated(backup), want)
            self.assertFalse((Path(d) / "none.db").exists())


class TestWebuiDb(unittest.TestCase):
    """The scripts that run inside the pod, here against a local folder; kubectl is faked."""
    def setUp(self):
        import sqlite3
        from agents import webui_db
        self.db, self.sqlite3 = webui_db, sqlite3
        self.tmp = tempfile.TemporaryDirectory()
        self.data = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def script(self, text, *argv):
        self.addCleanup(setattr, sys, "argv", sys.argv)
        sys.argv = ["-c", *argv]
        exec(compile(text.replace(self.db.DATA, str(self.data)).replace("/tmp/webui-backup.db", str(self.data / "copy.db"))
                     .replace(self.db.RESULT, str(self.data / "result")), "pod", "exec"), {})

    def exchange(self, sha=None):
        """What RESTORE_PY says; the same has to be in the file for a lost connection."""
        with contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as e:
            self.script(self.db.RESTORE_PY, sha or self.sha("webui.db.restore"))
        said = out.getvalue().rstrip("\n")
        self.assertEqual(((self.data / "result").read_text(), bool(e.exception.code)), (said, said != self.db.DONE))
        (self.data / "result").unlink()
        return said

    def rows(self, name):
        with contextlib.closing(self.sqlite3.connect(self.data / name)) as c:
            return [r[0] for r in c.execute("select x from t")]

    def live(self):
        c = self.sqlite3.connect(self.data / "webui.db")
        c.execute("pragma journal_mode=wal")
        c.execute("pragma wal_autocheckpoint=0")
        for table in ("t", "user", "auth", "chat"):
            c.execute(f"create table if not exists {table}(x)")
        return c

    def test_backup_contains_writes_still_in_the_wal(self):
        with contextlib.closing(self.live()) as c:
            c.execute("insert into t values ('new chat')")
            c.commit()
            self.script(self.db.BACKUP_PY)
            self.assertEqual(self.rows("copy.db"), ["new chat"])
            self.assertTrue(self.db.intact(self.data / "copy.db"))

    def test_old_journal_is_never_applied_to_the_restored_file(self):
        """Damaged database with a leftover rollback journal: SQLite would play it into whatever file has that name."""
        with contextlib.closing(self.live()) as c:
            c.execute("insert into t values ('good')")
            c.commit()
        self.script(self.db.BACKUP_PY)
        (self.data / "copy.db").rename(self.data / "webui.db.restore")
        (self.data / "webui.db").write_bytes(b"damaged" * 1000)
        (self.data / "webui.db-journal").write_bytes(bytes(600))
        self.assertEqual(self.exchange(), self.db.DONE)
        self.assertFalse((self.data / "webui.db-journal").exists())
        self.assertEqual((self.data / "webui.db.failed-journal").read_bytes(), bytes(600))
        self.assertEqual(self.rows("webui.db"), ["good"])

    def test_restore_replaces_and_keeps_the_failed_one(self):
        with contextlib.closing(self.live()) as c:
            c.execute("insert into t values ('good')")
            c.commit()
        self.script(self.db.BACKUP_PY)
        (self.data / "copy.db").rename(self.data / "webui.db.restore")
        with contextlib.closing(self.live()) as c:
            c.execute("update t set x = 'migrated'")
            c.commit()
        self.assertEqual(self.exchange(), "restored")
        self.assertEqual((self.rows("webui.db"), self.rows("webui.db.failed")), (["good"], ["migrated"]))

    def prepared(self):
        """A migrated live database with its newest write still in the log, and a good backup next to it."""
        self.live().close()
        self.script(self.db.BACKUP_PY)
        (self.data / "copy.db").rename(self.data / "webui.db.restore")
        c = self.live()
        c.execute("insert into t values ('newest')")
        c.commit()
        return c

    def restored_fails(self):
        said = self.exchange()
        self.assertIn(self.db._outcome(said), (self.db.UNTOUCHED, self.db.INCOMPLETE))
        return said

    def test_restored_file_belongs_to_whom_the_live_one_did(self):
        """kubectl cp keeps the user id of the Mac; Open WebUI could not write to its database then."""
        self.prepared().close()
        (self.data / "webui.db").chmod(0o640)
        (self.data / "webui.db.restore").chmod(0o444)
        owners = []
        self.addCleanup(setattr, os, "chown", os.chown)
        os.chown = lambda path, uid, gid: owners.append((Path(path).name, uid, gid))
        st = (self.data / "webui.db").stat()
        self.exchange()
        self.assertEqual(owners, [("webui.db.restore", st.st_uid, st.st_gid)])
        self.assertEqual((self.data / "webui.db").stat().st_mode & 0o777, 0o640)

    def test_failed_last_step_keeps_the_live_database(self):
        self.prepared().close()
        real = os.replace
        self.addCleanup(setattr, os, "replace", real)

        def broken(a, b):
            if str(b).endswith("webui.db"):
                raise OSError("no")
            real(a, b)
        os.replace = broken
        self.restored_fails()
        self.assertEqual(self.rows("webui.db"), ["newest"])

    def test_failed_copy_keeps_the_live_database(self):
        import shutil
        self.prepared().close()
        self.addCleanup(setattr, shutil, "copy2", shutil.copy2)

        def full(*a):
            raise OSError("disk full")
        shutil.copy2 = full
        self.restored_fails()
        self.assertEqual(self.rows("webui.db"), ["newest"])

    def test_fallback_of_an_earlier_restore_survives_a_failed_copy(self):
        import shutil
        self.prepared().close()
        (self.data / "webui.db.failed").write_bytes(b"earlier")
        real = shutil.copy2
        self.addCleanup(setattr, shutil, "copy2", real)

        def full(src, dst):
            real(src, dst)
            raise OSError("disk full")
        shutil.copy2 = full
        self.restored_fails()
        self.assertEqual(((self.data / "webui.db.failed").read_bytes(), self.rows("webui.db")), (b"earlier", ["newest"]))

    def test_log_of_a_damaged_database_comes_back_or_is_reported(self):
        """The checkpoint is skipped then, so the log is still needed if the last step fails."""
        import shutil
        for copy_back in (True, False):
            with self.subTest(copy_back=copy_back):
                self.prepared().close()
                (self.data / "webui.db").write_bytes(b"x" * 8192)
                (self.data / "webui.db-wal").write_bytes(b"log")
                real_replace, real_copy, real_connect = os.replace, shutil.copy2, self.sqlite3.connect

                def replace(a, b, real=real_replace):
                    if b.endswith("webui.db"):
                        raise OSError("no")
                    real(a, b)

                def copy(a, b, real=real_copy, copy_back=copy_back):
                    if b.endswith("webui.db-wal") and not copy_back:
                        raise OSError("disk full")
                    real(a, b)
                os.replace, shutil.copy2 = replace, copy

                class Damaged:                           # keeps SQLite from tidying up the log by itself
                    def execute(self, *a, error=self.sqlite3.DatabaseError):
                        raise error("damaged")

                    def close(self):
                        pass

                def connect(name, *a, real=real_connect, damaged=Damaged, **k):
                    return damaged() if str(name).endswith("webui.db") else real(name, *a, **k)
                self.sqlite3.connect = connect
                try:
                    why = self.restored_fails()
                finally:
                    os.replace, shutil.copy2, self.sqlite3.connect = real_replace, real_copy, real_connect
                self.assertEqual((self.data / "webui.db-wal").exists(), copy_back)
                self.assertEqual(self.db.INCOMPLETE in why, not copy_back)
                self.assertEqual((self.data / "webui.db.failed-wal").read_bytes(), b"log")
                for f in self.data.iterdir():
                    f.unlink()

    def test_database_in_use_is_not_exchanged(self):
        with contextlib.closing(self.prepared()) as c:
            c.execute("begin immediate")                   # somebody still writes
            c.execute("insert into t values ('open')")
            self.assertIn("nothing exchanged", self.restored_fails())
            c.rollback()
        self.assertEqual(self.rows("webui.db"), ["newest"])

    def test_damaged_live_database_is_replaced_and_kept(self):
        self.prepared().close()
        (self.data / "webui.db").write_bytes(b"x" * 8192)
        self.assertEqual((self.exchange(), self.rows("webui.db")), ("restored", []))
        self.assertEqual((self.data / "webui.db.failed").read_bytes(), b"x" * 8192)

    def sha(self, name):
        import hashlib
        return hashlib.sha256((self.data / name).read_bytes()).hexdigest()

    def test_damaged_copy_on_the_volume_is_not_swapped_in(self):
        self.live().close()
        live, new = self.data / "webui.db", self.data / "webui.db.restore"
        good = live.read_bytes()
        with contextlib.closing(self.sqlite3.connect(self.data / "other.db")) as c:
            c.execute("create table notes(x)")
        other = (self.data / "other.db").read_bytes()
        new.write_bytes(good)
        expected = self.sha("webui.db.restore")
        for name, content, sha in (("truncated", good[:4096], expected), ("empty", b"", expected), ("foreign", other, None)):
            with self.subTest(name):
                new.write_bytes(content)
                self.assertIn(self.db.UNTOUCHED, self.exchange(sha))
            self.assertEqual(live.read_bytes(), good)

    def test_prune_spares_backups_named_by_hand(self):
        names = [f"webui-2026-12-{d:02}_0930.db" for d in range(1, 8)] + ["webui-2026-12-01_0800-before-x.db"]
        for n in names:
            (self.data / n).touch()
        with mock.patch.object(self.db, "KEEP", 5):
            self.db.prune(self.data)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted(names[2:]))

    def test_unusable_backup_touches_nothing(self):
        (self.data / "broken.db").write_bytes(b"x" * 5000)
        (self.data / "empty.db").touch()
        with contextlib.closing(self.sqlite3.connect(self.data / "foreign.db")) as c:
            c.execute("create table notes(x)")
        before = {p.name: p.read_bytes() for p in self.data.iterdir()}
        saved, self.db.run = self.db.run, lambda *a, **k: self.fail("must not touch the cluster")
        try:
            for name in ("missing.db", "empty.db", "broken.db", "foreign.db"):
                with self.subTest(name):
                    self.assertFalse(self.db.intact(self.data / name))
                    self.assertFalse(self.db.restore(self.data / name)[0])
        finally:
            self.db.run = saved
        self.assertEqual({p.name: p.read_bytes() for p in self.data.iterdir()}, before)   # nothing created either

    def test_checking_a_wal_mode_backup_leaves_no_files(self):
        self.live().close()                                # header says WAL, like the backups until 2026-12-24
        self.assertTrue(self.db.intact(self.data / "webui.db"))
        self.assertEqual([p.name for p in self.data.iterdir()], ["webui.db"])

    def test_two_backups_in_the_same_minute(self):
        self.live().close()
        content = (self.data / "webui.db").read_bytes()

        def fake(cmd, **k):
            if cmd[1] == "cp":
                Path(cmd[-1]).write_bytes(content if self.copy_ok else content[:5000])
            return 0, "pod/open-webui-1" if "get" in cmd else ""
        saved = self.db.run, self.db.BACKUP_DIR
        self.db.run, self.db.BACKUP_DIR, self.copy_ok = fake, self.data / "b", True
        try:
            made = [self.db.backup() for _ in range(3)]
            self.assertEqual(len(set(made)), 3)
            self.assertTrue(all(p.exists() for p in made))
            self.copy_ok = False
            self.assertIsNone(self.db.backup())            # a partial copy must not push out a good backup
            self.assertEqual(set((self.data / "b").iterdir()), set(made))

            def interrupted(cmd, **k):
                if cmd[1] == "cp":
                    part = Path(cmd[-1])
                    self.assertEqual(part.stat().st_mode & 0o777, 0o600)       # private while it is written
                    self.assertEqual(lib.automatic_backups(part.parent, "webui", ".db"), sorted(made, key=made.index))
                    raise KeyboardInterrupt
                return fake(cmd, **k)
            self.db.run = interrupted
            with self.assertRaises(KeyboardInterrupt):
                self.db.backup()
            self.assertEqual(set((self.data / "b").iterdir()), set(made))
        finally:
            self.db.run, self.db.BACKUP_DIR = saved

    def test_the_last_proven_backup_stays(self):
        names = [f"webui-2026-12-{d:02}_0930.db" for d in range(1, 8)]
        for n in names:
            (self.data / n).touch()
        with mock.patch.object(self.db, "KEEP", 2), mock.patch.object(lib, "STATE_DIR", self.data / "state"):
            (self.data / "state").mkdir()
            notes = self.data / "state/recovery.json"
            for broken in ("", "{cut", "[]", '{"good": []}', '{"good": {"webui": 5}}', '{"good": {"webui": "x"}}', '{"good": {"webui": "webui-2026-12-01_0930.tmp"}}',
                           '{"good": {"other": "other-2026-12-01_0930.db"}}'):
                notes.write_text(broken)
                self.db.prune(self.data)
                self.assertEqual(len(list(self.data.glob("*.db"))), 7)        # not known which one is proven: all stay
            notes.write_text(json.dumps({"good": {"webui": names[2]}}))
            self.db.prune(self.data)
        self.assertEqual(sorted(p.name for p in self.data.glob("*.db")), [names[2], *names[-2:]])

    def test_prune_orders_old_and_new_names(self):
        names = ["webui-2026-12-24_0930.db", "webui-2026-12-24_093005.db", "webui-2026-12-24_093005-2.db",
                 "webui-2026-12-24_093005-10.db", "webui-2026-12-24_0931.db", "webui-2026-12-24_093107.db"]
        for n in names:
            (self.data / n).touch()
        with mock.patch.object(self.db, "KEEP", 5):
            self.db.prune(self.data)
        self.assertEqual({p.name for p in self.data.iterdir()}, set(names[1:]))

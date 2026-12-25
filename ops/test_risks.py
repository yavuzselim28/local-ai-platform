"""The list of known risks: recognizing a finding again, decisions and when they run out."""
import contextlib
import fcntl
import io
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import testing  # noqa: F401 — first: no real state
from agents import health, quality, risks

SHA, NEW = "a" * 40, "b" * 40
F = {"severity": "medium", "location": "ops/a.py: load_all()", "fix": "close it",
     "reason": "The connection remains open whenever reading fails halfway, therefore later requests hang forever."}
OTHER = dict(F, reason="Passwords appear inside the printed command line, visible to every local process.")


def review(*findings, sha=SHA, name="codex"):
    return {"sha": sha, "reviews": {name: {"findings": list(findings)}}}


def unchanged(*_args):
    return ""


def unrelated(*_args):
    raise subprocess.CalledProcessError(1, "git")


class TestRisks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "quality"

    def items(self):
        return risks.load(self.store)

    def accept(self, finding=F):
        risks.accept(self.store, SHA, [("codex", finding, "rare")], unchanged)

    def test_two_reviewers_one_entry(self):
        risks.record(self.store, review(F), unchanged)
        risks.record(self.store, review(dict(F, location="ops/a.py — load_all", severity="high",
                                             fix="use with", reason="If reading fails halfway the connection remains open and requests hang."), name="claude"), unchanged)
        item, = self.items()
        self.assertEqual((item["severity"], item["reviewers"], len(item["also"])), ("high", ["claude", "codex"], 1))
        shown = risks._line(item, full=True)
        for text in (F["reason"], F["fix"], "requests hang.", "use with"):      # everything is shown before a decision
            self.assertIn(text, shown)

    def test_same_reason_with_another_fix_is_kept(self):
        for name, fix in (("codex", "close it"), ("claude", "use with"), ("claude", "use with")):
            risks.record(self.store, review(dict(F, fix=fix), name=name), unchanged)
        item, = self.items()
        self.assertEqual([a["fix"] for a in item["also"]], ["use with"])      # the other one once, not twice

    def test_different_findings_stay_apart(self):
        risks.record(self.store, review(F, OTHER, dict(F, location="ops/b.py: load_all()"), dict(F, location="ops/a.py: save_all()")), unchanged)
        self.assertEqual([i["id"] for i in self.items()], [1, 2, 3, 4])

    def test_local_model_is_left_out(self):
        risks.record(self.store, review(F, name="local"), unchanged)
        self.assertEqual(self.items(), [])

    def test_accepted_stays_accepted_until_worse(self):
        self.accept()
        risks.record(self.store, review(F, sha=NEW), unchanged)
        item, = self.items()
        self.assertEqual((item["status"], item["commit"], item["history"][-1]["note"]), ("accepted", SHA, "rare"))
        risks.record(self.store, review(dict(F, severity="critical"), sha=NEW), unchanged)
        self.assertEqual([(i["status"], i["severity"]) for i in self.items()], [("open", "critical")])

    def test_new_defect_does_not_vanish_behind_a_decision(self):
        self.accept()
        risks.record(self.store, review(OTHER), unchanged)
        self.assertEqual([i["status"] for i in self.items()], ["accepted", "open"])

    def test_fixed_and_found_again(self):
        risks.record(self.store, review(F), unchanged)
        with self.assertRaises(ValueError):
            risks.fixed(self.store, [1, 7], NEW)
        self.assertEqual(self.items()[0]["status"], "open")           # all or nothing
        risks.fixed(self.store, [1], NEW)
        self.assertEqual(risks.to_decide(self.items(), unchanged), [])
        risks.record(self.store, review(F), unrelated)
        self.assertEqual([h["status"] for h in self.items()[0]["history"]], ["open", "fixed", "open"])

    def test_acceptance_runs_out(self):
        self.accept()
        items = self.items()
        self.assertEqual(risks.to_decide(items, unchanged), [])
        self.assertIn("geändert", risks.to_decide(items, lambda *a: "ops/a.py")[0][1])
        self.assertIn(SHA[:7], risks.why_again(items[0], lambda *a: 1 / 0))         # commit not here
        self.assertEqual(risks.why_again(dict(items[0], location="the whole design"), lambda *a: 1 / 0), "")
        items[0]["decided"] = time.time() - 31 * 86400
        self.assertIn("30", risks.to_decide(items, unchanged)[0][1])

    def test_what_counts_as_changed(self):
        """With a real repository: files by name or path, folders, and what was added later."""
        with tempfile.TemporaryDirectory() as d:
            def git(*args):
                return subprocess.check_output(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=d, text=True)

            def commit(*names):
                for name in names:
                    path = Path(d) / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(path.read_text() + "x" if path.exists() else "x")
                git("add", "-A")
                git("commit", "-qm", "x")
                return git("rev-parse", "HEAD").strip()
            git("init", "-q")
            old = commit("ops/agents/a.py", "ops/hooks/pre-push", "b.py", "same.py")
            commit("ops/agents/a.py", "ops/hooks/pre-push", "k8s/new.yaml", "ops/late.py")
            for location, changed in (("ops/agents/a.py: x()", True), ("a.py", True), ("./ops/agents/a.py", True), ("hooks/pre-push.", True),
                                      ("ops/", True), ("k8s/", True), ("late.py", True), ("same.py, b.py", False), ("CI/CD", False), ("a / b", False)):
                with self.subTest(location):
                    self.assertEqual(bool(risks.why_again(dict(location=location, commit=old, decided=time.time()), git)), changed)

    def decide(self, *answers, tty=True):
        with patch.object(risks.sys, "stdin") as stdin, patch("builtins.input", side_effect=answers), contextlib.redirect_stdout(io.StringIO()):
            stdin.isatty.return_value = tty
            return risks.decide(self.store, NEW, unchanged)

    def test_decide(self):
        risks.record(self.store, review(F, OTHER, dict(F, location="ops/b.py", severity="high"), dict(F, location="ops/c.py")), unchanged)
        with self.assertRaises(ValueError):
            self.decide("a", "x", tty=False)
        self.decide("f", "a", "good reason", "a", "", "q")            # high first; without a reason it stays open
        self.assertEqual({i["location"]: i["status"] for i in self.items() if i["id"] != 2},
                         {"ops/a.py: load_all()": "accepted", "ops/b.py": "fixed", "ops/c.py": "open"})
        self.assertEqual(self.items()[1]["status"], "open")
        self.assertEqual(self.items()[0]["history"][-1]["note"], "good reason")

    def test_accepting_covers_nothing_similar(self):
        alike = dict(F, reason=F["reason"].replace("reading fails halfway", "a second client connects"))
        self.assertTrue(risks.same(dict(F, status="open"), alike))
        risks.record(self.store, review(alike), unchanged)
        self.accept()
        self.assertEqual([i["status"] for i in self.items()], ["open", "accepted"])

    def test_answer_to_something_that_changed_meanwhile(self):
        risks.record(self.store, review(F), unchanged)
        worse = lambda _q: risks.record(self.store, review(dict(F, severity="critical")), unchanged) or "f"  # noqa: E731
        with patch.object(risks.sys, "stdin"), patch("builtins.input", worse), contextlib.redirect_stdout(io.StringIO()):
            risks.decide(self.store, NEW, unchanged)
        self.assertEqual([(i["status"], i["severity"]) for i in self.items()], [("open", "critical")])

    def test_review_of_a_commit_without_the_fix(self):
        risks.record(self.store, review(F), unchanged)
        risks.fixed(self.store, [1], NEW)
        risks.record(self.store, review(F), unchanged)          # older than the fix, says git
        self.accept()
        self.assertEqual(self.items()[0]["status"], "fixed")
        risks.record(self.store, review(F, sha=NEW), unchanged)     # the fix itself
        self.assertEqual(self.items()[0]["status"], "open")

    def test_a_held_lock_does_not_hang_and_a_failure_leaves_nothing(self):
        self.accept()
        with (self.store / "risks.lock").open("a") as held, patch.object(risks, "LOCK_S", 0.2):
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(OSError):
                risks.fixed(self.store, [1], NEW)
        with patch.object(risks.os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            risks.fixed(self.store, [1], NEW)
        self.assertEqual(sorted(p.name for p in self.store.iterdir()), ["risks.json", "risks.lock"])
        self.assertEqual(self.items()[0]["status"], "accepted")

    def test_unreadable_list_is_kept_and_never_stops_a_review(self):
        self.store.mkdir()
        (self.store / "risks.json").write_text("{broken")
        record = dict(review(F), mode="diff")
        err = io.StringIO()
        with patch.object(quality, "STORE", self.store), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            quality.report(record)
        self.assertIn("Risikoliste", err.getvalue())
        self.assertEqual((self.store / "risks.json").read_text(), "{broken")

    def test_show_and_daily_reminder(self):
        self.accept()
        risks.record(self.store, review(OTHER), unchanged)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            risks.show(self.store, unchanged)
        self.assertIn("1 zu entscheiden, 1 akzeptiert", out.getvalue())
        self.assertIn("rare", out.getvalue())
        r = health.Result(agent="health")
        with patch.object(quality, "STORE", self.store), patch.object(quality, "git", unchanged):
            health.check_risks(r)
        self.assertEqual([(c.level, c.message[:8]) for c in r.checks], [("info", "1 offen,")])


if __name__ == "__main__":
    unittest.main()

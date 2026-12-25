"""The list of known risks: recognizing a finding again, decisions and when they run out."""
import contextlib
import io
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


class TestRisks(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "quality"

    def items(self):
        return risks.load(self.store)

    def accept(self, finding=F):
        risks.accept(self.store, SHA, [("codex", finding, "rare")])

    def test_two_reviewers_one_entry(self):
        risks.record(self.store, review(F))
        risks.record(self.store, review(dict(F, location="ops/a.py — load_all", severity="high",
                                             reason="If reading fails halfway the connection remains open and requests hang."), name="claude"))
        item, = self.items()
        self.assertEqual((item["severity"], item["reviewers"]), ("high", ["claude", "codex"]))

    def test_different_findings_stay_apart(self):
        risks.record(self.store, review(F, OTHER, dict(F, location="ops/b.py: load_all()"), dict(F, location="ops/a.py: save_all()")))
        self.assertEqual([i["id"] for i in self.items()], [1, 2, 3, 4])

    def test_local_model_is_left_out(self):
        risks.record(self.store, review(F, name="local"))
        self.assertEqual(self.items(), [])

    def test_accepted_stays_accepted_until_worse(self):
        self.accept()
        risks.record(self.store, review(F, sha=NEW))
        item, = self.items()
        self.assertEqual((item["status"], item["commit"], item["history"][-1]["note"]), ("accepted", SHA, "rare"))
        risks.record(self.store, review(dict(F, severity="critical"), sha=NEW))
        self.assertEqual([(i["status"], i["severity"]) for i in self.items()], [("open", "critical")])

    def test_new_defect_does_not_vanish_behind_a_decision(self):
        self.accept()
        risks.record(self.store, review(OTHER))
        self.assertEqual([i["status"] for i in self.items()], ["accepted", "open"])

    def test_fixed_and_found_again(self):
        risks.record(self.store, review(F))
        with self.assertRaises(ValueError):
            risks.fixed(self.store, [1, 7], NEW)
        self.assertEqual(self.items()[0]["status"], "open")           # all or nothing
        risks.fixed(self.store, [1], NEW)
        self.assertEqual(risks.to_decide(self.items(), unchanged), [])
        risks.record(self.store, review(F))
        self.assertEqual([h["status"] for h in self.items()[0]["history"]], ["open", "fixed", "open"])

    def test_acceptance_runs_out(self):
        self.accept()
        items, asked = self.items(), []
        self.assertEqual(risks.to_decide(items, lambda *a: asked.append(a) or ""), [])
        self.assertEqual(asked, [("diff", "--name-only", SHA, "HEAD", "--", "ops/a.py")])
        self.assertEqual(len(risks.to_decide(items, lambda *a: "ops/a.py")), 1)
        self.assertEqual(len(risks.to_decide(items, lambda *a: 1 / 0)), 1)         # commit gone
        items[0]["decided"] = time.time() - 31 * 86400
        self.assertIn("30", risks.to_decide(items, unchanged)[0][1])

    def decide(self, *answers, tty=True):
        with patch.object(risks.sys, "stdin") as stdin, patch("builtins.input", side_effect=answers), contextlib.redirect_stdout(io.StringIO()):
            stdin.isatty.return_value = tty
            return risks.decide(self.store, NEW, unchanged)

    def test_decide(self):
        risks.record(self.store, review(F, OTHER, dict(F, location="ops/b.py", severity="high"), dict(F, location="ops/c.py")))
        with self.assertRaises(ValueError):
            self.decide("a", "x", tty=False)
        self.decide("f", "a", "good reason", "a", "", "q")            # high first; without a reason it stays open
        self.assertEqual({i["location"]: i["status"] for i in self.items() if i["id"] != 2},
                         {"ops/a.py: load_all()": "accepted", "ops/b.py": "fixed", "ops/c.py": "open"})
        self.assertEqual(self.items()[1]["status"], "open")
        self.assertEqual(self.items()[0]["history"][-1]["note"], "good reason")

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
        risks.record(self.store, review(OTHER))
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

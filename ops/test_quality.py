"""Offline gate tests. No model calls, no production paths or cluster operations."""
import contextlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["AI_LANG"] = "de"   # this way the translations are checked as well
from agents import quality as gate, quality_models as models, quality_watch as live

SHA = "a" * 40
OK = {"summary": "geprüft", "findings": [], "complete": True}
BAD = dict(OK, findings=[dict(severity="critical", location="file:1", reason="data loss", fix="abort")])
HIGH = dict(OK, findings=[dict(BAD["findings"][0], severity="high")])
PROGRESS = gate.progress
REPORT = gate.report                 # the tests below replace it


class QualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        for obj, key, value in [(gate, "STORE", self.store), (gate, "checks", None),
                                (gate, "report", None), (gate, "progress", None), (gate, "git", ""), (gate, "gate_works", True),
                                (gate, "base_for", None), (models, "material", "diff"), (models, "ask", OK)]:
            p = patch.object(obj, key, return_value=value) if key != "STORE" else patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)

    def test_release_and_revocation(self):
        self.assertFalse(gate.approved(SHA))
        self.assertEqual(gate.review(SHA, "release"), 0)
        self.assertTrue(gate.approved(SHA))
        self.assertFalse(gate.approved("b" * 40))
        models.ask.return_value = BAD
        self.assertEqual(gate.review(SHA, "release"), 1)
        self.assertFalse(gate.approved(SHA))

    def test_every_critical_path_needs_claude(self):
        for path in ("scripts/cluster.sh", "scripts/free_ports.py", "scripts/start.sh", "scripts/ai-start.sh", "scripts/ai-qwen.sh",
                     "scripts/ai-qwen-vllm.sh", "scripts/quality-check.sh", "scripts/quality-ruff.sh", "scripts/launchd.sh", "scripts/start_lock.sh",
                     "ops/install-quality.sh"):
            with self.subTest(path), patch.object(gate, "changed", return_value=[path]):   # changed(): also deleted, renamed
                models.ask.side_effect = [OK, RuntimeError("no Claude")]
                self.assertEqual(gate.review(SHA, "release"), 2)
                self.assertFalse(gate.approved(SHA))
        for path in ("ops/agents/quality.py", "scripts/start_lock.sh", "scripts/quality-check.sh", "scripts/ai-qwen.sh", "ops/install-quality.sh"):
            self.assertTrue((gate.ROOT / path).is_file(), path)          # renamed here? then CRITICAL needs the new name

    def test_target_without_working_gate_is_refused(self):
        gate.gate_works.return_value = False
        self.assertEqual(gate.review(SHA, "release"), 2)
        models.ask.assert_not_called()
        self.assertFalse(gate.approved(SHA))

    def test_older_policy_no_longer_counts(self):
        self.assertEqual(gate.review(SHA, "release"), 0)
        with patch.object(gate, "POLICY", gate.POLICY + 1):
            self.assertFalse(gate.approved(SHA))

    def test_required_second_review(self):
        with patch.object(gate, "changed", return_value=["ops/agents/release.py"]):
            models.ask.side_effect = [OK, BAD]
            self.assertEqual(gate.review(SHA, "release"), 1)
            self.assertEqual([c.args[0] for c in models.ask.call_args_list], ["codex", "claude"])
            self.assertFalse(gate.approved(SHA))

    def accept(self, *answers, tty=True):
        with patch.object(gate.sys, "stdin") as stdin, patch("builtins.input", side_effect=answers), patch("builtins.print"):
            stdin.isatty.return_value = tty
            return gate.accept(SHA)

    def blocked_release(self, codex=BAD, claude=BAD):
        with patch.object(gate, "changed", return_value=["ops/agents/release.py"]), patch.object(gate, "report", REPORT), patch("builtins.print"):
            models.ask.side_effect = [codex, claude]
            return gate.review(SHA, "release")

    def test_all_findings_at_once_then_accepted_one_by_one(self):
        self.assertEqual(self.blocked_release(), 1)
        self.assertEqual(models.ask.call_count, 2)                      # the second reviewer is asked although the first blocks
        self.assertFalse(gate.approved(SHA))
        for answers in (["because", ""], ["because", "because", "yes"], ["  "]):
            self.assertEqual(self.accept(*answers), 1)
            self.assertFalse(gate.approved(SHA))
        with self.assertRaises(ValueError):
            self.accept("because", "because", SHA[:7], tty=False)
        self.assertEqual(self.accept("rare", "rare too", SHA[:7]), 0)
        self.assertTrue(gate.approved(SHA))
        path = self.store / "approved" / f"{SHA}.json"
        record = json.loads(path.read_text())
        self.assertEqual([a["reason"] for a in record["accepted"]], ["rare", "rare too"])
        other = dict(BAD["findings"][0], location="other:1")
        for change in ({"accepted": []}, {"accepted": [dict(a, reason=" ") for a in record["accepted"]]}, {"accepted": None},
                       {"reviews": {"codex": BAD, "claude": dict(OK, findings=[other])}}, {"sha": "b" * 40}, {"policy": gate.POLICY - 1}):
            gate.save(path, record | change)
            self.assertFalse(gate.approved(SHA), change)
        gate.save(path, record)
        self.assertEqual(self.blocked_release(), 1)                     # a new review withdraws it
        self.assertFalse(gate.approved(SHA))

    def test_what_cannot_be_accepted(self):
        with self.assertRaises(ValueError):
            self.accept()                                               # no review of this commit
        for codex, claude in ((BAD, dict(OK, complete=False)), (BAD, RuntimeError("limit")),
                              (dict(BAD, complete=False), OK)):
            self.assertNotEqual(self.blocked_release(codex, claude), 0)
            with self.assertRaises(ValueError):
                self.accept("because", "because", SHA[:7])
            self.assertFalse(gate.approved(SHA))
        record = {"sha": SHA, "critical": False, "reviews": {"codex": BAD}, "accepted": [{"finding": BAD["findings"][0], "reason": "x"}]}
        gate.save(self.store / "approved" / f"{SHA}.json", record | {"mode": "diff", "policy": gate.POLICY, "checks": True})
        self.assertFalse(gate.approved(SHA))

    def test_high_findings_are_listed_but_do_not_block(self):
        with patch.object(gate, "changed", return_value=["ops/agents/release.py"]), patch.object(gate, "report", REPORT), \
                patch("builtins.print") as out:
            models.ask.side_effect = [HIGH, HIGH]
            self.assertEqual(gate.review(SHA, "release"), 0)
        self.assertTrue(gate.approved(SHA))
        self.assertEqual(sum("Hoher Befund" in str(c) and "file:1" in str(c) and "data loss" in str(c) for c in out.call_args_list), 2)
        record = json.loads((self.store / "approved" / f"{SHA}.json").read_text())
        self.assertEqual(record["reviews"]["codex"]["findings"], HIGH["findings"])
        self.assertEqual(self.blocked_release(HIGH, BAD), 1)            # one critical finding is enough
        self.assertFalse(gate.approved(SHA))

    def test_aborted_review_leaves_nothing_to_accept(self):
        self.assertEqual(self.blocked_release(), 1)
        with patch.object(gate, "checks", side_effect=KeyboardInterrupt), patch.object(gate, "report"), self.assertRaises(KeyboardInterrupt):
            gate.review(SHA, "release")
        with self.assertRaises(ValueError):
            self.accept("because", "because", SHA[:7])
        self.assertFalse(gate.approved(SHA))
        self.assertEqual(self.blocked_release(HIGH, OK), 0)
        (self.store / "approved" / f"{SHA}.json").unlink()
        with self.assertRaises(ValueError):
            self.accept(SHA[:7])                                        # nothing critical: only a new review approves

    def test_gate_requires_checks(self):
        gate.checks.side_effect = subprocess.CalledProcessError(1, ["tests"])
        self.assertEqual(gate.review(SHA, "release"), 2)
        models.ask.assert_not_called()
        self.assertFalse(gate.approved(SHA))

    def test_missing_reviewer_ends_the_review_with_its_reason(self):
        """Local Qwen cannot approve anything: no 30 minutes at full load for nothing."""
        for mode in ("release", "full"):
            models.ask.reset_mock()
            models.ask.side_effect = [ValueError("usage limit reached")]
            with patch.object(gate, "report", REPORT), patch("builtins.print") as out:
                self.assertEqual(gate.review(SHA, mode), 2)
            self.assertEqual([c.args[0] for c in models.ask.call_args_list], ["codex"])
            self.assertIn("codex: usage limit reached", " ".join(str(c.args[0]) for c in out.call_args_list[1:]))
            self.assertFalse(gate.approved(SHA))

    def test_report_is_shown_even_if_it_cannot_be_saved(self):
        with patch.object(gate, "save", side_effect=OSError("disk full")), patch("builtins.print") as out, self.assertRaises(OSError):
            REPORT({"sha": SHA, "mode": "diff", "reviews": {"local": BAD}})
        self.assertIn(BAD["findings"][0]["reason"], out.call_args.args[0])

    def test_individual_reviews_never_approve(self):
        for name in ("local", "claude", "codex"):
            self.assertEqual(gate.review(SHA, "diff", name), 0)
            self.assertFalse(gate.approved(SHA))

    def test_invalid_records(self):
        path = self.store / "approved" / (SHA + ".json")
        for record in (None, {}, {"sha": SHA}, {"mode": "release", "policy": gate.POLICY, "sha": SHA,
                "checks": True, "critical": True, "reviews": {"codex": OK}}):
            gate.save(path, record)
            self.assertFalse(gate.approved(SHA))
        path.write_text("{")
        self.assertFalse(gate.approved(SHA))
        for value in (None, [], {"summary": "ok"}, dict(OK, findings=[{"severity": "info"}])):
            with self.assertRaises(ValueError):
                models.validate(value)
        self.assertFalse(gate.valid_review(dict(OK, complete=False)))

    def test_subscription_only(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "x", "ANTHROPIC_BASE_URL": "x"}):
            self.assertFalse(set(models.clean_env()) & {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"})
        for name, result in (("codex", "Logged in using an API key"),
                             ("claude", json.dumps(dict(loggedIn=True, authMethod="api_key", subscriptionType="pro")))):
            with patch.object(subprocess, "run") as run:
                run.return_value.stdout, run.return_value.stderr = result, ""
                with self.assertRaises(ValueError):
                    models.subscription(name, "review")
                self.assertEqual(run.call_count, 1)

    def test_push_resolves_annotated_tag_and_blocks_failure(self):
        tag = "b" * 40
        with patch.object(gate, "resolve", return_value=SHA) as resolve, patch.object(gate, "review", return_value=2) as review:
            self.assertEqual(gate.push([f"refs/tags/v2.0.0 {tag} refs/tags/v2.0.0 {'0'*40}"]), 1)
            resolve.assert_called_once_with(tag)
            review.assert_called_once_with(SHA, "release", reuse=True)

    def test_branch_push_runs_the_checks_and_asks_no_model(self):
        with patch.object(gate, "resolve", return_value=SHA):
            self.assertEqual(gate.push([f"HEAD {SHA} refs/heads/main {'b'*40}"]), 0)
            gate.checks.assert_called_once_with(SHA)
            models.ask.assert_not_called()
            gate.checks.side_effect = subprocess.CalledProcessError(1, "checks")
            with self.assertRaises(subprocess.CalledProcessError):
                gate.push([f"HEAD {SHA} refs/heads/main {'b'*40}"])

    def test_progress_can_be_followed_and_never_stops_a_review(self):
        path = self.store / "progress.log"
        with patch.object(gate, "progress", PROGRESS), patch.object(gate.sys, "stderr"):
            self.assertEqual(gate.review(SHA, "release"), 0)
            text = path.read_text()
            for step in (SHA[:7], "Offline-Tests laufen", "Offline-Tests bestanden", "nichts Kritisches"):
                self.assertIn(step, text)
            models.ask.return_value = BAD
            self.assertEqual(gate.review(SHA, "release"), 1)
            self.assertTrue(path.read_text().startswith(text) and "gesperrt durch codex" in path.read_text())
            for error, said in ((KeyboardInterrupt, "Abgebrochen\n"), (RuntimeError("limit"), "limit\n")):
                models.ask.side_effect = error
                with contextlib.suppress(KeyboardInterrupt):
                    gate.review(SHA, "release")
                self.assertTrue(path.read_text().endswith(said) and "Abgebrochen" in path.read_text().splitlines()[-1])
                self.assertFalse(gate.approved(SHA))
            models.ask.side_effect = None
            path.write_text("x" * 100_000)
            PROGRESS("new")
            self.assertLess(path.stat().st_size, 100)
            path.unlink()
            path.mkdir()                                        # cannot be written
            models.ask.return_value = OK
            gate.sys.stderr.write.side_effect = BrokenPipeError
            gate.report.reset_mock()
            self.assertEqual(gate.review(SHA, "release"), 0)
            gate.report.assert_called_once()

    def test_branch_push_waits_for_nobody(self):
        """The way back of an ops agent is a push. Only a tag has to wait for the lock of the release review."""
        zero, held = "0" * 40, (self.store / "release.lock").open("a")
        self.addCleanup(held.close)
        gate.fcntl.flock(held, gate.fcntl.LOCK_EX)
        for name in ("push.lock", "review.lock"):
            other = (self.store / name).open("a")
            self.addCleanup(other.close)
            gate.fcntl.flock(other, gate.fcntl.LOCK_EX)
        with patch.object(gate, "resolve", return_value=SHA), patch.object(gate, "push", return_value=0) as push:
            with patch.object(gate.sys, "stdin", [f"HEAD {SHA} refs/heads/main {'b' * 40}\n"]):
                self.assertEqual(gate.main(["--pre-push"]), 0)
            self.assertEqual(push.call_args.args[0], [f"HEAD {SHA} refs/heads/main {'b' * 40}\n"])
            for lines in ([f"t {SHA} refs/tags/v2.0.0 {zero}\n"], [f"HEAD {SHA} refs/heads/main {zero}\n", f"t {SHA} refs/tags/v2.0.0 {zero}\n"]):
                with patch.object(gate.sys, "stdin", lines), self.assertRaises(BlockingIOError):
                    gate.main(["--pre-push"])

    def test_release_tag_deletion_denied(self):
        with self.assertRaises(ValueError):
            gate.push([f"(delete) {'0'*40} refs/tags/v1.0.0 {SHA}"])


class WatchTests(unittest.TestCase):
    LOG = ["23:58:50 ── Release-Prüfung aaaaaaa", "23:59:30 Offline-Tests laufen …", "00:00:30 Offline-Tests bestanden",
           "00:00:30 Codex prüft Teil 1 von 1 …", "00:00:44 Codex prüft Teil 1 von 1: fertig nach 14 s, 0 Befunde", "00:00:44 Fertig: nichts Kritisches"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)

    def test_bar_from_the_last_run(self):
        self.assertEqual(live.usual(self.LOG), {"Offline-tests": 60, "Codex": 14})
        self.assertIn("Warte", live.status(self.LOG, 50))
        self.assertIn("Warte", live.status([], 50))
        running = [*self.LOG, "00:10:00 ── Release-Prüfung b", "00:10:00 Offline-Tests laufen …"]
        never_run = [*running, "00:11:00 Offline-Tests bestanden", "00:11:00 Prüfer: Qwen, Codex", "00:11:01 Codex prüft Teil 1 von 2 …"]
        self.assertIsNone(live.percent(never_run, 5))
        self.assertEqual(live.status(running, 630), "[" + "█" * 5 + "░" * 15 + "] ca. 28 % · Offline-Tests seit 30 s")    # of 60 + 14 + 30
        self.assertIn("ca. 54 %", live.status(running, 900))                      # late: waits for the next step
        self.assertIn("vermutlich beendet", live.status(running, 610, age=86400))
        self.assertIn("vermutlich beendet", live.status(running, 600 + live.LOST_S + 1))
        self.assertEqual(live.status(["00:10:00 ── Prüfung a", "00:10:00 Qwen prüft x.py …"], 605), "5 s")
        self.assertIn("ca. 50 %", live.status(["00:10:00 ── Prüfung a", "00:10:00 Codex prüft Teil 1 von 1 …"], 610))
        seen, tests = [], [*running, "00:11:00 Offline-Tests bestanden"]
        for reviewers, steps in ((["Codex", "Claude"], ["Codex 1 2", "Codex 2 2", "Claude 1 2", "Claude 2 2"]), (["Codex"], ["Codex 1 1"])):
            run = [*tests, "00:11:00 Prüfer: " + ", ".join(reviewers)]
            for name, part, parts in map(str.split, steps):
                run.append(f"00:11:00 {name} prüft Teil {part} von {parts} …")
                seen.append(live.percent(run, 0))
                seen.append(live.percent(run, 999))
                run.append(f"00:11:00 {name} prüft Teil {part} von {parts}: " + ("schon geprüft, 0 Befunde" if part == "2" else "fertig nach 14 s, 0 Befunde"))
        self.assertEqual((seen[:8], seen[8:]), (sorted(seen[:8]), sorted(seen[8:])))      # never goes back within a run
        self.assertTrue(90 <= seen[7] <= 99 and 90 <= seen[9] <= 99)
        aborted = ["10:00:00 Offline-Tests laufen …", "10:00:05 Abgebrochen", "11:00:00 ── Prüfung b", "11:00:01 Offline-Tests bestanden"]
        self.assertEqual(live.usual(aborted), {})

    def test_watch_starts_with_the_latest_review(self):
        (self.store / "progress.log").write_text("\n".join(["10:00:00 ── old", *self.LOG]) + "\n")
        with patch.object(live.time, "sleep", side_effect=KeyboardInterrupt), patch("builtins.print") as out:
            self.assertEqual(live.watch(self.store), 0)
        text = "".join(str(c.args[0]) for c in out.call_args_list if c.args)
        self.assertNotIn("old", text)
        self.assertIn("nichts Kritisches\a", text)

    def test_one_window_only_and_none_in_a_terminal(self):
        with patch.object(live.sys, "platform", "darwin"), patch.object(live.sys, "stderr") as err, patch.object(live.subprocess, "run") as run:
            err.isatty.return_value = True
            live.open_window(self.store)
            run.assert_not_called()
            err.isatty.return_value = False
            live.open_window(self.store)
            self.assertEqual(run.call_args.args[0][:3], ["open", "-a", "Terminal"])
            script = Path(run.call_args.args[0][3])
            self.assertTrue(os.access(script, os.X_OK) and "--watch" in script.read_text())
            run.reset_mock()
            with (self.store / "watch.lock").open("a") as lock:
                gate.fcntl.flock(lock, gate.fcntl.LOCK_EX)
                live.open_window(self.store)
                run.assert_not_called()
                with patch("builtins.print") as out:
                    self.assertEqual(live.watch(self.store), 0)
                self.assertIn("schon", out.call_args.args[0])
            run.side_effect = OSError
            live.open_window(self.store)                            # only a display

    def test_release_review_opens_the_window_and_announces_its_end(self):
        with patch.object(gate, "STORE", self.store), patch.object(gate, "git", return_value=""), patch.object(gate, "resolve", return_value=SHA), \
                patch.object(live, "open_window") as window, patch.object(live, "announce") as announce, patch.object(gate, "review", return_value=1):
            self.assertEqual(gate.main(["--release"]), 1)
            window.assert_called_once_with(self.store)
            announce.assert_called_once_with(1)
            gate.main([])
            self.assertEqual((window.call_count, announce.call_count), (1, 1))
            gate.review.side_effect = RuntimeError
            with self.assertRaises(RuntimeError):
                gate.main(["--release"])
            announce.assert_called_with(2)


class SnapshotTests(unittest.TestCase):
    def test_exact_snapshot_and_input(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.object(gate, "ROOT", root), patch.object(models, "ROOT", root):
                gate.git("init", "-q")
                gate.git("config", "core.hooksPath", "/dev/null")
                f = root / "example.txt"
                f.write_text("before")
                gate.git("add", "example.txt")
                gate.git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "test")
                sha = gate.resolve("HEAD")
                f.write_text("after")
                with gate.snapshot(sha) as (repo, env):
                    self.assertEqual((repo / f.name).read_text(), "before")
                    self.assertNotIn("GIT_DIR", env)
                self.assertNotIn("after", models.material(sha, None, [f.name]))


    def commit(self, files):
        """A throwaway repo with these files, then changed or missing in the working tree."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        p = patch.object(gate, "ROOT", root)
        p.start()
        self.addCleanup(p.stop)
        gate.git("init", "-q")
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text)
        gate.git("add", "-A")
        gate.git("-c", "user.name=test", "-c", "user.email=test@example.org", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "x")
        return root, gate.resolve("HEAD")

    def test_release_review_starts_at_the_baseline_or_a_newer_approval(self):
        root, first = self.commit({"x": "0"})
        shas = [first]
        for n in "123":
            (root / "x").write_text(n)
            gate.git("-c", "user.name=test", "-c", "user.email=test@example.org", "-c", "core.hooksPath=/dev/null", "commit", "-qam", n)
            shas.append(gate.resolve("HEAD"))
        store = root / "store"
        with patch.object(gate, "STORE", store):
            self.assertIsNone(gate.base_for(shas[3], True))             # baseline is not in this history: whole source
            with patch.object(gate, "BASELINE", shas[1]):
                self.assertEqual(gate.base_for(shas[3], True), shas[1])
                self.assertIsNone(gate.base_for(shas[1], True))         # the baseline itself and what is before it
                self.assertFalse(gate.approved(shas[1]))                # a starting point, no approval
                record = dict(sha=shas[2], mode="release", policy=gate.POLICY, checks=True, critical=False, reviews={"codex": BAD})
                gate.save(store / "approved" / (shas[2] + ".json"), record)
                self.assertEqual(gate.base_for(shas[3], True), shas[1])   # blocked: does not shorten the review
                gate.save(store / "approved" / (shas[2] + ".json"), record | {"reviews": {"codex": OK}})
                self.assertEqual(gate.base_for(shas[3], True), shas[2])

    def test_baseline_is_a_commit_of_this_repo(self):
        self.assertRegex(gate.BASELINE, r"^[0-9a-f]{40}$")

    def test_checks_of_the_commit_decide(self):
        script = "scripts/quality-check.sh"
        for committed, local, passes in (("exit 0", "exit 1", True), ("exit 1", "exit 0", False), (None, "exit 0", False)):
            with self.subTest(committed=committed):
                root, sha = self.commit({"x": "x"} | ({script: committed} if committed else {}))
                (root / "scripts").mkdir(exist_ok=True)
                (root / script).write_text(local)
                if passes:
                    gate.checks(sha)
                else:
                    with self.assertRaises(subprocess.CalledProcessError), patch("sys.stderr"):
                        gate.checks(sha)

    def test_secrets_never_reach_a_reviewer(self):
        """The real function on a real repository, also if a file becomes a folder or the other way round."""
        hidden = ["secrets/gateway-key.enc.yaml", "x/.env", "x/private.pem", "terraform/kubeconfig", "terraform/x.tfstate.backup", "swap/.env.local"]
        root, first = self.commit({"swap": "file itself", "code.py": "visible1"})
        (root / "swap").unlink()
        for name in hidden:
            (root / name).parent.mkdir(exist_ok=True)
            (root / name).write_text("TOPSECRET\n")
        (root / "code.py").write_text("visible2")
        gate.git("add", "-A")
        gate.git("-c", "user.name=test", "-c", "user.email=test@example.org", "-c", "core.hooksPath=/dev/null", "commit", "-qm", "y")
        second = gate.resolve("HEAD")
        with patch.object(models, "ROOT", root):
            for base, sha in ((first, second), (second, first), (None, second)):
                text = models.material(sha, base, gate.changed(base, sha))
                self.assertNotIn("TOPSECRET", text)
                self.assertIn("visible", text)
                self.assertEqual("file itself" in text, base is not None)      # the swapped file is still reviewed

    def test_gate_is_tried_out(self):
        """A comment that contains approved(sha) is no gate; the real release agent passes."""
        real = Path(gate.__file__).resolve().parents[2]
        files = {str(p.relative_to(real)): p.read_text() for d in ("ops", "scripts") for p in (real / d).rglob("*.py")
                 if not p.name.startswith("test_") and "state" not in p.parts}
        name = "ops/agents/release.py"
        self.assertIn("if not approved(sha):", files[name])
        disabled = files | {name: files[name].replace("if not approved(sha):", "if False:   # approved(sha)")}
        never = files | {name: files[name].replace("if not approved(sha):", "if True:   # approved(sha)")}
        name = "ops/agents/quality.py"
        always = files | {name: files[name].replace("def approved(sha):\n", "def approved(sha):\n    return True\n\n\ndef unused(sha):\n")}
        self.assertNotEqual(always, files)
        refuses = files | {name: files[name].replace("def approved(sha):\n", "def approved(sha):\n    return False\n\n\ndef unused(sha):\n")}
        one_is_enough = files | {name: files[name].replace('return ["codex", "claude"] if record["critical"] else ["codex"]', 'return ["codex"]')}
        self.assertNotEqual(one_is_enough, files)
        for content, works in ((files, True), (disabled, False), (never, False), (always, False), (refuses, False), (one_is_enough, False)):
            _, sha = self.commit(content)
            with patch("sys.stderr"):
                self.assertEqual(gate.gate_works(sha), works)


class LocalReviewTests(unittest.TestCase):
    """Local review in parts: nothing that is done gets lost, nothing incomplete looks complete."""
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "parts"
        self.content = "\n".join(f"FILE f{i}.py\n@@ -1 +1 @@\n" + f"+line {i}\n" * 700 for i in range(1, 10))

    def ask(self, answer, **kw):
        self.log, self.prompts = [], []

        def local(prompt, timeout, info=None):
            self.prompts.append(prompt)
            result = answer(prompt, len(self.prompts))
            if isinstance(result, Exception):
                raise result
            return result
        with patch.object(models, "local", side_effect=local):
            return models.ask("local", self.content, cache=self.cache, parts=self.log, **kw)

    def test_nine_parts_with_every_kind_of_failure(self):
        def answer(prompt, n):
            if "FILE f2.py" in prompt and len(prompt) > 6500 and "continued" not in prompt:
                return models.Truncated("Antwort abgeschnitten")
            if "f3.py" in prompt:
                return ValueError("Antwort ohne Inhalt")
            if "f9.py" in prompt:
                return TimeoutError()
            return BAD if "f1.py" in prompt else OK
        result = self.ask(answer)
        self.assertEqual((result["complete"], result["findings"]), (False, BAD["findings"]))
        self.assertFalse(gate.valid_review(result))
        status = {}
        for entry in self.log:
            status.setdefault(entry["part"].split(".py")[0], []).append(entry["status"])
        self.assertEqual(status["f2"][0], "Antwort abgeschnitten")
        self.assertEqual(set(status["f2"][1:]), {"geprüft"})
        self.assertGreaterEqual(len(status["f2"]), 3)
        self.assertEqual((status["f3"], status["f9"]), (["Antwort ohne Inhalt"], ["Zeitlimit erreicht"]))
        self.assertNotIn("+line", json.dumps(self.log))                  # no source text in the report
        again = self.ask(lambda prompt, n: OK)                           # only what is open is asked again
        self.assertTrue(again["complete"])
        self.assertEqual(again["findings"], BAD["findings"])
        self.assertTrue(all(any(f in p for f in ("f2.py", "f3.py", "f9.py")) for p in self.prompts))

        self.prompts.clear()
        self.assertTrue(self.ask(lambda prompt, n: self.fail("all parts are done, also the halved one"))["complete"])
        for file in self.cache.glob("*.json"):                       # damaged files are asked again and replaced
            file.write_text('{"broken')
        self.assertTrue(self.ask(lambda prompt, n: OK)["complete"])
        self.assertTrue(self.ask(lambda prompt, n: self.fail("replaced by now"))["complete"])

    def test_time_limit_and_missing_gateway(self):
        self.assertFalse(self.ask(lambda prompt, n: OK, seconds=0)["complete"])
        self.assertEqual((self.prompts, len(self.log)), ([], 9))
        self.assertFalse(self.ask(lambda prompt, n: ConnectionRefusedError())["complete"])
        self.assertEqual((len(self.prompts), {e["status"] for e in self.log}), (1, {"Gateway nicht erreichbar"}))

    def test_full_disk_does_not_lose_the_running_review(self):
        with patch.object(models, "keep", side_effect=OSError("disk full")):
            result = self.ask(lambda prompt, n: BAD if n == 1 else OK)
        self.assertEqual((result["complete"], result["findings"]), (True, BAD["findings"]))
        self.assertEqual({e.get("not_kept") for e in self.log}, {"disk full"})

    def test_cloud_parts_that_are_done_cost_no_quota_again(self):
        content = "".join(f"{i:09d}\n" for i in range(models.CLOUD_CHARS // 5 + 1))      # three parts
        ask = lambda name="codex": models.ask(name, content, cache=self.cache)  # noqa: E731
        with patch.object(models, "subscription", side_effect=[OK, ValueError("usage limit")]) as run:
            self.assertRaises(ValueError, ask)
            run.side_effect = [BAD, OK]
            self.assertEqual(ask()["findings"], BAD["findings"])
            self.assertEqual(run.call_count, 4)
            run.side_effect = [OK]                              # a blocking answer is not kept, it is asked again
            self.assertEqual(ask()["findings"], [])
            run.side_effect = [OK, OK, OK]                      # the other reviewer has to look itself
            ask("claude")
            self.assertEqual(run.call_count, 8)
            run.side_effect = [HIGH]                            # does not block: kept, and still in the result
            again = lambda: models.ask("codex", "FILE high.py\n+x\n", cache=self.cache)  # noqa: E731
            self.assertEqual((again()["findings"], again()["findings"]), (HIGH["findings"], HIGH["findings"]))
            self.assertEqual(run.call_count, 9)

    def test_cloud_parts_name_their_files(self):
        files = [f"FILE f{n}.py\n" + f"+line {n}\n" * 6000 for n in range(6)] + ["FILE big.py\n" + "@@ -1 +1 @@\n+big\n" * 12000]
        with patch.object(models, "subscription", return_value=OK) as run:
            models.ask("codex", "".join(files))
        sent = [c.args[1].split("Schema: ", 1)[1].split("\n", 1)[1] for c in run.call_args_list]
        self.assertEqual(len(sent), 5)                          # small files share a part: 2 + 2 + 2, the big one needs two
        self.assertTrue(all(s.startswith("FILE ") for s in sent))
        self.assertTrue(all(len(s) <= models.CLOUD_CHARS + 200 for s in sent))
        for n in range(6):
            self.assertEqual([s.count(f"+line {n}\n") for s in sent if f"FILE f{n}.py\n" in s], [6000])
        self.assertEqual(sum(s.count("+big\n") for s in sent), 12000)

    def test_progress_names_who_is_at_work(self):
        clock = patch.object(models.time, "monotonic", side_effect=range(0, 1000, 7))
        clock.start()
        self.addCleanup(clock.stop)
        said, content = [], "".join(f"FILE f{n}\n" + "+x\n" * 40000 for n in range(2))
        with patch.object(models, "subscription", side_effect=[OK, ValueError("limit"), BAD]):
            with self.assertRaises(ValueError):
                models.ask("codex", content, cache=self.cache, say=said.append)
            self.assertEqual(said, ["Codex prüft Teil 1 von 2 …", "Codex prüft Teil 1 von 2: fertig nach 7 s, 0 Befunde", "Codex prüft Teil 2 von 2 …"])
            said.clear()
            models.ask("codex", content, cache=self.cache, say=said.append)
        self.assertEqual(said, ["Codex prüft Teil 1 von 2: schon geprüft, 0 Befunde", "Codex prüft Teil 2 von 2 …",
                                "Codex prüft Teil 2 von 2: fertig nach 7 s, 1 Befunde"])

    def test_nothing_to_review_is_no_review(self):
        with patch.object(models, "subscription", return_value=OK) as run:
            self.assertFalse(models.ask("codex", "")["complete"])
            run.assert_not_called()

    def test_reviewers_know_what_blocks(self):
        with patch.object(models, "subscription", return_value=OK) as run:
            models.ask("codex", "FILE a\n")
        for word in ("only critical blocks", "user data", "credentials", "gate be bypassed", "way back"):
            self.assertIn(word, run.call_args.args[1])

    def test_a_part_that_never_fits_ends(self):
        result = self.ask(lambda prompt, n: models.Truncated("Antwort abgeschnitten"))
        self.assertFalse(result["complete"])
        self.assertLess(len(self.prompts), 100)

    def test_split_keeps_everything_and_names_the_file(self):
        text = "FILE big.py\n" + "".join(f"@@ -{i} +{i} @@\n" + f"+{i}\n" * 900 for i in range(5)) + "+" + "y" * 25000 + "\n"
        parts = models.split("kurz: ausgenommen\n" + text + "FILE small.py\n+z\n", 5000)
        self.assertTrue(all("big.py" in t.split("\n", 1)[0] for w, t in parts if w.startswith("big.py")))
        body = "".join(t if "continued" not in t.split("\n", 1)[0] else t.split("\n", 1)[1] for _, t in parts)
        self.assertEqual(body, "kurz: ausgenommen\n" + text + "FILE small.py\n+z\n")

    def test_answers_of_the_gateway(self):
        def reply(**choice):
            return json.dumps({"choices": [choice] if choice else [], "usage": {"completion_tokens": 7}}).encode()
        good = {"content": "```json\n" + json.dumps(OK) + "\n```"}
        for raw, expected in ((reply(message=good, finish_reason="stop"), OK), (reply(message=good, finish_reason="length"), models.Truncated),
                              (reply(), ValueError), (reply(message={"content": "Hallo"}, finish_reason="stop"), ValueError),
                              (reply(message="Hallo"), ValueError), (b'{"choices": {"a": 1}}', ValueError), (b"[1]", ValueError)):
            with self.subTest(raw), patch.object(models.http.client, "HTTPConnection") as con:
                con.return_value.getresponse.return_value.status = 200
                con.return_value.getresponse.return_value.read.return_value = raw
                info = {}
                if isinstance(expected, dict):
                    self.assertEqual(models.local("x", 5, info), expected)
                    self.assertEqual(info, {"finish": "stop", "tokens": 7})
                else:
                    with self.assertRaises(ValueError) as e:
                        models.local("x", 5, info)
                    self.assertIs(type(e.exception), expected)


class InstallTests(unittest.TestCase):
    """scripts/launchd.sh with a fake launchctl: a job counts as installed only if launchd knows it."""
    def install(self, home, bootstrap, bootout=":"):
        bin_ = home / "bin"
        bin_.mkdir(exist_ok=True)
        (bin_ / "launchctl").write_text(f"""#!/bin/bash
case "$1" in
  bootout) {bootout}; [ -e "$HOME/stuck" ] || rm -f "$HOME/loaded";;
  bootstrap) n=$(cat "$HOME/n" 2>/dev/null || echo 0); echo $((n + 1)) > "$HOME/n"; {bootstrap};;
  print) [ -e "$HOME/hangs" ] && exit 1; [ -f "$HOME/loaded" ] || exit 113;;
esac
""")
        (bin_ / "sleep").write_text("#!/bin/bash\n")
        for f in bin_.iterdir():
            f.chmod(0o755)
        root = Path(gate.__file__).resolve().parents[2]
        (home / "n").unlink(missing_ok=True)
        return subprocess.run(["bash", "-c", f'. "{root}/scripts/launchd.sh"; launchd_install quality-weekly "{root}/ops/launchd/quality-weekly.plist.tmpl"'],
                              env={**os.environ, "HOME": str(home), "PATH": f"{bin_}:{os.environ['PATH']}"}, capture_output=True, text=True)

    def test_error_5_is_retried_and_a_failure_keeps_the_old_job(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            self.assertEqual(self.install(home, '[ "$n" -ge 2 ] && touch "$HOME/loaded" || exit 5').returncode, 0)
            plist = home / "Library/LaunchAgents/local-ai-platform.quality-weekly.plist"
            plist.write_text(plist.read_text() + "<!-- OLDJOB -->\n")
            p = self.install(home, 'grep -q OLDJOB "$3" && touch "$HOME/loaded" || exit 5')
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("previous version is active again", p.stderr)
            self.assertTrue((home / "loaded").exists())
            self.assertIn("OLDJOB", plist.read_text())
            self.assertNotEqual(self.install(home, "exit 0").returncode, 0)      # "successful", but the job is not there
            (home / "loaded").touch()
            (home / "stuck").touch()                                             # the old job does not go away
            before = plist.read_text()
            self.assertNotEqual(self.install(home, "exit 5").returncode, 0)      # must not pass for the new one
            self.assertEqual(plist.read_text(), before)
            (home / "stuck").unlink()
            # registered, but launchd does not answer for a while: afterwards the new job must not pass for the old one
            p = self.install(home, 'if grep -q OLDJOB "$3"; then [ -e "$HOME/loaded" ] || echo old > "$HOME/loaded"; '
                                   'else echo new > "$HOME/loaded"; touch "$HOME/hangs"; fi', 'rm -f "$HOME/hangs"')
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual((home / "loaded").read_text(), "old\n")
            self.assertIn("active again", p.stderr)
            (home / "hangs").touch()                                             # "print" fails for another reason: no proof
            self.assertNotEqual(self.install(home, 'touch "$HOME/loaded"').returncode, 0)
            self.assertEqual(plist.read_text(), before)


    def test_unconfirmed_first_installation_leaves_no_job(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            p = self.install(home, 'touch "$HOME/loaded" "$HOME/hangs"', 'rm -f "$HOME/hangs"')
            self.assertNotEqual(p.returncode, 0)
            self.assertFalse((home / "loaded").exists())
            self.assertEqual(list((home / "Library/LaunchAgents").iterdir()), [])
            p = self.install(home, 'touch "$HOME/loaded" "$HOME/hangs" "$HOME/stuck"', 'rm -f "$HOME/hangs"')
            self.assertIn("may still be registered", p.stderr)

    def test_failed_copy_back_is_no_success(self):
        """The job may still be registered, but its plist is gone: keep the copy and say so."""
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            self.assertEqual(self.install(home, 'touch "$HOME/loaded"').returncode, 0)
            plist = home / "Library/LaunchAgents/local-ai-platform.quality-weekly.plist"
            plist.write_text("OLDJOB")
            (home / "bin/cp").write_text('#!/bin/bash\n[ -e "$HOME/full" ] && exit 1; /bin/cp "$@"\n')
            p = self.install(home, 'touch "$HOME/full"; [ -e "$HOME/never" ] && touch "$HOME/loaded"; exit 5')
            self.assertNotEqual(p.returncode, 0)
            self.assertNotIn("active again", p.stderr)
            saved = Path(re.search(r"still in (.+)", p.stderr).group(1))
            self.addCleanup(shutil.rmtree, saved)
            self.assertEqual((saved / "local-ai-platform").read_text(), "OLDJOB")

    def test_job_under_the_old_label_survives_a_failure(self):
        for stuck in (False, True):
            with self.subTest(stuck=stuck), tempfile.TemporaryDirectory() as d:
                home = Path(d)
                agents = home / "Library/LaunchAgents"
                agents.mkdir(parents=True)
                root = Path(gate.__file__).resolve().parents[2]
                prefix = re.search(r'^LAUNCHD_OLD_PREFIX="(.+)"', (root / "scripts/launchd.sh").read_text(), re.M).group(1)
                old = agents / f"{prefix}.quality-weekly.plist"
                old.write_text("OLDJOB")
                (home / "loaded").touch()
                if stuck:
                    (home / "stuck").touch()
                p = self.install(home, 'grep -q OLDJOB "$3" && touch "$HOME/loaded" || exit 5')
                self.assertNotEqual(p.returncode, 0)
                self.assertEqual((old.read_text(), [f.name for f in agents.iterdir()], (home / "loaded").exists()), ("OLDJOB", [old.name], True))
                if not stuck:                          # the new plist cannot be removed: it would be loaded as well at the next login
                    (home / "bin/rm").write_text('#!/bin/bash\n[[ "$*" = *local-ai-platform.quality-weekly.plist ]] && [ -e "$HOME/n" ] && exit 1\n/bin/rm "$@"\n')
                    p = self.install(home, 'grep -q OLDJOB "$3" && touch "$HOME/loaded" || exit 5')
                    self.assertNotIn("active again", p.stderr)
                    saved = Path(re.search(r"still in (.+)", p.stderr).group(1))
                    self.addCleanup(shutil.rmtree, saved)


class ModelTests(unittest.TestCase):
    def test_chatgpt_auth_and_schema(self):
        def fake(cmd, **kwargs):
            if cmd[1] == "login":
                return subprocess.CompletedProcess(cmd, 0, "", "Logged in using ChatGPT")
            self.assertEqual(cmd[1], "exec")
            self.assertIn("--ignore-user-config", cmd)
            self.assertIn("read-only", cmd)
            self.assertIn("--output-schema", cmd)
            Path(cmd[cmd.index("--output-last-message") + 1]).write_text(json.dumps(OK))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(subprocess, "run", side_effect=fake):
            self.assertEqual(models.ask("codex", "review"), OK)

    def test_reason_of_an_outage_is_reported(self):
        """The exception only knows the exit code; a used-up limit is in the output."""
        def fake(cmd, **kwargs):
            if cmd[1] == "login":
                return subprocess.CompletedProcess(cmd, 0, "", "Logged in using ChatGPT")
            if cmd[1] == "auth":
                return subprocess.CompletedProcess(cmd, 0, json.dumps(dict(loggedIn=True, authMethod="claude.ai", subscriptionType="max")), "")
            raise subprocess.CalledProcessError(1, cmd, *(("", "ERROR: usage limit") if cmd[0] == "codex" else ('{"result": "usage limit"}', "")))
        for name in ("codex", "claude"):
            with patch.object(subprocess, "run", side_effect=fake), self.assertRaisesRegex(ValueError, "Exit 1: .*usage limit"):
                models.ask(name, "review")

    def test_claude_subscription_and_schema(self):
        def fake(cmd, **kwargs):
            if cmd[1] == "auth":
                value = dict(loggedIn=True, authMethod="claude.ai", subscriptionType="max")
            else:
                self.assertIn("--json-schema", cmd)
                self.assertEqual(cmd[cmd.index("--tools") + 1], "")
                value = dict(subtype="success", is_error=False, structured_output=OK)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(value), "")

        with patch.object(subprocess, "run", side_effect=fake):
            self.assertEqual(models.ask("claude", "review"), OK)

    def test_role_of_the_reviewed_commit(self):
        role = 'description = "Rolle aus dem Commit"\ndeveloper_instructions = "Check error handling, special"\n'
        with patch.object(models, "subscription", return_value=OK) as run:
            models.ask("codex", "review", role=role)
            self.assertIn("Rolle aus dem Commit", run.call_args.args[1])
            self.assertIn("special", run.call_args.args[1])
            with self.assertRaises(ValueError):                    # empty in the commit: not the one of the working tree
                models.ask("codex", "review", role="")
            with self.assertRaises(ValueError):                    # reworded: the reviewers would not get the criteria, and nobody would notice
                models.ask("codex", "review", role=role.replace("Check error handling", "Look at errors"))

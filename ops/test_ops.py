#!/usr/bin/env python3
"""Tests for the ops agents (no cluster, network or models).  python3 ops/test_ops.py"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ["AI_LANG"] = "en"   # CLI help/errors in the default language, whatever the user saved
import lib                                   # noqa: E402
from lib import FAIL, OK, WARN, Result, Update, version_kind  # noqa: E402
import agents.health as health               # noqa: E402
from agents.reporter import to_markdown      # noqa: E402
from agents.scout import heuristic           # noqa: E402
import agents.patch as patch                 # noqa: E402
import agents.scout as scout                 # noqa: E402

# never write state (change log, approvals, scout cache) to the real ops/state
_STATE_TMP = tempfile.TemporaryDirectory()
lib.STATE_DIR = Path(_STATE_TMP.name)


class TestVersions(unittest.TestCase):
    def test_kinds(self):
        self.assertIsNone(version_kind("v3.3.19", "v3.3.19"))
        self.assertIsNone(version_kind("0.13.5", "0.13.4"))
        self.assertEqual(version_kind("v3.3.8", "v3.3.19"), "patch")   # numeric, not alphabetical
        self.assertEqual(version_kind("v1.12.8", "v1.15.1"), "minor")
        self.assertEqual(version_kind("0.32.2", "1.0.0"), "major")
        self.assertEqual(version_kind("4.100.1,247138", "4.101.0,247714"), "minor")


def pod(name, phase="Running", ready=True, restarts=0, waiting=None, ns="argocd"):
    state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
    return {"metadata": {"namespace": ns, "name": name},
            "status": {"phase": phase, "containerStatuses": [{"name": "c", "ready": ready,
                                                              "restartCount": restarts, "state": state}]}}


class TestPodCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        lib.STATE_DIR = health.STATE_DIR = Path(self.tmp.name)   # state not in the real ops/state
        self._run = health.run

    def tearDown(self):
        health.run = self._run
        self.tmp.cleanup()

    def check(self, pods):
        def fake_run(cmd, **kw):
            return 0, json.dumps({"items": pods})
        health.run = fake_run
        r = Result("health")
        health.check_pods(r)
        return {c.name: c for c in r.checks}

    def test_crashloop_with_phase_running_is_fail(self):
        # exactly the mistake Holmes made: phase "Running", but the container in CrashLoopBackOff
        c = self.check([pod("repo", waiting="CrashLoopBackOff", ready=False)])
        self.assertEqual(c["Pods"].level, FAIL)
        self.assertIn("CrashLoopBackOff", c["Pods"].message)

    def test_healthy_and_succeeded_jobs(self):
        c = self.check([pod("a"), pod("job", phase="Succeeded", ready=False)])
        self.assertEqual(c["Pods"].level, OK)
        self.assertIn("1 Pods", c["Pods"].message)

    def test_new_restarts_since_last_run(self):
        self.check([pod("repo", restarts=5)])
        c = self.check([pod("repo", restarts=7)])
        self.assertEqual(c["Neustarts"].level, WARN)
        self.assertIn("+2", c["Neustarts"].message)


class TestMemPalacePatch(unittest.TestCase):
    """Backup/rollback of MemPalace against a temporary ~/.mempalace — no pipx, launchd or network."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / ".mempalace"
        (self.home / "palace").mkdir(parents=True)
        (self.home / "locks").mkdir()
        (self.home / "palace" / "chroma.sqlite3").write_text("v1-daten")
        (self.home / "locks" / "writer.lock").write_text("x")
        self.saved = {k: getattr(patch, k) for k in ("MEMPALACE_HOME", "BACKUP_DIR", "MEMPALACE_PY", "run",
                                                       "http_json")}
        patch.MEMPALACE_HOME, patch.BACKUP_DIR = self.home, root / "Backups"
        patch.MEMPALACE_PY = root / "python"          # only needs to exist
        patch.MEMPALACE_PY.write_text("")
        self.commands = []

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(patch, k, v)
        self.tmp.cleanup()

    def agent(self, install_ok=True, healthy_after_update=True, latest="3.13.0"):
        self.loaded = True

        def fake_run(cmd, **kw):
            self.commands.append(cmd)
            if cmd[0] == "launchctl":          # simulate service state: print = loaded?
                if cmd[1] in ("bootout", "bootstrap"):
                    self.loaded = cmd[1] == "bootstrap"
                return (0 if self.loaded else 113), ""
            if cmd[0] == "pipx" and cmd[-1] == f"mempalace=={latest}":
                (self.home / "palace" / "chroma.sqlite3").write_text("v2-migriert")   # new version migrates
                return (0, "") if install_ok else (1, "build failed")
            if "import mempalace" in " ".join(cmd):
                return 0, "3.12.0"
            return 0, ""
        patch.run = fake_run
        patch.http_json = lambda url, *a, **k: {"info": {"version": latest}}
        def fake_ok():   # healthy, unless the new version is installed (and not rolled back) and is meant to fail
            installed = [c[-1] for c in self.commands if c[0] == "pipx"]
            return (healthy_after_update or not installed or installed[-1] == "mempalace==3.12.0"), "detail"
        a = patch.PatchAgent("daily")
        a._mempalace_ok = fake_ok
        return a

    def checks(self, a):
        return {c.name: c for c in a.r.checks if c.area == "MemPalace"}

    def test_backup_excludes_locks_and_keeps_last_five(self):
        a = self.agent()
        patch.BACKUP_DIR.mkdir()
        for i in range(6):
            (patch.BACKUP_DIR / f"mempalace-2026-01-0{i + 1}_1000.tar.gz").write_text("alt")
        dest = a.backup_mempalace()
        import tarfile
        names = tarfile.open(dest).getnames()
        self.assertIn(".mempalace/palace/chroma.sqlite3", names)
        self.assertFalse([n for n in names if "/locks" in n])
        self.assertEqual(len(list(patch.BACKUP_DIR.glob("mempalace-2*.tar.gz"))), patch.KEEP_BACKUPS)

    def test_successful_update(self):
        a = self.agent()
        a.mempalace()
        c = self.checks(a)
        self.assertEqual(c["Backup"].level, OK)
        self.assertEqual(c["Update"].level, OK)
        self.assertNotIn(["pipx", "install", "--force", "--python", lib.MEMPALACE_PYTHON, "mempalace==3.12.0"],
                         self.commands)

    def test_failed_update_rolls_back_version_and_palace(self):
        a = self.agent(healthy_after_update=False)
        a.mempalace()
        c = self.checks(a)
        self.assertEqual(c["Update"].level, FAIL)
        self.assertIn(["pipx", "install", "--force", "--python", lib.MEMPALACE_PYTHON, "mempalace==3.12.0"],
                      self.commands)
        self.assertEqual((self.home / "palace" / "chroma.sqlite3").read_text(), "v1-daten",
                         "Palast muss aus dem Backup zurückkommen")
        self.assertTrue(list(self.home.parent.glob(".mempalace.broken-*")), "kaputter Stand bleibt zur Analyse")
        self.assertTrue(self.loaded, "Dienst muss am Ende wieder laufen")

    def test_no_update_still_backs_up(self):
        a = self.agent(latest="3.12.0")
        a.mempalace()
        c = self.checks(a)
        self.assertEqual(c["Backup"].level, OK)
        self.assertNotIn("Update", c)
        self.assertFalse([cmd for cmd in self.commands if cmd[0] == "pipx"])


class TestScoutHeuristic(unittest.TestCase):
    def test_security_and_breaking_together(self):
        h = heuristic("Fixed CVE-2026-1234. BREAKING CHANGE: removed old API")
        self.assertTrue(h["security"] and h["breaking"])
        self.assertIn("CVE-2026-1234", h["summary"])
        self.assertIn("Breaking", h["summary"])

    def test_nothing_special(self):
        h = heuristic("UI polish and minor fixes")
        self.assertFalse(h["security"] or h["breaking"])


class TestReporter(unittest.TestCase):
    def test_markdown_orders_by_severity(self):
        r = Result("health")
        r.add("A", "gut", OK, "ok")
        r.add("B", "schlecht", FAIL, "kaputt | mit Pipe")
        r.updates.append(Update("ArgoCD", "v3.3.8", "v3.3.19", "patch"))
        md = to_markdown([r], summary=None)
        self.assertIn("FAIL", md.splitlines()[0])
        self.assertLess(md.index("schlecht"), md.index("gut"))
        self.assertIn("kaputt / mit Pipe", md)          # a pipe would break the table
        self.assertIn("| ArgoCD | v3.3.8 | v3.3.19 | Patch |", md)


class TestRobustness(unittest.TestCase):
    """Crash of 2026-12-03: brew wrote a warning to stderr, run() appended it to the JSON → JSONDecodeError."""

    def test_run_stdout_only_keeps_json_parseable(self):
        cmd = """echo '{"formulae": []}'; echo 'Warning: something' >&2"""
        rc, out = lib.run(cmd, stderr=False)
        self.assertEqual(json.loads(out), {"formulae": []})
        rc, out = lib.run(cmd)                       # default: combined as before
        self.assertIn("Warning", out)

    def test_run_stdout_only_shows_stderr_on_failure(self):
        rc, out = lib.run("echo kaputt >&2; exit 3", stderr=False)
        self.assertEqual((rc, out), (3, "kaputt"))

    def test_brew_upgrade_keeps_running_interpreter(self):
        """Crash of 2026-12-10: brew upgraded python@3.15 and deleted the Cellar this process ran from."""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["brew", "outdated"]:
                return 0, json.dumps({"formulae": [{"name": "python@3.15"}], "casks": []})
            return 0, ""
        saved_run, saved_log = patch.run, patch.log_change
        patch.run, patch.log_change = fake_run, lambda *a, **k: None
        try:
            patch.PatchAgent("daily").brew()
        finally:
            patch.run, patch.log_change = saved_run, saved_log
        upgrade = next(c for c in calls if "upgrade" in c)
        self.assertIn("HOMEBREW_NO_INSTALL_CLEANUP=1", upgrade)
        self.assertLess(calls.index(["brew", "cleanup"]), calls.index(upgrade))

    def test_crashing_check_becomes_warning(self):
        names = ("check_docker_k8s", "check_memory_disk", "check_ai_stack", "check_secrets", "check_repo")
        saved = {n: getattr(health, n) for n in names}
        def boom(r):
            raise ValueError("Extra data")
        boom.__name__ = "check_repo"
        for n in names[:-1]:
            setattr(health, n, lambda r: False)   # other checks silent (no real Mac access in the test)
        health.check_repo = boom
        try:
            r = health.run_health(with_updates=False)
        finally:
            for n, f in saved.items():
                setattr(health, n, f)
        crashed = [c for c in r.checks if c.name == "check_repo"]
        self.assertEqual(len(crashed), 1)
        self.assertEqual(crashed[0].level, WARN)
        self.assertIn("Extra data", crashed[0].message)


class TestScoutDecision(unittest.TestCase):
    """Minor/major versions: automatic only after a model assessment with no impact on this setup."""

    def setUp(self):
        self.saved = {k: getattr(scout, k) for k in ("release_notes", "ai_assessment", "setup_context")}
        scout.release_notes = lambda *a: "## v1.15.0\nNew feature."
        scout.setup_context = lambda c: "Setup"
        lib.save_state("scout", {})

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(scout, k, v)

    def test_heuristic_minor_is_not_reported_as_clean(self):
        self.assertIn("nicht vom Modell geprüft", heuristic("New feature.", "minor")["summary"])
        self.assertEqual(heuristic("New feature.", "patch")["summary"], "keine Auffälligkeiten")

    def test_heuristic_not_cached_model_result_cached(self):
        u = Update("ingress-nginx", "v1.12.8", "v1.15.1", "minor")
        scout.ai_assessment = lambda *a: None                 # Modell aus
        self.assertEqual(scout.assess(u)["source"], "Stichwortsuche")
        self.assertEqual(lib.load_state("scout"), {})           # provisional only
        model = {"security": False, "breaking": True, "affects_setup": False, "summary": "s", "source": "Daily-Modell"}
        scout.ai_assessment = lambda *a: model                # model running → re-assessed and cached
        self.assertEqual(scout.assess(u), model)
        scout.ai_assessment = lambda *a: self.fail("nicht erneut fragen")
        self.assertEqual(scout.assess(u), model)

    def test_release_notes_prefer_dot_zero_over_backports(self):
        tags = ["v1.15.1", "v1.14.5", "v1.13.9", "v1.15.0", "v1.14.0", "v1.13.0", "v1.12.9", "v1.12.8"]
        saved_run, saved_rn = scout.run, self.saved["release_notes"]
        scout.run = lambda *a, **k: (0, json.dumps([{"tag": "controller-" + t, "body": "x"} for t in tags]))
        try:
            notes = saved_rn("kubernetes/ingress-nginx", "controller-v", "v1.12.8", "v1.15.1")
        finally:
            scout.run = saved_run
        got = [l[3:] for l in notes.splitlines() if l.startswith("## ")]
        # 1.12.9 (patch of the installed line) stays, 1.13.9/1.14.5 (backports in between) are dropped
        self.assertEqual(got, ["controller-v1.12.9", "controller-v1.13.0", "controller-v1.14.0", "controller-v1.15.0",
                               "controller-v1.15.1"])

    def test_auto_ok(self):
        m = {"source": "Daily-Modell", "affects_setup": False}
        self.assertTrue(scout.auto_ok(m))
        self.assertFalse(scout.auto_ok({**m, "affects_setup": True}))
        self.assertFalse(scout.auto_ok({**m, "affects_setup": None}))
        self.assertFalse(scout.auto_ok({"source": "Stichwortsuche", "affects_setup": False}))
        self.assertFalse(scout.auto_ok(None))


class TestK8sUpdates(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(patch, k) for k in ("k8s_versions", "assess")}
        lib.save_state("pending", {})
        self.applied = []

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(patch, k, v)

    def agent(self, assessment, apply_ok=True, current="v1.12.7"):
        patch.k8s_versions = lambda name: (current, ["v1.15.1", "v1.15.0", "v1.12.8", "v1.12.7"])
        patch.assess = lambda u: assessment
        a = patch.PatchAgent("daily")
        def fake_apply(name, cur, target, trigger, ass=None):
            self.applied.append((cur, target, trigger))
            return apply_ok
        a._k8s_apply = fake_apply
        return a

    def test_auto_when_model_says_setup_unaffected(self):
        a = self.agent({"source": "Daily-Modell", "affects_setup": False, "summary": "ok"})
        a.k8s_component("ingress-nginx")
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "auto")])   # straight to the newest, no separate patch
        self.assertEqual(lib.pending_approvals(), {})

    def test_queued_when_setup_affected_but_patch_still_applied(self):
        a = self.agent({"source": "Daily-Modell", "affects_setup": True, "summary": "Annotation entfernt"})
        a.k8s_component("ingress-nginx")
        self.assertEqual(self.applied, [("v1.12.7", "v1.12.8", "auto")])
        item = lib.pending_approvals()["ingress-nginx"]
        self.assertEqual(item["target"], "v1.15.1")
        self.assertIn("Annotation entfernt", item["reason"])

    def test_queued_without_model(self):
        a = self.agent(heuristic("x", "minor"))
        a.k8s_component("ingress-nginx")
        self.assertIn("nicht vom Modell", lib.pending_approvals()["ingress-nginx"]["reason"])

    def test_failed_auto_update_is_queued(self):
        a = self.agent({"source": "Daily-Modell", "affects_setup": False, "summary": ""}, apply_ok=False)
        a.k8s_component("ingress-nginx")
        self.assertIn("zurückgerollt", lib.pending_approvals()["ingress-nginx"]["reason"])

    def test_dry_run_changes_nothing(self):
        a = self.agent({"source": "Daily-Modell", "affects_setup": True, "summary": ""})
        a.dry_run = True
        a.k8s_component("ingress-nginx")
        self.assertEqual((self.applied, lib.pending_approvals()), ([], {}))

    def test_approve_applies_and_unqueues(self):
        a = self.agent({"source": "Daily-Modell", "affects_setup": True, "summary": ""})
        a.k8s_component("ingress-nginx")
        self.applied.clear()
        b = self.agent(None)
        self.assertTrue(b.approve("ingress-nginx"))
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "freigegeben")])
        self.assertEqual(lib.pending_approvals(), {})


class TestChangeLog(unittest.TestCase):
    def test_log_and_filter(self):
        (lib.STATE_DIR / "changes.jsonl").unlink(missing_ok=True)
        lib.log_change("ArgoCD", "v3.6.4", "v3.7.0", "auto", "ok", "", {"summary": "s", "source": "Daily-Modell"})
        entries = lib.load_changes()
        self.assertEqual(entries[0]["assessment"]["summary"], "s")
        self.assertEqual(lib.load_changes(since="9999"), [])


class TestGitOps(unittest.TestCase):
    """Commit/push/revert in a real throwaway repo with its own remote (never in the real mac-setup)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote, self.repo = root / "remote.git", root / "repo"
        sh = lambda *c, cwd=root: lib.subprocess.run(c, cwd=cwd, check=True, capture_output=True)  # noqa: E731
        sh("git", "init", "-q", "--bare", "-b", "main", str(self.remote))
        sh("git", "clone", "-q", str(self.remote), str(self.repo))
        for k, v in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
            sh("git", "config", k, v, cwd=self.repo)
        self.values = self.repo / "values.yaml"
        self.values.write_text("image: ghcr.io/open-webui/open-webui:0.13.5\n")
        sh("git", "add", ".", cwd=self.repo)
        sh("git", "commit", "-q", "-m", "init", cwd=self.repo)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.repo)
        sh("git", "branch", "-q", "--set-upstream-to=origin/main", cwd=self.repo)
        self.saved = lib.REPO_DIR
        lib.REPO_DIR = self.repo

    def tearDown(self):
        lib.REPO_DIR = self.saved
        self.tmp.cleanup()

    def remote_head_file(self):
        return lib.subprocess.run(["git", "--git-dir", str(self.remote), "show", "main:values.yaml"],
                                  capture_output=True, text=True).stdout

    def test_set_image(self):
        self.assertEqual(patch.set_webui_image("image: ghcr.io/open-webui/open-webui:v0.13.5", "0.14.0"),
                         "image: ghcr.io/open-webui/open-webui:0.14.0")

    def test_push_then_revert(self):
        ok, commit = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        self.assertTrue(ok, commit)
        self.assertIn("0.14.0", self.remote_head_file())
        ok, rev = lib.gitops_revert(commit, "revert: x")
        self.assertTrue(ok, rev)
        self.assertIn("0.13.5", self.remote_head_file())

    def test_push_failure_leaves_repo_as_before(self):
        other = self.repo / "notes.txt"
        other.write_text("eigene Arbeit")                      # someone else's uncommitted file stays untouched
        lib.subprocess.run(["git", "remote", "set-url", "--push", "origin", "/nicht/da"], cwd=self.repo)
        head = lib.git("rev-parse", "HEAD")[1]
        ok, why = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        self.assertFalse(ok)
        self.assertIn("push", why)
        self.assertEqual(lib.git("rev-parse", "HEAD")[1], head)
        self.assertIn("0.13.5", self.values.read_text())
        self.assertEqual(other.read_text(), "eigene Arbeit")

    def test_hook_failure_logs_full_output(self):
        hook = self.repo / ".git" / "hooks" / "pre-push"
        hook.write_text("#!/bin/sh\necho '▸ Gateway-Tests   ✓'\necho '▸ Ops-Tests       ✗'\n"
                        "echo 'AssertionError: Grund steht hier'\necho '✗ Push abgebrochen.'\nexit 1\n")
        hook.chmod(0o755)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            ok, why = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        self.assertFalse(ok)
        self.assertIn("Hook-Prüfung fehlgeschlagen: Ops-Tests", why)
        self.assertNotIn("Push abgebrochen", why)
        self.assertIn("AssertionError: Grund steht hier", err.getvalue())   # full output lands in the log
        self.assertIn("0.13.5", self.values.read_text())

    def test_scheduled_push_does_not_publish_unreviewed_work(self):
        before = lib.git("rev-parse", "origin/main")[1]
        self.assertEqual(lib.git("commit", "-qm", "unpublished", "--allow-empty")[0], 0)
        self.assertFalse(lib.gitops_push(self.values, lambda t: t + "x", "auto")[0])
        self.assertEqual(lib.git("rev-parse", "origin/main")[1], before)

    def test_staged_target_is_not_published(self):
        self.values.write_text("manual edit")
        self.assertEqual(lib.git("add", "values.yaml")[0], 0)
        self.assertFalse(lib.gitops_push(self.values, lambda t: t + "x", "auto")[0])
        self.assertEqual(lib.git("show", ":values.yaml")[1], "manual edit")

    def test_refuses_dirty_values(self):
        self.values.write_text("image: von Hand geändert\n")
        ok, why = lib.gitops_push(self.values, lambda t: t + "x", "chore: x")
        self.assertFalse(ok)
        self.assertIn("uncommittete", why)
        self.assertEqual(self.values.read_text(), "image: von Hand geändert\n")


class TestAutoSchedule(unittest.TestCase):
    """--auto: due if no run since the most recent scheduled time (minus 1 h lead)."""
    WEEKLY = {"Hour": 10, "Minute": 0, "Weekday": 0}   # Sunday 10:00, as in the launchd plist
    DAILY = {"Hour": 9, "Minute": 30}

    def due(self, cal, last, now):
        import ops as ops_main
        from datetime import datetime
        ts = datetime.fromisoformat(last).timestamp() if last else None
        return ops_main.is_due(cal, ts, datetime.fromisoformat(now))[0]

    def test_manual_midweek_run_does_not_skip_sunday(self):   # the bug of 06.12.2026
        self.assertTrue(self.due(self.WEEKLY, "2026-12-02T20:31", "2026-12-06T10:00"))

    def test_weekly_not_repeated_at_login_after_sunday_run(self):
        self.assertFalse(self.due(self.WEEKLY, "2026-12-06T10:05", "2026-12-08T08:00"))

    def test_weekly_missed_sunday_caught_up_at_login(self):
        self.assertTrue(self.due(self.WEEKLY, "2026-11-29T10:00", "2026-12-07T08:00"))

    def test_sunday_before_slot_refers_to_last_week(self):
        self.assertFalse(self.due(self.WEEKLY, "2026-11-29T10:00", "2026-12-06T08:00"))

    def test_daily_login_catch_up_skips_930(self):
        self.assertFalse(self.due(self.DAILY, "2026-12-08T09:00", "2026-12-08T09:30"))

    def test_late_catch_up_does_not_skip_next_morning(self):
        self.assertTrue(self.due(self.DAILY, "2026-12-07T22:00", "2026-12-08T09:30"))

    def test_never_run(self):
        self.assertTrue(self.due(self.DAILY, None, "2026-12-08T09:30"))

    def test_plists_have_schedules(self):
        from status import schedule
        self.assertEqual(schedule("daily"), self.DAILY)


class TestTestedVersions(unittest.TestCase):
    """ops versions: compare and record the tested version set."""
    def run_main(self, now, write, path):
        from agents import versions
        orig, versions.installed = versions.installed, lambda: now
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                return versions.main(write=write, path=path)
        finally:
            versions.installed = orig

    def test_write_then_drift(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "versions.json"
            self.assertEqual(self.run_main({"a": "1.0"}, False, path), 1)      # nothing recorded yet
            self.assertEqual(self.run_main({"a": "1.0"}, True, path), 0)
            self.assertEqual(self.run_main({"a": "1.1"}, False, path), 1)
            self.assertEqual(json.loads(path.read_text()), {"a": "1.0"})       # comparing never writes

    def test_moving_or_unknown_version_is_not_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "versions.json"
            for bad in ("latest", ""):
                self.assertEqual(self.run_main({"a": "1.0", "b": bad}, True, path), 1)
                self.assertFalse(path.exists())


class TestReleaseChannel(unittest.TestCase):
    """agents/release.py against a throwaway repo; ArgoCD, pods and components are faked."""
    def setUp(self):
        from agents import release
        self.release = release
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.remote, self.repo = base / "remote.git", base / "repo"
        self.sh("git", "init", "-q", "--bare", "-b", "main", str(self.remote), cwd=base)
        self.sh("git", "clone", "-q", str(self.remote), str(self.repo), cwd=base)
        for k, v in (("user.email", "t@example.org"), ("user.name", "t")):
            self.sh("git", "config", k, v)
        (self.repo / "charts/open-webui").mkdir(parents=True)
        self.revision, self.healthy, self.webui, self.log, self.component_fails = "main", True, "0.14.0", [], False
        self.saved = [(lib, "REPO_DIR", lib.REPO_DIR)] + [(release, n, getattr(release, n)) for n in (
            "argo_revision", "set_argo_revision", "apps_ready", "argo_app", "_image_tag", "log_change", "approved")]
        release.approved = lambda sha: True
        self.restored, self.backup_ok = [], True
        lib.REPO_DIR = self.repo
        release.argo_revision = lambda: self.revision
        release.set_argo_revision = self.set_revision
        release.apps_ready = lambda commit, webui: self.healthy
        release.argo_app = lambda n: {"sync": "Synced", "health": "Healthy", "revision": "x"}
        release._image_tag = lambda ns, d: self.webui
        release.log_change = lambda *a, **k: self.log.append(a)
        lib.save_state("release", {})

    def tearDown(self):
        for obj, name, value in self.saved:
            setattr(obj, name, value)
        self.tmp.cleanup()

    def sh(self, *cmd, cwd=None):
        lib.subprocess.run(cmd, cwd=cwd or self.repo, check=True, capture_output=True)

    def set_revision(self, rev):
        self.log.append(("revision", rev))
        self.revision = rev
        return True, ""

    def tag(self, name, webui="0.14.3", chart=None, pins=True):
        (self.repo / "charts/open-webui/values.yaml").write_text(f"image: x/open-webui/open-webui:{chart or webui} # {name}\n")
        vf = self.repo / "versions.json"
        vf.write_text(json.dumps({"open-webui": webui, "n": name})) if pins else vf.unlink(missing_ok=True)
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", name)
        self.sh("git", "tag", "-a", name, "-m", name)
        self.sh("git", "push", "-q", "origin", "HEAD:main", "--tags")

    def sync(self, dry_run=False, retry=True):
        a = patch.PatchAgent("daily", dry_run=dry_run, channel="release", retry_failed=retry)
        a.k8s_ready, a.backup_webui_db = (lambda: True), (lambda: Path("webui.db") if self.backup_ok else None)
        a.restore_webui_db = lambda path: (self.restored.append((self.revision, path.name)), (True, path.name))[1]
        a.wait = lambda check, *x: check()
        def components(pins):
            self.log.append(("components", pins["n"]))
            if self.component_fails:
                a.r.add("mlx-lm", "Update", FAIL, "kaputt")
        a.pinned_components = components
        a.brew = a.docker_desktop = lambda: self.fail("release channel must not update unpinned software")
        return a.run()

    def head_tag(self):
        return lib.git("describe", "--tags", "--exact-match")[1]

    def test_newest_is_numeric_and_ignores_prereleases(self):
        self.assertEqual(self.release.newest(["v1.9.0", "v1.10.0", "v2.0.0-rc1", "x", "v1.2"]), "v1.10.0")
        self.assertEqual(self.release.newest([]), "")

    def test_missing_approval_blocks_before_any_cluster_change(self):
        self.tag("v1.0.0")
        expected = lib.git("rev-parse", "HEAD")[1]
        seen = []
        self.release.approved = lambda sha: seen.append(sha) or False
        self.assertEqual(self.sync().level, FAIL)
        self.assertEqual(seen, [expected])
        self.assertEqual((self.revision, self.log, self.restored), ("main", [], []))

    def test_local_only_tag_is_not_a_release(self):
        self.tag("v1.0.0")
        self.sh("git", "tag", "v2.0.0")
        self.assertEqual(self.sync().level, FAIL)
        self.assertEqual((self.revision, self.log), ("main", []))

    def test_moves_to_newest_release(self):
        self.tag("v1.0.0")
        self.tag("v1.1.0")
        self.sh("git", "checkout", "-q", "v1.0.0")
        r = self.sync()
        self.assertEqual((r.level, self.revision, self.head_tag()), (OK, "v1.1.0", "v1.1.0"))
        self.log.clear()
        self.assertEqual(self.sync().level, OK)            # second run: components compared, nothing switched
        self.assertEqual(self.log, [("components", "v1.1.0")])

    def test_switch_is_logged_even_on_the_same_commit(self):
        self.tag("v1.1.0")                                 # HEAD is already this commit
        self.sync()
        self.assertIn("ok", [e[4] for e in self.log if e[0] == "Release"])

    def test_dry_run_changes_nothing(self):
        self.tag("v1.1.0")
        r = self.sync(dry_run=True)
        self.assertEqual(self.revision, "main")
        self.assertIn("main → v1.1.0", r.actions[0])

    def test_unhealthy_goes_back_and_is_not_retried_by_schedule(self):
        self.tag("v1.0.0")
        self.sync()
        self.tag("v1.1.0")
        self.sh("git", "checkout", "-q", "v1.0.0")
        self.healthy = False
        self.assertEqual(self.sync().level, FAIL)
        self.assertEqual((self.revision, self.head_tag()), ("v1.0.0", "v1.0.0"))
        self.assertNotIn(("components", "v1.1.0"), self.log)
        self.healthy = True
        self.assertEqual(self.sync(retry=False).level, WARN)
        self.assertEqual(self.revision, "v1.0.0")
        self.assertEqual(self.sync().level, OK)            # by hand
        self.assertEqual(self.revision, "v1.1.0")

    def test_database_is_restored_only_if_webui_changed(self):
        self.healthy = False
        self.tag("v1.1.0", webui="0.14.0")                 # same Open WebUI: keep what users wrote meanwhile
        self.sync()
        self.assertEqual(self.restored, [])
        self.tag("v1.2.0", webui="0.14.3")
        self.sync()
        self.assertEqual(self.restored, [("main", "webui.db")])   # after the applications went back

    def test_failed_backup_changes_nothing_and_is_retried(self):
        self.tag("v1.1.0")
        self.backup_ok = False
        self.assertEqual(self.sync().level, FAIL)
        self.assertEqual((self.revision, self.log), ("main", []))
        self.backup_ok = True
        self.assertEqual(self.sync(retry=False).level, OK)

    def test_failed_component_also_takes_the_apps_back(self):
        self.tag("v1.1.0")
        self.component_fails = True
        self.assertEqual(self.sync().level, FAIL)
        self.assertEqual(self.revision, "main")

    def test_unusable_releases_change_nothing(self):
        self.assertEqual(self.sync().level, lib.INFO)      # no release at all
        self.tag("v1.0.0", pins=False)
        self.assertEqual(self.sync().level, WARN)
        self.tag("v1.1.0", chart="0.13.0")                 # chart and versions.json disagree
        self.assertEqual(self.sync().level, FAIL)
        self.tag("v1.2.0")
        self.webui = "0.15.0"                              # installed is newer: the database may be migrated
        self.assertEqual(self.sync().level, WARN)
        self.assertEqual((self.revision, self.log), ("main", []))

    def test_moved_tag_is_refused(self):
        self.tag("v1.0.0")
        self.sync()
        self.sh("git", "--git-dir", str(self.remote), "tag", "-d", "v1.0.0")
        other = Path(self.tmp.name) / "other"
        self.sh("git", "clone", "-q", str(self.remote), str(other), cwd=self.tmp.name)
        self.sh("git", "-c", "user.name=x", "-c", "user.email=x@example.org", "commit", "-q", "--allow-empty", "-m", "evil", cwd=other)
        self.sh("git", "tag", "v1.0.0", cwd=other)
        self.sh("git", "push", "-q", "origin", "v1.0.0", cwd=other)
        self.log.clear()
        self.assertEqual(self.sync().level, WARN)
        self.assertEqual(self.log, [])

    def test_local_changes_stop_the_run(self):
        self.tag("v1.0.0")
        (self.repo / "versions.json").write_text("{}")
        self.assertEqual(self.sync().level, WARN)
        self.assertEqual(self.revision, "main")

    def test_pinned_components_never_look_upstream(self):
        a = patch.PatchAgent("daily")
        a.pins = {"mlx-lm": "1.2.3"}
        saved, patch.http_json = patch.http_json, lambda *x, **k: self.fail("asked PyPI")
        try:
            self.assertEqual((a._wanted("mlx-lm"), a._wanted("mempalace")), ("1.2.3", ""))
        finally:
            patch.http_json = saved


class TestClusterSelection(unittest.TestCase):
    def test_kubectl_always_names_the_cluster(self):
        seen = []
        saved, lib.subprocess.run = lib.subprocess.run, lambda cmd, **k: seen.append(cmd) or \
            lib.subprocess.CompletedProcess(cmd, 0, "", "")
        try:
            lib.run(["kubectl", "get", "pods"])
            lib.run(["git", "status"])
        finally:
            lib.subprocess.run = saved
        self.assertEqual(seen, [["kubectl", *lib.ENVIRONMENT.kubectl, "get", "pods"], ["git", "status"]])
        self.assertIn("--context", seen[0])

    def test_no_kubectl_in_shell_strings(self):   # those would bypass the check above
        for path in lib.OPS_DIR.rglob("*.py"):
            if not path.name.startswith("test_"):
                self.assertNotRegex(path.read_text(), r"run\(f?[\"']kubectl", path.name)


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

    def script(self, text):
        exec(compile(text.replace(self.db.DATA, str(self.data)).replace("/tmp/webui-backup.db", str(self.data / "copy.db")), "pod", "exec"), {})

    def rows(self, name):
        with contextlib.closing(self.sqlite3.connect(self.data / name)) as c:
            return [r[0] for r in c.execute("select x from t")]

    def live(self):
        c = self.sqlite3.connect(self.data / "webui.db")
        c.execute("pragma journal_mode=wal")
        c.execute("pragma wal_autocheckpoint=0")
        c.execute("create table if not exists t(x)")
        return c

    def test_backup_contains_writes_still_in_the_wal(self):
        c = self.live()
        c.execute("insert into t values ('new chat')")
        c.commit()
        self.script(self.db.BACKUP_PY)
        self.assertEqual(self.rows("copy.db"), ["new chat"])
        self.assertTrue(self.db.intact(self.data / "copy.db"))
        c.close()

    def test_restore_replaces_and_keeps_the_failed_one(self):
        with contextlib.closing(self.live()) as c:
            c.execute("insert into t values ('good')")
            c.commit()
        self.script(self.db.BACKUP_PY)
        (self.data / "copy.db").rename(self.data / "webui.db.restore")
        with contextlib.closing(self.live()) as c:
            c.execute("update t set x = 'migrated'")
            c.commit()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.script(self.db.RESTORE_PY)
        self.assertEqual(out.getvalue(), "restored\n")
        self.assertEqual((self.rows("webui.db"), self.rows("webui.db.failed")), (["good"], ["migrated"]))

    def test_webui_is_always_started_again(self):
        c = self.live()
        c.close()
        calls = []
        def fake(cmd, **k):
            calls.append(" ".join(cmd))
            return (1, "boom") if " run " in calls[-1] else (0, "")
        saved = self.db.run, self.db.time.sleep, self.db.argo_refresh
        self.db.run, self.db.time.sleep, self.db.argo_refresh = fake, (lambda s: None), (lambda n: None)
        try:
            ok, why = self.db.restore(self.data / "webui.db")
        finally:
            self.db.run, self.db.time.sleep, self.db.argo_refresh = saved
        self.assertEqual((ok, why), (False, "boom"))
        self.assertTrue(any("--replicas=1" in c for c in calls))
        self.assertTrue(calls[-1].endswith("skip-reconcile-"))

    def test_prune_spares_backups_named_by_hand(self):
        names = [f"webui-2026-12-{d:02}_0930.db" for d in range(1, 8)] + ["webui-2026-12-01_0800-before-x.db"]
        for n in names:
            (self.data / n).touch()
        self.db.prune(self.data)
        self.assertEqual(sorted(p.name for p in self.data.iterdir()), sorted(names[2:]))

    def test_broken_backup_touches_nothing(self):
        bad = self.data / "bad.db"
        bad.write_bytes(b"x" * 5000)
        saved, self.db.run = self.db.run, lambda *a, **k: self.fail("must not touch the cluster")
        try:
            self.assertFalse(self.db.restore(bad)[0])
        finally:
            self.db.run = saved


class TestWatch(unittest.TestCase):
    """ops-watch: missed runs are reported, a Mac that was off is not."""
    def setUp(self):
        import plistlib
        import watch
        from datetime import datetime
        self.watch, self.at = watch, datetime.fromisoformat
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.agents, self.repo = root / "agents", root / "repo"
        self.agents.mkdir()
        (self.repo / "ops/state").mkdir(parents=True)
        (self.repo / "environment.json").write_text('{"name": "prod"}')
        (self.agents / "local-ai-platform.ops-daily-prod.plist").write_bytes(plistlib.dumps(
            {"WorkingDirectory": str(self.repo), "StartCalendarInterval": {"Hour": 10, "Minute": 30}}))
        self.state = {}

    def tearDown(self):
        self.tmp.cleanup()

    def ran(self, when):
        (self.repo / "ops/state/lastrun.json").write_text(json.dumps({"daily": self.at(when).timestamp()}))

    def ticks(self, *times):
        sent = []
        for t in times:
            messages, self.state = self.watch.check(self.watch.dailies(self.at(t), self.agents), self.state)
            sent += messages
        return sent

    def test_quiet_while_runs_happen(self):
        self.ran("2026-12-20T10:31")
        self.assertEqual(self.ticks(*[f"2026-12-21T{h:02}:00" for h in range(0, 11)]), [])   # next slot is 10:30
        self.assertEqual(self.state, {})

    def test_missed_run_is_reported_once_per_day(self):
        self.ran("2026-12-20T10:31")
        self.assertEqual(self.ticks("2026-12-21T10:45", "2026-12-21T11:15", "2026-12-21T11:45"), [])
        sent = self.ticks("2026-12-21T12:15", "2026-12-21T12:45", "2026-12-21T13:15")
        self.assertEqual(len(sent), 1)
        self.assertIn("prod: seit 20.12. 10:31", sent[0])
        self.assertEqual(len(self.ticks("2026-12-22T09:00", "2026-12-22T10:45", "2026-12-22T11:15")), 1)

    def test_mac_was_off_for_days(self):
        self.ran("2026-12-10T10:31")
        self.assertEqual(self.ticks("2026-12-21T08:30"), [])   # first tick after login, the catch-up is still running
        self.ran("2026-12-21T08:40")
        self.assertEqual(self.ticks("2026-12-21T09:00", "2026-12-21T10:00"), [])
        self.assertEqual(self.state, {})

    def test_never_run_and_broken_state(self):
        (self.repo / "ops/state/lastrun.json").write_text("{")
        sent = self.ticks(*["2026-12-21T12:00"] * 4)
        self.assertIn("noch nie", sent[0])

    def test_runs_on_the_system_python_without_the_agents(self):
        """/usr/bin/python3 is older; it must neither need newer syntax nor import the agents."""
        import ast
        tree = ast.parse(Path(self.watch.__file__).read_text(), feature_version=(3, 9))
        names = {n.module if isinstance(n, ast.ImportFrom) else a.name for n in ast.walk(tree)
                 if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        self.assertEqual(names - {"__future__", "json", "plistlib", "subprocess", "sys", "dataclasses", "datetime", "pathlib"}, set())


class TestHostLock(unittest.TestCase):
    def test_second_run_waits_or_gives_up(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "host.lock"
            first = lib.Lock(path)
            first.__enter__()
            with self.assertRaises(SystemExit), lib.Lock(path):
                pass
            threading.Timer(0.3, first.__exit__).start()
            with lib.Lock(path, wait=0.2 + 5):
                pass


class TestNoPersonalPaths(unittest.TestCase):
    """The platform runs from any checkout: no user name, home path, checkout path or repo owner in code or manifests."""
    # README (badges, clone URL), the personal reference ~/.zshrc and docs/ may name them
    EXEMPT = ("README.md", "LICENSE", ".gitignore", "dotfiles/", "docs/", "ops/test_ops.py")

    def test_repo_files(self):
        import re as _re
        from lib import REPO_DIR
        bad = _re.compile(r"/Users/[a-z]|com\.yavuz\.|yavuzselim28|(?:~|\$HOME)/mac-setup")
        rc, out = lib.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=REPO_DIR)
        self.assertEqual(rc, 0, out)
        hits = []
        for name in out.splitlines():
            path = REPO_DIR / name
            if name.startswith(self.EXEMPT) or not path.is_file():
                continue
            text = path.read_text(errors="ignore")
            hits += [f"{name}:{i}" for i, line in enumerate(text.splitlines(), 1) if bad.search(line)]
        # the migration in launchd.sh names the old label prefix in a comment
        self.assertEqual([h for h in hits if not h.startswith("scripts/launchd.sh:")], [])

    def test_plists_render(self):
        import plistlib
        import subprocess
        from lib import REPO_DIR
        for tmpl in ("memory/mempalace.plist.tmpl", "ops/launchd/ops-daily.plist.tmpl", "ops/launchd/ops-watch.plist.tmpl"):
            out = subprocess.run(["bash", "-c", '. "$0/scripts/launchd.sh"; launchd_render "$0/$1"', str(REPO_DIR), tmpl],
                                 capture_output=True, check=True).stdout
            plist = plistlib.loads(out)
            self.assertTrue(plist["Label"].startswith("local-ai-platform."))
            self.assertNotIn(b"@HOME@", out)
            self.assertNotIn(b"@REPO@", out)
            self.assertNotIn(b"@NAME@", out)


class TestPatchModes(unittest.TestCase):
    """One daily run updates everything (no separate Sunday run since 2026-12-14)."""
    def calls(self, k8s=True):
        a = patch.PatchAgent("daily", dry_run=True)
        seen = []
        for name in ("brew", "docker_desktop", "openwebui", "kubernetes", "mlxlm", "mempalace"):
            setattr(a, name, lambda n=name: seen.append(n))
        orig_ready, orig_run = patch.k8s_ready, patch.run
        patch.k8s_ready, patch.run = (lambda: k8s), (lambda *x, **k: (0, ""))
        try:
            a.run()
        finally:
            patch.k8s_ready, patch.run = orig_ready, orig_run
        return seen, a.r

    def test_daily_runs_everything(self):
        self.assertEqual(self.calls()[0], ["brew", "docker_desktop", "openwebui", "kubernetes", "mlxlm", "mempalace"])

    def test_without_k8s_skips_k8s_parts_as_info(self):
        seen, r = self.calls(k8s=False)
        self.assertEqual(seen, ["brew", "docker_desktop", "mlxlm", "mempalace"])
        self.assertEqual(r.level, lib.INFO)

    def test_docker_desktop_never_via_brew(self):
        """2026-12-14: the cask needs sudo; brew quit Docker anyway and every pod restarted."""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["brew", "outdated"]:
                return 0, json.dumps({"formulae": [], "casks": [{"name": "docker-desktop"}]})
            return 0, ""
        saved = patch.run, patch.log_change
        patch.run, patch.log_change = fake_run, (lambda *a, **k: None)
        try:
            patch.PatchAgent("daily").brew()
        finally:
            patch.run, patch.log_change = saved
        self.assertFalse(any("upgrade" in c for c in calls))

    def test_docker_desktop_uses_own_updater(self):
        calls, versions = [], iter([("4.101.0", "4.102.0"), ("4.102.0", "")])
        saved = patch.run, patch.log_change, patch.docker_desktop_update, patch.k8s_ready, patch.wait_until
        patch.run = lambda cmd, **kw: (calls.append(cmd), (0, ""))[1]
        patch.log_change, patch.k8s_ready = (lambda *a, **k: None), (lambda: True)
        patch.docker_desktop_update = lambda: next(versions)
        patch.wait_until = lambda check, *a, **k: check()
        try:
            a = patch.PatchAgent("daily")
            a.docker_desktop()
        finally:
            patch.run, patch.log_change, patch.docker_desktop_update, patch.k8s_ready, patch.wait_until = saved
        self.assertIn(["docker", "desktop", "update", "--quiet"], calls)
        self.assertEqual(a.r.level, lib.OK)


class TestCli(unittest.TestCase):
    """ops CLI: same calls as before (launchd: "patch --auto"), German per-command help and errors."""

    def parse(self, *args):
        from ops import parse_args
        return parse_args(list(args))

    def test_calls_and_defaults(self):
        self.assertEqual(self.parse().command, "status")
        a = self.parse("patch", "--auto")
        self.assertEqual((a.command, a.auto, a.dry_run, a.no_ai), ("patch", True, False, False))
        a = self.parse("report", "--changes", "--days", "7")
        self.assertEqual((a.changes, a.days), (True, 7))
        self.assertEqual(self.parse("health").no_updates, False)   # dispatch reads options of other commands too

    def test_each_command_has_its_own_help(self):
        from ops import COMMANDS, build_parser
        for name in COMMANDS:
            out = io.StringIO()
            with self.subTest(name=name), contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
                build_parser().parse_args([name, "--help"])
            self.assertEqual(e.exception.code, 0)
            self.assertIn(f"usage: ops {name}", out.getvalue())

    def test_options_belong_to_their_command(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            self.parse("report", "--yes")
        self.assertIn("unrecognized arguments: --yes", err.getvalue())
        os.environ["AI_LANG"] = "de"
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                self.parse("report", "--yes")
            self.assertIn("unbekannte Option: --yes", err.getvalue())
        finally:
            os.environ["AI_LANG"] = "en"


if __name__ == "__main__":
    unittest.main(verbosity=2)

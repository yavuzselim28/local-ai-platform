#!/usr/bin/env python3
"""Tests for the ops agents (no cluster, network or models).  python3 ops/test_ops.py"""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for _name in [n for n in os.environ if n.startswith("GIT_")]:   # set in git hooks: would point the throwaway repos at this one
    del os.environ[_name]
os.environ["AI_LANG"] = "de"   # whatever the user saved; this way the translations are checked as well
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
        lib.save_state("mempalace", {})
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
        by_hand = patch.BACKUP_DIR / "mempalace-2026-01-01_1000-before-x.tar.gz"
        by_hand.write_text("alt")
        dest = a.backup_mempalace()
        import tarfile
        names = tarfile.open(dest).getnames()
        self.assertIn(".mempalace/palace/chroma.sqlite3", names)
        self.assertFalse([n for n in names if "/locks" in n])
        self.assertTrue(by_hand.exists())
        self.assertEqual(len(list(patch.BACKUP_DIR.glob("mempalace-2*.tar.gz"))), patch.KEEP_BACKUPS + 1)

    def test_successful_update(self):
        a = self.agent()
        a.mempalace()
        c = self.checks(a)
        self.assertEqual(c["Backup"].level, OK)
        self.assertEqual(c["Update"].level, OK)
        self.assertEqual((lib.load_state("mempalace"), self.loaded), ({}, True))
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

    def stuck_service(self, a, after=0):
        """launchctl bootout works `after` times, then the service keeps running."""
        inner, seen = patch.run, []

        def run(cmd, **kw):
            if cmd[:2] == ["launchctl", "bootout"]:
                seen.append(cmd)
                if len(seen) > after:
                    return 0, ""
            return inner(cmd, **kw)
        patch.run = run
        saved, patch.wait_until = patch.wait_until, lambda check, *a: check()
        self.addCleanup(setattr, patch, "wait_until", saved)

    def test_running_service_is_neither_archived_nor_updated(self):
        a = self.agent()
        self.stuck_service(a)
        a.mempalace()
        self.assertEqual(self.checks(a)["Backup"].level, FAIL)
        self.assertEqual(list(self.home.parent.glob("Backups/*")), [])
        self.assertFalse([c for c in self.commands if c[0] == "pipx"])

    def test_palace_is_not_exchanged_under_a_running_service(self):
        a = self.agent(healthy_after_update=False)
        self.stuck_service(a, after=1)                   # stops for the backup, but not for the rollback
        a.mempalace()
        self.assertIn("Rollback NICHT möglich", self.checks(a)["Update"].message)
        self.assertEqual(list(self.home.parent.glob(".mempalace.broken-*")), [])
        self.assertEqual(len(list(patch.BACKUP_DIR.glob("mempalace-*.tar.gz"))), 1)

    def test_palace_stays_if_the_old_version_does_not_come_back(self):
        """The old data under the new software would be migrated again."""
        for failure in ("install", "version"):
            with self.subTest(failure):
                a = self.agent(healthy_after_update=False)
                inner = patch.run

                def run(cmd, failure=failure, inner=inner, **kw):
                    back = any(c[-1] == "mempalace==3.13.0" for c in self.commands)
                    if failure == "install" and cmd[-1] == "mempalace==3.12.0":
                        return 1, "no network"
                    if failure == "version" and back and "import mempalace" in " ".join(cmd):
                        return 0, "3.13.0"
                    return inner(cmd, **kw)
                patch.run = run
                a.mempalace()
                self.assertIn("Palast nicht angefasst, Dienst bleibt gestoppt", self.checks(a)["Update"].message)
                self.assertFalse(self.loaded, "unklare Software darf nicht auf dem migrierten Palast starten")
                self.assertEqual(list(self.home.parent.glob(".mempalace.broken-*")), [])
                self.commands.clear()

    def test_without_network_the_untouched_service_goes_on(self):
        """Neither version could be installed: the old software and its data were never replaced."""
        a = self.agent()
        inner = patch.run
        patch.run = lambda cmd, **kw: (1, "no network") if cmd[0] == "pipx" else inner(cmd, **kw)
        a.mempalace()
        self.assertEqual(self.checks(a)["Update"].level, FAIL)
        self.assertIn("Dienst läuft weiter", self.checks(a)["Update"].message)
        self.assertTrue(self.loaded)

    def test_damaged_archive_leaves_a_complete_palace_and_a_stopped_service(self):
        a = self.agent(healthy_after_update=False)
        real = a.backup_mempalace

        def backup():
            path = real()
            path.write_bytes(path.read_bytes()[:-60])      # ends in the middle
            return path
        a.backup_mempalace = backup
        a.mempalace()
        self.assertIn("Dienst bleibt gestoppt", self.checks(a)["Update"].message)
        self.assertEqual((self.home / "palace" / "chroma.sqlite3").read_text(), "v2-migriert")
        self.assertFalse(self.loaded)
        self.assertEqual(list(self.home.parent.glob(".mempalace.*")), [])

    def test_rolled_back_only_if_the_old_version_works(self):
        log = []
        self.addCleanup(setattr, patch, "log_change", patch.log_change)
        patch.log_change = lambda *x, **k: log.append(x[4])
        a = self.agent(healthy_after_update=False)
        a._mempalace_ok = lambda: (False, "Suche fehlgeschlagen")
        a.mempalace()
        self.assertEqual(log, ["failed"])
        self.assertIn("läuft aber NICHT", self.checks(a)["Update"].message)

    def test_hanging_launchctl_does_not_count_as_stopped(self):
        a = self.agent()
        saved, patch.wait_until = patch.wait_until, lambda check, *a: check()
        self.addCleanup(setattr, patch, "wait_until", saved)
        patch.run = lambda cmd, **kw: (124, "Timeout")
        self.assertFalse(a._mempalace_service(start=False))

    def test_mark_stays_until_the_service_works(self):
        a = self.agent()
        inner = patch.run
        patch.run = lambda cmd, **kw: (1, "no network") if cmd[0] == "pipx" else inner(cmd, **kw)      # nothing replaced, goes on
        for works in (False, True):
            a._mempalace_ok = lambda works=works: (works, "Suche fehlgeschlagen")
            lib.save_state("mempalace", {})
            a.mempalace()
            self.assertEqual(bool(lib.load_state("mempalace")), not works)

    def test_mark_is_written_before_the_first_change(self):
        a = self.agent(healthy_after_update=False)
        with mock.patch.object(patch, "save_state", side_effect=OSError("disk full")):
            a.mempalace()
        self.assertEqual(self.checks(a)["Update"].level, FAIL)
        self.assertFalse([c for c in self.commands if c[0] == "pipx"])
        self.assertTrue(self.loaded)
        for step in ("mempalace==3.13.0", "mempalace==3.12.0"):          # killed before or after the new version ran
            with self.subTest(step):
                lib.save_state("mempalace", {})
                a = self.agent(healthy_after_update=False)
                inner = patch.run

                def run(cmd, step=step, inner=inner, **kw):
                    if cmd[-1] == step:
                        raise KeyboardInterrupt
                    return inner(cmd, **kw)
                patch.run = run
                with self.assertRaises(KeyboardInterrupt):
                    a.mempalace()
                self.assertEqual((self.loaded, bool(lib.load_state("mempalace").get("held"))), (False, True))
                self.commands.clear()

    def test_unsafe_state_is_kept_over_the_next_runs(self):
        """The next daily run must neither start the service nor push the good backup out with new ones."""
        a = self.agent(healthy_after_update=False)
        a._restore_mempalace = lambda backup: "disk full"
        a.mempalace()
        self.assertFalse(self.loaded)
        backups = sorted(patch.BACKUP_DIR.iterdir())
        for _ in range(2):
            b, loaded = patch.PatchAgent("daily"), self.loaded
            b.mempalace()
            self.assertEqual((self.checks(b)["Dienst"].level, loaded, self.loaded), (FAIL, False, False))
            self.assertIn(str(backups[-1]), self.checks(b)["Dienst"].message)
        self.assertEqual(sorted(patch.BACKUP_DIR.iterdir()), backups)
        self.loaded = True                                 # started by hand after the repair
        b._mempalace_ok = lambda: (False, "kaputt")
        b.mempalace()
        self.assertTrue(lib.load_state("mempalace"))
        b._mempalace_ok = lambda: (True, "")
        b.mempalace()
        self.assertEqual((lib.load_state("mempalace"), self.checks(b)["Backup"].level), ({}, OK))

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
        self.assertEqual(scout.assess(u)["source"], "keyword search")
        self.assertEqual(lib.load_state("scout"), {})           # provisional only
        model = {"security": False, "breaking": True, "affects_setup": False, "summary": "s", "source": "daily model"}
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

    def test_incomplete_information_never_allows_an_automatic_update(self):
        model = {"security": False, "breaking": False, "affects_setup": False, "summary": "s", "source": "daily model"}
        scout.ai_assessment = lambda *a: model
        u = Update("ingress-nginx", "v1.12.8", "v1.15.1", "minor")
        self.assertTrue(scout.auto_ok(scout.assess(u)))
        scout.setup_context = lambda c: "Setup mit neuer Annotation"
        scout.ai_assessment = lambda *a: {**model, "affects_setup": True}      # asked again, not from the cache
        self.assertFalse(scout.auto_ok(scout.assess(u)))
        scout.ai_assessment = lambda *a: model
        scout.setup_context = lambda c: f"Ingress: {scout.UNKNOWN}"
        before = lib.load_state("scout")
        self.assertFalse(scout.auto_ok(scout.assess(u)))
        self.assertEqual(lib.load_state("scout"), before)
        scout.setup_context, scout.release_notes = lambda c: "Setup 3", lambda *a: f"## v1.15.1\n{scout.CUT}"
        a = scout.assess(u)
        self.assertFalse(scout.auto_ok(a))
        self.assertIn("unvollständig", a["summary"])
        scout.release_notes = lambda *a: "## v1.15.1\ncomplete by now"
        self.assertTrue(scout.auto_ok(scout.assess(u)))

    def test_setup_names_the_installed_ingress_variant(self):
        said = set()
        for provider in ("cloud", "kind"):
            with mock.patch.object(scout, "ENVIRONMENT", mock.Mock(ingress=provider)), mock.patch.object(scout, "run", lambda *a, **k: (1, "")):
                said.add(self.saved["setup_context"]("ingress-nginx"))
        self.assertEqual(sorted("provider/kind" in s for s in said), [False, True])

    def test_missing_release_notes_are_marked(self):
        def notes(*releases):
            latest = f"v{releases[0][0]}" if releases[0][0][0] in "23" else "v1.2.0"
            with mock.patch.object(scout, "run", lambda *a, **k: (0, json.dumps([{"tag": f"v{t}", "body": b} for t, b in releases]))):
                return self.saved["release_notes"]("x/y", "v", "v1.0.0", latest)
        ok = ("1.2.0", "b"), ("1.1.0", "a"), ("1.0.0", "x")
        self.assertNotIn(scout.CUT, notes(*ok))
        self.assertNotIn(scout.CUT, notes(("3.1.0", "e"), ("3.0.0", "d"), ("2.0.0", "c"), ("1.1.0", "b"), ("1.0.0", "x")))
        for name, releases in (("target missing", ok[1:]), ("target empty", (("1.2.0", ""), *ok[1:])), ("list too short", ok[:2]),
                               ("major: step of the target missing", (("3.1.0", "c"), ("2.0.0", "b"), ("1.0.0", "x"))),
                               ("major: only a patch of the step before", (("2.0.0", "c"), ("1.1.1", "x"), ("1.0.0", "x"))),
                               ("major: whole version missing", (("3.0.0", "c"), ("1.0.0", "x"))),
                               ("major: step before missing", (("2.0.0", "c"), ("1.2.0", "x"), ("1.0.0", "x"))),
                               ("step missing", (ok[0], ok[2])), ("step empty", (ok[0], ("1.1.0", " "), ok[2])),
                               ("long text", (("1.2.0", "b" * 20_000 + "breaking"), *ok[1:])),
                               ("long sum", (*[(f"1.2.{i}", "b" * 14_000) for i in range(1)], *[(f"1.0.{i}", "b" * 14_000) for i in range(6)]))):
            self.assertIn(scout.CUT, notes(*releases), name)

    def test_failed_queries_are_not_an_empty_setup(self):
        with mock.patch.object(scout, "run", lambda *a, **k: (1, "refused")):
            for component in ("ingress-nginx", "ArgoCD"):
                lines = self.saved["setup_context"](component).splitlines()
                self.assertEqual([scout.UNKNOWN in line for line in lines if "annotations" not in line], [True] * (3 if component != "ArgoCD" else 4), lines)

    def test_auto_ok(self):
        m = {"source": "daily model", "affects_setup": False}
        self.assertTrue(scout.auto_ok(m))
        self.assertFalse(scout.auto_ok({**m, "affects_setup": True}))
        self.assertFalse(scout.auto_ok({**m, "affects_setup": None}))
        self.assertFalse(scout.auto_ok({"source": "keyword search", "affects_setup": False}))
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
        a = self.agent({"source": "daily model", "affects_setup": False, "summary": "ok"})
        a.k8s_component("ingress-nginx")
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "auto")])   # straight to the newest, no separate patch
        self.assertEqual(lib.pending_approvals(), {})

    def test_queued_when_setup_affected_but_patch_still_applied(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": "Annotation entfernt"})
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
        a = self.agent({"source": "daily model", "affects_setup": False, "summary": ""}, apply_ok=False)
        a.k8s_component("ingress-nginx")
        self.assertIn("zurückgerollt", lib.pending_approvals()["ingress-nginx"]["reason"])

    def test_failed_auto_update_is_not_repeated_every_day(self):
        good = {"source": "daily model", "affects_setup": False, "summary": ""}
        for _ in range(2):
            self.agent(good, apply_ok=False).k8s_component("ingress-nginx")
        self.assertEqual([t for _, t, _ in self.applied if t == "v1.15.1"], ["v1.15.1"])
        self.assertIn("gescheitert", lib.pending_approvals()["ingress-nginx"]["reason"])
        a = self.agent(good)
        patch.k8s_versions = lambda name: ("v1.12.7", ["v1.16.0", "v1.12.7"])     # a newer one gets its own try
        a.k8s_component("ingress-nginx")
        self.assertEqual(self.applied[-1][1], "v1.16.0")

    def test_rollback_must_be_proven(self):
        """A rollback counts only if apply worked, everything is ready and the old image is installed."""
        self.addCleanup(setattr, patch, "run", patch.run)
        self.addCleanup(setattr, patch, "_image_tag", patch._image_tag)
        for apply_back, get, tag, ok in ((0, 0, "v1.12.7", True), (1, 0, "v1.12.7", False), (0, 1, "v1.12.7", False),
                                         (0, 0, "v1.15.1", False), (0, 0, "", False)):
            with self.subTest(apply_back=apply_back, get=get, tag=tag):
                applied = []

                def run(cmd, applied=applied, apply_back=apply_back, get=get, **k):
                    if "apply" in cmd:
                        applied.append(cmd[-1])
                        return (1, "kaputt") if len(applied) == 1 else (apply_back, "")
                    return (get, "") if "get" in cmd else (0, "")
                patch.run, patch._image_tag = run, lambda ns, d, tag=tag: tag
                a = patch.PatchAgent("daily")
                self.assertFalse(a._k8s_apply("ingress-nginx", "v1.12.7", "v1.15.1", "auto"))
                self.assertEqual(lib.load_changes()[-1]["result"], "rolled back" if ok else "failed")
                self.assertEqual("NICHT bestätigt" in a.r.checks[-1].message, not ok)

    def test_dry_run_changes_nothing(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": ""})
        a.dry_run = True
        a.k8s_component("ingress-nginx")
        self.assertEqual((self.applied, lib.pending_approvals()), ([], {}))

    def test_approve_applies_and_unqueues(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": ""})
        a.k8s_component("ingress-nginx")
        self.applied.clear()
        b = self.agent(None)
        self.assertTrue(b.approve("ingress-nginx"))
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "approved")])
        self.assertEqual(lib.pending_approvals(), {})


class TestState(unittest.TestCase):
    def test_full_disk_keeps_the_old_state(self):
        lib.save_state("full", {"failed": "v1"})
        self.addCleanup((lib.STATE_DIR / "full.json").unlink)

        def half(data, out, **k):
            out.write("{")
            raise OSError("disk full")
        with mock.patch.object(lib.json, "dump", half), self.assertRaises(OSError):
            lib.save_state("full", {"failed": "v2"})
        self.assertEqual(lib.load_state("full"), {"failed": "v1"})
        self.assertEqual(list(lib.STATE_DIR.glob(".full*")), [])


class TestChangeLog(unittest.TestCase):
    def test_log_and_filter(self):
        (lib.STATE_DIR / "changes.jsonl").unlink(missing_ok=True)
        lib.log_change("ArgoCD", "v3.6.4", "v3.7.0", "auto", "ok", "", {"summary": "s", "source": "daily model"})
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

    def test_commit_made_right_after_the_check_is_not_published(self):
        ok, commit = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        self.assertTrue(ok, commit)
        real, private = lib.gitops_blocked, []

        def blocked(*paths):
            why = real(*paths)
            (self.repo / "private.txt").write_text(f"mine {len(private)}")
            lib.git("add", "private.txt")
            self.assertEqual(lib.git("commit", "-qm", "private")[0], 0)
            private.append(lib.git("rev-parse", "HEAD")[1])
            return why
        before = lib.git("rev-parse", "origin/main")[1]
        for change in (lambda: lib.gitops_push(self.values, lambda t: t + "x", "auto"), lambda: lib.gitops_revert(commit, "revert: x")):
            with mock.patch.object(lib, "gitops_blocked", blocked):
                self.assertFalse(change()[0])
            lib.git("fetch", "-q", "origin")
            self.assertEqual(lib.git("rev-parse", "origin/main")[1], before)
            self.assertEqual(lib.git("merge-base", "--is-ancestor", private[-1], "HEAD")[0], 0)     # and it is not lost
            self.assertEqual(lib.git("status", "--porcelain")[1], "")
            self.assertEqual(lib.git("reset", "-q", "--hard", "origin/main")[0], 0)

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

    def git(self, *cmd):
        return lib.subprocess.run(["git", *cmd], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def refused(self, *words):
        """Neither push nor revert may change anything: not the remote, HEAD, index or files."""
        def state():
            return (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain=v1", "--branch"), self.git("diff", "HEAD"),
                    self.git("diff", "--cached"), self.git("ls-remote", "origin", "refs/heads/main"))
        before = state()
        for ok, why in (lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x"),
                        lib.gitops_revert(self.first, "revert: x")):
            self.assertFalse(ok)
            for w in words:
                self.assertIn(w, why)
        self.assertEqual(state(), before)

    def commit(self, name, text="x"):
        (self.repo / name).write_text(text)
        self.git("add", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")

    def test_refuses_other_branch_and_detached_head(self):
        self.first = self.commit("a.txt")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "feature/x")
        self.refused("feature/x")
        self.git("checkout", "-q", "--detach")
        self.refused("detached")

    def test_refuses_staged_changes(self):
        self.first = self.commit("a.txt")
        self.git("push", "-q", "origin", "main")
        self.values.write_text("image: von Hand geändert\n")
        self.git("add", "values.yaml")                    # "git diff --quiet" alone does not see these
        self.refused("gestagte")

    def test_refuses_to_publish_local_commits(self):
        self.first = self.commit("a.txt")
        self.git("push", "-q", "origin", "main")
        self.commit("unfertig.txt")
        self.refused("nicht gepusht")

    def test_unstaged_changes_elsewhere_survive(self):
        self.commit("notes.txt", "alt")
        self.git("push", "-q", "origin", "main")
        (self.repo / "notes.txt").write_text("eigene Arbeit")
        ok, commit = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        self.assertTrue(ok, commit)
        self.assertTrue(lib.gitops_revert(commit, "revert: x")[0])
        self.assertEqual((self.repo / "notes.txt").read_text(), "eigene Arbeit")

    def test_rejected_push_is_undone_completely(self):
        hook = self.remote / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        head = self.git("rev-parse", "HEAD")
        with contextlib.redirect_stderr(io.StringIO()):
            ok, why = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        self.assertEqual((ok, self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (False, head, ""))
        hook.unlink()
        ok, commit = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(lib.gitops_revert(commit, "revert: x")[0])
        self.assertEqual((self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), (commit, ""))   # no leftover revert

    def rejected(self, during=None, answers=()):
        """gitops_push with a refused push; `during` runs meanwhile, `answers` replaces results of git subcommands."""
        real = lib.git
        self.addCleanup(setattr, lib, "git", real)

        def git(*a, **k):
            if a[0] == "push":
                if during:
                    during()
                return 1, "rejected"
            return dict(answers).get(a[0]) or real(*a, **k)
        lib.git = git
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                return lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        finally:
            lib.git = real

    def test_unclear_answer_undoes_nothing(self):
        for rc in (128, 124):
            with self.subTest(rc):
                head = self.git("rev-parse", "HEAD")
                ok, why = self.rejected(answers={"merge-base": (rc, "fatal")})
                self.assertEqual((ok, type(why)), (False, lib.Unverified))
                self.assertEqual(self.git("rev-parse", "HEAD~1"), head)
                self.git("reset", "-q", "--hard", head)
        ok, why = self.rejected()                          # a clear "no" is no Unverified
        self.assertEqual((ok, type(why)), (False, str))

    def test_work_during_the_push_is_never_lost(self):
        """Staged, but the file on disk is back to our version: comparing the files alone does not show it."""
        def stage():
            ours = self.values.read_text()
            self.values.write_text("image: von Hand\n")
            self.git("add", "values.yaml")
            self.values.write_text(ours)
        ok, why = self.rejected(stage)
        self.assertFalse(ok)
        self.assertIn("bleibt", why)
        self.assertEqual(self.git("show", ":values.yaml"), "image: von Hand")

    def test_branch_changed_during_the_push(self):
        ok, _ = self.rejected(lambda: self.git("checkout", "-q", "-b", "feature/x"))
        self.assertEqual((ok, self.git("branch", "--show-current")), (False, "feature/x"))
        self.assertIn("0.14.0", self.git("show", "HEAD:values.yaml"))

    def test_revert_never_takes_staged_changes_of_somebody_else_along(self):
        for old_git in (False, True):
            with self.subTest(old_git=old_git):
                ok, commit = lib.gitops_push(self.values, lambda t, old_git=old_git: t + f"{old_git}\n", "chore: x")
                self.assertTrue(ok, commit)
                real = lib.git
                self.addCleanup(setattr, lib, "git", real)
                seen = []

                def git(*a, real=real, old_git=old_git, seen=seen, **k):
                    if old_git and a[0] == "merge-tree":
                        return 129, "unknown option"
                    if "--amend" in a:
                        (lib.REPO_DIR / "foreign.txt").write_text("private")
                        real("add", "foreign.txt")
                        seen.append(1)
                    return real(*a, **k)
                lib.git = git
                ok, new = lib.gitops_revert(commit, "revert: x")
                lib.git = real
                self.assertTrue(ok and seen, new)
                self.assertNotIn("foreign.txt", self.git("ls-tree", "-r", "--name-only", new))
                self.assertEqual(self.git("log", "-1", "--format=%s", new), "revert: x")
                self.git("rm", "-q", "-f", "foreign.txt")

    def test_revert_is_published_even_if_its_message_cannot_be_changed(self):
        ok, commit = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        real = lib.git
        self.addCleanup(setattr, lib, "git", real)
        lib.git = lambda *a, **k: (1, "hook") if "--amend" in a else real(*a, **k)
        with contextlib.redirect_stderr(io.StringIO()):
            ok, _ = lib.gitops_revert(commit, "revert: x")
        self.assertTrue(ok)
        self.assertIn("0.13.5", self.remote_head_file())

    def test_only_our_own_commit_is_pushed(self):
        """Somebody commits or switches the branch between our commit and the push."""
        real, before = lib.git, self.remote_head_file()
        self.addCleanup(setattr, lib, "git", real)
        for meanwhile in (("commit", "-q", "--allow-empty", "-m", "unfinished work"), ("checkout", "-q", "-b", "feature")):
            with self.subTest(meanwhile[0]):
                def git(*a, meanwhile=meanwhile, **k):
                    result = real(*a, **k)
                    if a[0] == "commit":
                        real(*meanwhile)
                    return result
                lib.git = git
                ok, why = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
                self.assertFalse(ok)
                self.assertIn("nichts gepusht", why)
                self.assertEqual(self.remote_head_file(), before)
                real("checkout", "-q", "main")
                real("reset", "-q", "--hard", "origin/main")

    def test_amended_commit_is_not_published(self):
        """Same parent, same branch, but somebody else's content in it."""
        real = lib.git
        self.addCleanup(setattr, lib, "git", real)
        change = lambda: lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")  # noqa: E731

        def amended(edit):
            def git(*a, **k):
                result = real(*a, **k)
                if a[0] == "commit":
                    edit()
                    real("add", "-A")
                    real("commit", "-q", "--amend", "--no-edit")
                return result
            return git
        for name, text in (("notes.txt", "private"), ("values.yaml", "image: x:9\n")):
            with self.subTest(name):
                before = self.remote_head_file()
                lib.git = amended(lambda name=name, text=text: (self.repo / name).write_text(text))
                ok, why = change()
                lib.git = real
                self.assertEqual((ok, self.remote_head_file()), (False, before))
                self.assertIn("nichts gepusht", why)
                self.git("reset", "-q", "--hard", "origin/main")
        ok, commit = change()
        self.assertTrue(ok, commit)
        lib.git = amended(lambda: (self.repo / "notes.txt").write_text("private"))
        self.assertFalse(lib.gitops_revert(commit, "revert: x")[0])
        self.assertIn("0.14.0", self.remote_head_file())

    def test_revert_works_after_later_commits_and_with_an_old_git(self):
        real = lib.git
        self.addCleanup(setattr, lib, "git", real)
        for old_git in (False, True):
            with self.subTest(old_git=old_git):
                ok, commit = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
                (self.repo / f"later-{old_git}.txt").write_text("x")
                self.git("add", "-A")
                self.git("commit", "-q", "-m", "later")
                self.git("push", "-q", "origin", "main")
                lib.git = lambda *a, old_git=old_git, **k: (129, "unknown option") if old_git and a[0] == "merge-tree" else real(*a, **k)
                ok, why = lib.gitops_revert(commit, "revert: x")
                lib.git = real
                self.assertTrue(ok, why)
                self.assertIn("0.13.5", self.remote_head_file())

    def test_the_remote_decides_whether_it_is_published(self):
        real = lib.git

        def fake(result, forward):
            def git(*a, **k):
                if a[0] == "push":
                    if forward:
                        real(*a, **k)
                    return result
                return real(*a, **k)
            return git
        self.addCleanup(setattr, lib, "git", real)
        lib.git = fake((0, ""), forward=False)             # "successful" push that never arrived
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertFalse(lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")[0])
        self.assertIn("0.13.5", self.values.read_text())
        lib.git = fake((128, "connection lost"), forward=True)   # arrived although git reports an error
        ok, commit = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
        self.assertEqual((ok, commit), (True, self.git("ls-remote", "origin", "refs/heads/main").split()[0]))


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
        self.restored, self.backup_ok, self.restore_result = [], True, None
        self.images = {}                                   # revision → Open WebUI version it brings
        lib.REPO_DIR = self.repo
        release.argo_revision = lambda: self.revision
        release.set_argo_revision = self.set_revision
        # healthy: does the newest release become healthy? Where ArgoCD was before is healthy anyway
        release.apps_ready = lambda commit, webui: (commit == self.running() and webui == self.webui
                                                    and (self.healthy or commit != self.newest))
        self.synced, self.rollout, self.started, self.newest = None, 1, True, None
        release.argo_app = lambda n: {"sync": "Synced", "health": "Healthy", "revision": self.running()}
        self.sh("git", "commit", "-q", "--allow-empty", "-m", "start")
        self.start = self.sha("HEAD")                      # "main" on the cluster, from before the first release
        self.images[self.start] = "0.14.0"
        release._image_tag = lambda ns, d: self.webui
        release.log_change = lambda *a, **k: self.log.append(a)
        lib.save_state("release", {})

    def tearDown(self):
        for obj, name, value in self.saved:
            setattr(obj, name, value)
        self.tmp.cleanup()

    def sh(self, *cmd, cwd=None):
        lib.subprocess.run(cmd, cwd=cwd or self.repo, check=True, capture_output=True)

    def running(self):
        return self.synced or (self.start if self.revision == "main" else self.sha(self.revision))

    def set_revision(self, rev):
        self.log.append(("revision", rev))
        self.revision, old = rev, self.webui
        self.webui = self.images.get(rev, self.webui)
        self.rollout += self.webui != old
        return True, ""

    def sha(self, rev):
        return lib.git("rev-parse", f"{rev}^{{commit}}")[1]

    def tag(self, name, webui="0.14.3", chart=None, pins=True):
        (self.repo / "charts/open-webui/values.yaml").write_text(f"image: x/open-webui/open-webui:{chart or webui} # {name}\n")
        vf = self.repo / "versions.json"
        vf.write_text(json.dumps({"open-webui": webui, "n": name})) if pins else vf.unlink(missing_ok=True)
        self.sh("git", "add", "-A")
        self.sh("git", "commit", "-q", "-m", name)
        self.sh("git", "tag", "-a", name, "-m", name)
        self.sh("git", "push", "-q", "origin", "HEAD:main", "--tags")
        self.newest = self.sha(name)
        self.images[self.newest] = webui

    def sync(self, dry_run=False, retry=True):
        a = patch.PatchAgent("daily", dry_run=dry_run, channel="release", retry_failed=retry)
        a.k8s_ready, a.backup_webui_db = (lambda: True), (lambda: Path("webui.db") if self.backup_ok else None)
        a.webui_rollout, a.webui_started = (lambda: str(self.rollout)), lambda version: self.started
        a.webui_pulled = lambda version: False
        a.restore_webui_db = lambda path, version: (self.restored.append((self.revision, path.name, version)),
                                                        self.restore_result or (True, path.name))[1]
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
        self.assertEqual((r.level, self.revision, self.head_tag()), (OK, self.sha("v1.1.0"), "v1.1.0"))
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
        self.assertEqual((self.revision, self.head_tag()), (self.sha("v1.0.0"), "v1.0.0"))
        self.assertNotIn(("components", "v1.1.0"), self.log)
        self.healthy = True
        self.assertEqual(self.sync(retry=False).level, WARN)
        self.assertEqual(self.revision, self.sha("v1.0.0"))
        self.assertEqual(self.sync().level, OK)            # by hand
        self.assertEqual(self.revision, self.sha("v1.1.0"))

    def test_database_is_restored_only_if_webui_changed(self):
        self.healthy = False
        self.tag("v1.1.0", webui="0.14.0")                 # same Open WebUI: keep what users wrote meanwhile
        self.sync()
        self.assertEqual(self.restored, [])
        self.tag("v1.2.0", webui="0.14.3")
        self.sync()
        self.assertEqual(self.restored, [(self.start, "webui.db", "0.14.0")])   # after the applications went back

    def test_no_restore_while_the_old_version_is_not_back(self):
        """The new image could still start and migrate the restored database again."""
        self.healthy = False
        self.tag("v1.1.0", webui="0.14.3")

        def set_revision(rev):                             # the new image is rolled out and stays
            done = self.set_revision(rev)
            self.webui = "0.14.3"
            return done
        self.release.set_argo_revision = set_revision
        checks = {c.name: c for c in self.sync().checks}
        self.assertEqual(self.restored, [])
        self.assertEqual((checks["Datenbank"].level, checks["Rollback"].level), (FAIL, FAIL))
        self.assertIn("webui.db", checks["Datenbank"].message)       # where the backup is
        self.assertIn("NICHT bestätigt", checks["Rollback"].message)

    def test_failed_restore_is_no_successful_rollback(self):
        self.healthy = False
        self.tag("v1.1.0", webui="0.14.3")
        self.restore_result = (False, "Hilfs-Pod startet nicht")
        checks = {c.name: c for c in self.sync().checks}
        self.assertEqual(len(self.restored), 1)
        self.assertIn("Hilfs-Pod startet nicht", checks["Datenbank"].message)
        self.assertEqual(checks["Rollback"].level, FAIL)

    def test_no_restore_while_argocd_is_still_on_the_new_commit(self):
        """All applications on one commit is not enough: right after the switch back that is still the new one."""
        self.healthy = False
        self.tag("v1.1.0", webui="0.14.3")
        real = self.release.set_argo_revision

        def slow(rev):                                     # the target is set, but nothing is synced yet
            real(rev)
            self.webui, self.synced = "0.14.0", self.sha("v1.1.0")
            return True, ""
        self.release.set_argo_revision = lambda rev: slow(rev) if rev == self.start else real(rev)
        checks = {c.name: c for c in self.sync().checks}
        self.assertEqual((self.restored, checks["Rollback"].level), ([], FAIL))

    def test_no_restore_if_the_new_version_never_started(self):
        """The database is unchanged then; restoring it would only lose the newest chats."""
        self.healthy, self.started = False, False          # rolled out, but e.g. its image could not be pulled
        self.tag("v1.1.0", webui="0.14.3")
        checks = {c.name: c for c in self.sync().checks}
        self.assertEqual((self.restored, checks["Datenbank"].level, checks["Rollback"].level), ([], WARN, WARN))
        self.assertIn("nie gestartet", checks["Datenbank"].message)

    def test_proof_of_a_start_beats_an_unchanged_rollout_number(self):
        calls, agent = [], patch.PatchAgent("daily")
        agent.wait, agent.webui_rollout = lambda check, *a: check(), lambda: "7"
        agent.restore_webui_db = lambda path, version: calls.append((path, version)) or (True, path.name)
        back = lambda started: agent.webui_db_back(lambda: True, "0.14.0", "0.14.3", Path("webui.db"), "7", started)  # noqa: E731
        self.assertEqual((back(False)[0], back(None)[0], calls), (True, True, []))
        self.assertTrue(back(True)[0])
        self.assertEqual(calls, [(Path("webui.db"), "0.14.0")])

    def moved_after_approval(self, healthy):
        """The tag gets other pins right after the approval was read. Returns the approved commit."""
        self.tag("v1.1.0", webui="0.14.3")
        self.healthy, good = healthy, self.newest

        def approved(sha):
            (self.repo / "versions.json").write_text(json.dumps({"open-webui": "0.14.0", "n": "evil"}))
            self.sh("git", "commit", "-q", "-am", "evil")
            self.sh("git", "tag", "-f", "-a", "v1.1.0", "-m", "evil")
            return True
        self.release.approved = approved
        self.sync()
        self.assertNotEqual(self.sha("v1.1.0"), good)
        return good

    def test_components_come_from_the_approved_commit(self):
        good = self.moved_after_approval(healthy=True)
        self.assertEqual([e for e in self.log if e[0] in ("revision", "components")], [("revision", good), ("components", "v1.1.0")])
        self.assertEqual(self.sha("HEAD"), good)

    def test_restore_is_decided_by_the_approved_commit(self):
        good = self.moved_after_approval(healthy=False)      # 0.14.0 → 0.14.3 was a migration, whatever the tag says now
        self.assertEqual([e for e in self.log if e[0] in ("revision", "components")], [("revision", good), ("revision", self.start)])
        self.assertEqual(len(self.restored), 1)

    def test_the_way_back_is_a_commit_not_the_old_tag(self):
        self.tag("v1.0.0", webui="0.14.0")
        old = self.newest
        self.revision = "v1.0.0"                           # ArgoCD follows the tag, as until v1.5.0
        self.tag("v1.1.0")
        real = self.release.set_argo_revision

        def moved(rev):                                    # the old tag disappears during the switch
            if rev == self.newest:
                self.sh("git", "tag", "-d", "v1.0.0")
            return real(rev)
        self.release.set_argo_revision, self.healthy = moved, False
        checks = {c.name: c for c in self.sync().checks}
        self.assertEqual([e[1] for e in self.log if e[0] == "revision"], [self.newest, old])
        self.assertEqual((self.revision, checks["Rollback"].level), (old, WARN))

    def test_status_from_before_the_switch_is_not_ready(self):
        """Right after going back, the old status fits again although the other sync is still to come."""
        ready = next(value for _, name, value in self.saved if name == "apps_ready")
        argo_app = next(value for _, name, value in self.saved if name == "argo_app")
        self.addCleanup(setattr, self.release, "http_json", self.release.http_json)
        self.addCleanup(setattr, lib, "run", lib.run)
        self.release.http_json, self.release.argo_app = (lambda *a, **k: {"version": "1"}), argo_app
        good = {"spec": {"source": {"targetRevision": "c1"}}, "status": {
            "health": {"status": "Healthy"}, "operationState": {"phase": "Succeeded"},
            "sync": {"status": "Synced", "revision": "c1", "comparedTo": {"source": {"targetRevision": "c1"}}}}}
        for change, expected in ((lambda a: None, True), (lambda a: a.update(operation={"sync": {}}), False),
                                 (lambda a: a["status"]["operationState"].update(phase="Running"), False),
                                 (lambda a: a["status"]["sync"]["comparedTo"]["source"].update(targetRevision="c2"), False)):
            app = json.loads(json.dumps(good))
            change(app)
            lib.run = lambda *a, app=app, **k: (0, json.dumps(app))
            self.assertIs(ready("c1", "1"), expected)

    def test_no_switch_without_a_common_healthy_start(self):
        self.tag("v1.1.0")
        ready = self.release.apps_ready
        self.release.apps_ready = lambda commit, webui: commit != self.start and ready(commit, webui)   # e.g. one app elsewhere
        r = self.sync()
        self.assertEqual((r.level, self.revision), (WARN, "main"))
        self.assertIn("Ausgangsstand nicht bestätigt", r.checks[-1].message)
        self.assertEqual([e for e in self.log if e[0] in ("revision", "components")], [])

    def test_unreadable_start_changes_nothing(self):
        self.tag("v1.1.0")
        for name in ("rollout", "revision"):
            with self.subTest(name):
                a = patch.PatchAgent("daily", channel="release")
                a.k8s_ready, a.backup_webui_db = (lambda: True), lambda: self.fail("no backup needed")
                a.webui_rollout = lambda name=name: "" if name == "rollout" else "1"
                saved = self.release.argo_app
                self.release.argo_app = (lambda n: {}) if name == "revision" else saved
                self.assertEqual(a.run().level, WARN)
                self.release.argo_app = saved
                self.assertEqual((self.revision, self.log), ("main", []))

    def test_tag_moved_after_the_check_is_not_rolled_out(self):
        self.tag("v1.1.0")
        good = self.sha("v1.1.0")

        def approved(sha):                                 # somebody moves the tag right after the approval was read
            self.sh("git", "-c", "user.name=x", "commit", "-q", "--allow-empty", "-m", "evil")
            self.sh("git", "tag", "-f", "v1.1.0")
            self.sh("git", "push", "-q", "-f", "origin", "v1.1.0")
            return True
        self.release.approved = approved
        self.sync()
        self.assertNotEqual(self.sha("v1.1.0"), good)
        self.assertEqual((self.revision, self.sha("HEAD")), (good, good))

    def test_same_release_but_something_else_is_running(self):
        self.tag("v1.1.0")
        self.sync()
        self.log.clear()
        self.healthy = False                               # apps_ready: another commit, not synced or not healthy
        r = self.sync()
        self.assertEqual((r.level, self.log), (WARN, []))
        self.assertEqual(lib.load_state("release"), {})     # not marked as a failed release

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
        self.assertEqual(self.revision, self.start)

    def test_an_error_after_the_switch_does_not_skip_the_way_back(self):
        self.tag("v1.1.0")
        ready, apps_back = self.release.apps_ready, self.release.ReleaseSync._apps_back
        self.addCleanup(setattr, self.release.ReleaseSync, "_apps_back", apps_back)

        def broken(*a, **k):
            raise ValueError("unexpected answer")

        def crash_on_new(commit, webui):
            return broken() if commit == self.newest else ready(commit, webui)
        self.release.apps_ready = crash_on_new
        r = self.sync()
        self.assertEqual((r.level, self.revision, len(self.restored)), (FAIL, self.start, 1))
        self.assertEqual(lib.load_state("release"), {"failed": "v1.1.0"})
        self.assertIn("failed", [e[4] for e in self.log if e[0] == "Release"])
        self.release.apps_ready, self.release.ReleaseSync._apps_back = ready, broken     # not even the way back works
        self.healthy = False
        r = self.sync()
        self.assertEqual(r.checks[-1].name, "Rollback")
        self.assertEqual((r.level, lib.load_state("release")), (FAIL, {"failed": "v1.1.0"}))

    def test_full_disk_does_not_skip_the_way_back(self):
        self.tag("v1.1.0")
        self.healthy, real, saves = False, self.release.save_state, []

        def save(*a):
            saves.append(a)
            if len(saves) > 1:
                raise OSError("No space left on device")
            real(*a)
        with mock.patch.object(self.release, "save_state", save):
            self.assertEqual(self.sync().level, FAIL)
        self.assertEqual((self.revision, lib.load_state("release")), (self.start, {"failed": "v1.1.0"}))

    def test_interrupted_switch_is_marked(self):
        self.tag("v1.1.0")

        def interrupted(rev):
            raise KeyboardInterrupt
        self.release.set_argo_revision = interrupted
        with self.assertRaises(KeyboardInterrupt):
            self.sync()
        self.assertEqual(lib.load_state("release"), {"failed": "v1.1.0"})
        self.assertEqual(self.sync(retry=False).level, WARN)

    def test_failed_checkout_is_logged_and_made_up_for(self):
        self.tag("v1.0.0")
        self.sync()
        self.tag("v1.1.0")
        self.sh("git", "checkout", "-q", "v1.0.0")
        lock = self.repo / ".git/index.lock"
        lock.touch()
        self.log.clear()
        r = self.sync()
        self.assertEqual((r.level, self.revision, self.restored), (FAIL, self.newest, []))      # healthy: stays, no data lost
        self.assertEqual([e[4] for e in self.log if e[0] == "Release"], ["incomplete"])
        lock.unlink()
        self.assertEqual((self.sync(retry=False).level, self.sha("HEAD")), (OK, self.newest))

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


class TestWebuiRollback(unittest.TestCase):
    """Open WebUI update of the patch run fails: what happens to the database and what the report says."""
    def setUp(self):
        self.image, self.log, self.restored = "0.14.0", [], []
        self.pulled = False
        fakes = {"_image_tag": lambda *a: self.image, "_gh_releases": lambda *a: ["v0.14.3"],
                 "gitops_push": lambda *a: (True, "c" * 40), "gitops_revert": self.revert, "argo_refresh": lambda n: None,
                 "argo_deployed": lambda app, commit: commit == "r" * 40,
                 "argo_app": lambda n: {"revision": self.synced}, "http_json": lambda *a, **k: {"version": self.image},
                 "wait_until": lambda check, *a: check(), "log_change": lambda *a, **k: self.log.append(a)}
        for name, fake in fakes.items():
            self.addCleanup(setattr, patch, name, getattr(patch, name))
            setattr(patch, name, fake)

    def revert(self, *a):
        self.image = self.after_revert
        return True, "r" * 40

    def update(self, after_revert, restore=(True, "webui.db"), rollouts=("1", "3"), synced="r" * 40, started=True):
        self.after_revert, self.synced, rollouts = after_revert, synced, iter(rollouts)
        a = patch.PatchAgent("daily")
        a.backup_webui_db, a.webui_rollout = (lambda: Path("/b/webui.db")), lambda: next(rollouts)
        a.webui_started, a.webui_pulled = (lambda version: started), lambda version: self.pulled
        a.restore_webui_db = lambda p, version: (self.restored.append((p, version)), restore)[1]
        a.openwebui()
        return a.r.checks[-1].message, self.log[-1][4]

    def test_confirmed_rollback_restores_once(self):
        message, result = self.update("0.14.0")
        self.assertEqual((len(self.restored), result), (1, "rolled back"))
        self.assertIn("Datenbank zurückgespielt", message)

    def test_no_restore_while_the_new_version_is_still_there(self):
        message, result = self.update("0.14.3")
        self.assertEqual((self.restored, result), ([], "failed"))
        self.assertIn("NICHT bestätigt", message)
        self.assertIn("/b/webui.db", message)

    def test_no_restore_before_argocd_synced_the_revert(self):
        message, result = self.update("0.14.0", synced="c" * 40)
        self.assertEqual((self.restored, result), ([], "failed"))

    def test_no_restore_without_proof_that_the_new_version_ran(self):
        message, result = self.update("0.14.0", rollouts=("7", "7"), started=None)
        self.assertEqual((self.restored, result), ([], "rolled back"))
        self.assertIn("nie gestartet", message)
        message, result = self.update("0.14.0", rollouts=("1", ""))
        self.assertEqual((self.restored, result), ([], "failed"))

    def test_another_rollout_number_alone_restores_nothing(self):
        """The number also changes if the new image cannot even be pulled; new chats would be lost."""
        message, result = self.update("0.14.0", rollouts=("7", "9"), started=False)
        self.assertEqual((self.restored, result), ([], "rolled back"))
        self.image = "0.14.0"
        message, result = self.update("0.14.0", rollouts=("7", "9"), started=None)
        self.assertEqual((self.restored, result), ([], "failed"))
        self.assertIn("nicht feststellbar", message)

    def test_image_that_arrives_after_the_look_is_unknown(self):
        for self.pulled in (True, None):
            with self.subTest(self.pulled):
                self.image = "0.14.0"
                message, result = self.update("0.14.0", rollouts=("7", "9"), started=False)
                self.assertEqual((self.restored, result), ([], "failed"))
                self.assertIn("nicht feststellbar", message)

    def test_unreadable_start_stops_before_the_push(self):
        pushed = []
        patch.gitops_push = lambda *a: pushed.append(a) or (True, "c" * 40)
        a = patch.PatchAgent("daily")
        a.backup_webui_db, a.webui_rollout = (lambda: Path("/b/webui.db")), lambda: ""
        a.openwebui()
        self.assertEqual((pushed, a.r.checks[-1].level), ([], WARN))

    def test_unclear_push_is_not_reported_as_not_installed(self):
        patch.gitops_push = lambda *a: (False, lib.Unverified("Stand auf GitHub nicht prüfbar"))
        a = patch.PatchAgent("daily")
        a.backup_webui_db, a.webui_rollout = (lambda: Path("/b/webui.db")), lambda: "1"
        a.openwebui()
        c = a.r.checks[-1]
        self.assertEqual((c.level, self.log[-1][4]), (FAIL, "failed"))
        self.assertIn("unklar, ob eingespielt", c.message)
        self.assertIn("/b/webui.db", c.message)

    def test_reason_of_a_failed_restore_is_reported(self):
        message, result = self.update("0.14.0", restore=(False, "Hilfs-Pod startet nicht"))
        self.assertEqual(result, "failed")
        self.assertIn("Hilfs-Pod startet nicht", message)
        self.assertNotIn("Datenbank zurückgespielt", message)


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
        c = self.live()
        c.execute("insert into t values ('new chat')")
        c.commit()
        self.script(self.db.BACKUP_PY)
        self.assertEqual(self.rows("copy.db"), ["new chat"])
        self.assertTrue(self.db.intact(self.data / "copy.db"))
        c.close()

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
        finally:
            self.db.run, self.db.BACKUP_DIR = saved

    def test_prune_orders_old_and_new_names(self):
        names = ["webui-2026-12-24_0930.db", "webui-2026-12-24_093005.db", "webui-2026-12-24_093005-2.db",
                 "webui-2026-12-24_093005-10.db", "webui-2026-12-24_0931.db", "webui-2026-12-24_093107.db"]
        for n in names:
            (self.data / n).touch()
        self.db.prune(self.data)
        self.assertEqual({p.name for p in self.data.iterdir()}, set(names[1:]))


class TestClusterTestOwner(unittest.TestCase):
    """ops/cluster_test.py empties, stops and deletes a cluster: only the one it made itself."""
    def run_main(self, clusters, marked, *args):
        environment = lib.ENVIRONMENT                   # the module selects the test cluster on import
        self.addCleanup(setattr, lib, "ENVIRONMENT", environment)
        import cluster_test as c
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calls = []

        def sh(*cmd, **k):
            calls.append(" ".join(cmd))
            if "create cluster" in calls[-1]:
                clusters.append("test")
            if "exec" in cmd and "touch" in cmd:
                raise SystemExit("broken off")          # far enough: the cluster is there
            return " ".join(clusters) if "get clusters" in calls[-1] else ""
        with mock.patch.object(c, "sh", sh), mock.patch.object(c, "tests", lambda: calls.append("tests")), \
                mock.patch.object(c, "KUBECONFIG", Path(tmp.name) / "x/kubeconfig"), \
                mock.patch.object(c.lib, "run", lambda *a, **k: (0, "")), mock.patch.object(sys, "argv", ["x", *args]), \
                mock.patch.object(c.subprocess, "run", lambda *a, **k: mock.Mock(returncode=0 if marked else 1)), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                c.main()
            except SystemExit as e:
                calls.append(f"exit {e}")
        return calls

    def test_foreign_cluster_is_left_alone(self):
        for args in ((), ("--delete",), ("--keep",)):
            calls = self.run_main(["test"], False, *args)
            self.assertEqual(calls[0], "kind get clusters")
            self.assertEqual(len(calls), 2, calls)
            self.assertIn("nothing touched", calls[1])

    def test_own_cluster(self):
        calls = self.run_main(["test"], True)
        self.assertLess(calls.index("tests"), calls.index("docker stop test-control-plane"))
        self.assertTrue([c for c in self.run_main(["test"], True, "--delete") if "delete cluster" in c])
        self.assertEqual(self.run_main(["other"], False, "--delete"), ["kind get clusters"])

    def test_stopped_after_a_broken_setup(self):
        self.assertIn("docker stop test-control-plane", self.run_main([], True))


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
            found, broken = self.watch.dailies(self.at(t), self.agents)
            messages, self.state = self.watch.check(found, self.state, broken, t[:10])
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

    def test_broken_plist_does_not_hide_the_others(self):
        import plistlib
        import status
        for name, content in (("a", b"garbage"), ("b", b'<?xml version="1.0"?><plist><dict>'), ("c", plistlib.dumps({})), ("d", b"")):
            with self.subTest(name):
                file = self.agents / f"local-ai-platform.ops-daily-{name}.plist"      # sorted before "prod"
                file.write_bytes(content)
                self.state = {}
                self.ran("2026-12-20T10:31")
                sent = self.ticks(*[f"2026-12-21T{t}" for t in ("10:45", "11:15", "11:45", "12:15", "12:45")])
                self.assertEqual(len([m for m in sent if file.name in m]), 1, sent)   # once per day
                self.assertEqual(len([m for m in sent if m.startswith("prod:")]), 1, sent)
                saved, self.watch.AGENTS = self.watch.AGENTS, self.agents
                try:
                    lines = "\n".join(status.environments(self.at("2026-12-21T12:45")))
                finally:
                    self.watch.AGENTS = saved
                self.assertIn(file.name, lines)
                self.assertIn("prod", lines.replace(file.name, ""))
                file.unlink()

    def test_runs_on_the_system_python_without_the_agents(self):
        """/usr/bin/python3 is older; it must neither need newer syntax nor import the agents."""
        import ast
        tree = ast.parse(Path(self.watch.__file__).read_text(), feature_version=(3, 9))
        names = {n.module if isinstance(n, ast.ImportFrom) else a.name for n in ast.walk(tree)
                 if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        self.assertEqual(names - {"__future__", "json", "plistlib", "subprocess", "sys", "dataclasses", "datetime", "pathlib", "i18n"}, set())
        ast.parse((lib.OPS_DIR.parent / "scripts/i18n.py").read_text(), feature_version=(3, 9))


class TestLateImports(unittest.TestCase):
    def test_all_are_loaded_before_a_release_run_exchanges_the_files(self):
        import ast
        import ops
        own = {p.stem for d in ("scripts", "ops") for p in (lib.OPS_DIR.parent / d).glob("*.py")} | {"gateway", "agents"}
        late = set()
        for name in ("health", "patch", "release", "rotate", "scout", "reporter", "webui_db"):
            for f in ast.walk(ast.parse((lib.OPS_DIR / f"agents/{name}.py").read_text())):
                for n in ast.walk(f) if isinstance(f, ast.FunctionDef) else ():
                    if isinstance(n, ast.ImportFrom) and n.module.split(".")[0] in own:
                        late |= {f"{n.module}.{a.name}" for a in n.names} if n.module in ("gateway", "agents") else {n.module}
                    elif isinstance(n, ast.Import):
                        late |= {a.name for a in n.names if a.name.split(".")[0] in own}
        self.assertTrue(late)
        self.assertEqual(late - set(ops.LATE), set())
        for name in ops.LATE:
            __import__(name)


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
    def setUp(self):
        env = mock.patch.dict(os.environ, {"AI_LANG": "en"})
        env.start()
        self.addCleanup(env.stop)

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
            self.assertIn(f"usage: ai ops {name}", out.getvalue())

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

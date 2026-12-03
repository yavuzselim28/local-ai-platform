#!/usr/bin/env python3
"""Tests für die Ops-Agenten (ohne Cluster, Netz oder Modelle).  python3 ops/test_ops.py"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib                                   # noqa: E402
from lib import FAIL, OK, WARN, Result, Update, version_kind  # noqa: E402
import agents.health as health               # noqa: E402
from agents.reporter import to_markdown      # noqa: E402
from agents.scout import heuristic           # noqa: E402
import agents.patch as patch                 # noqa: E402


class TestVersions(unittest.TestCase):
    def test_kinds(self):
        self.assertIsNone(version_kind("v3.3.19", "v3.3.19"))
        self.assertIsNone(version_kind("0.13.5", "0.13.4"))
        self.assertEqual(version_kind("v3.3.8", "v3.3.19"), "patch")   # numerisch, nicht alphabetisch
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
        lib.STATE_DIR = health.STATE_DIR = Path(self.tmp.name)   # Zustand nicht im echten ops/state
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
        # genau der Fehler, den Holmes gemacht hat: Phase "Running", Container aber im CrashLoopBackOff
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
    """Backup/Rollback von MemPalace gegen ein temporäres ~/.mempalace — ohne pipx, launchd oder Netz."""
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
        patch.MEMPALACE_PY = root / "python"          # muss nur existieren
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
            if cmd[0] == "launchctl":          # Dienstzustand nachbilden: print = geladen?
                if cmd[1] in ("bootout", "bootstrap"):
                    self.loaded = cmd[1] == "bootstrap"
                return (0 if self.loaded else 113), ""
            if cmd[0] == "pipx" and cmd[-1] == f"mempalace=={latest}":
                (self.home / "palace" / "chroma.sqlite3").write_text("v2-migriert")   # neue Version migriert
                return (0, "") if install_ok else (1, "build failed")
            if "import mempalace" in " ".join(cmd):
                return 0, "3.12.0"
            return 0, ""
        patch.run = fake_run
        patch.http_json = lambda url, *a, **k: {"info": {"version": latest}}
        def fake_ok():   # gesund, außer die neue Version ist installiert (und nicht zurückgerollt) und soll scheitern
            installed = [c[-1] for c in self.commands if c[0] == "pipx"]
            return (healthy_after_update or not installed or installed[-1] == "mempalace==3.12.0"), "detail"
        a = patch.PatchAgent("weekly")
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
        self.assertIn("kaputt / mit Pipe", md)          # Pipe würde die Tabelle zerstören
        self.assertIn("| ArgoCD | v3.3.8 | v3.3.19 | Patch |", md)


class TestRobustness(unittest.TestCase):
    """Absturz vom 03.12.2026: brew schrieb eine Warnung auf stderr, run() hängte sie ans JSON → JSONDecodeError."""

    def test_run_stdout_only_keeps_json_parseable(self):
        cmd = """echo '{"formulae": []}'; echo 'Warning: something' >&2"""
        rc, out = lib.run(cmd, stderr=False)
        self.assertEqual(json.loads(out), {"formulae": []})
        rc, out = lib.run(cmd)                       # Standard: wie bisher zusammen
        self.assertIn("Warning", out)

    def test_run_stdout_only_shows_stderr_on_failure(self):
        rc, out = lib.run("echo kaputt >&2; exit 3", stderr=False)
        self.assertEqual((rc, out), (3, "kaputt"))

    def test_crashing_check_becomes_warning(self):
        saved = health.check_repo
        def boom(r):
            raise ValueError("Extra data")
        boom.__name__ = "check_repo"
        health.check_repo = boom
        try:
            r = health.run_health(with_updates=False)
        finally:
            health.check_repo = saved
        crashed = [c for c in r.checks if c.name == "check_repo"]
        self.assertEqual(len(crashed), 1)
        self.assertEqual(crashed[0].level, WARN)
        self.assertIn("Extra data", crashed[0].message)


if __name__ == "__main__":
    unittest.main(verbosity=2)

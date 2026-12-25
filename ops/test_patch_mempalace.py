"""Tests for backup, update and rollback of MemPalace."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_base as patch_base
import agents.patch_mempalace as patch
from agents.patch import PatchAgent
import lib
from lib import FAIL, OK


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
        self.saved = {k: getattr(patch, k) for k in ("MEMPALACE_HOME", "BACKUP_DIR", "MEMPALACE_PY", "run")}
        self.addCleanup(setattr, patch_base, "http_json", patch_base.http_json)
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
                    return 0, ""
                return (0 if self.loaded else 113), ""
            if cmd[0] == "pipx" and cmd[-1] == f"mempalace=={latest}":
                (self.home / "palace" / "chroma.sqlite3").write_text("v2-migriert")   # new version migrates
                return (0, "") if install_ok else (1, "build failed")
            if "import mempalace" in " ".join(cmd):
                return 0, "3.12.0"
            return 0, ""
        patch.run = fake_run
        patch_base.http_json = lambda url, *a, **k: {"info": {"version": latest}}
        def fake_ok():   # healthy, unless the new version is installed (and not rolled back) and is meant to fail
            installed = [c[-1] for c in self.commands if c[0] == "pipx"]
            version = installed[-1].split("==")[1] if installed else "3.12.0"
            return (healthy_after_update or version == "3.12.0"), version
        a = PatchAgent("daily").mempalace
        a._ok = fake_ok
        return a

    def checks(self, a):
        return {c.name: c for c in a.r.checks if c.area == "MemPalace"}

    def test_backup_excludes_locks_and_keeps_the_last_ones(self):
        a = self.agent()
        patch.BACKUP_DIR.mkdir()
        for i in range(patch.KEEP_BACKUPS + 1):
            (patch.BACKUP_DIR / f"mempalace-2026-01-{i + 1:02}_1000.tar.gz").write_text("alt")
        by_hand = patch.BACKUP_DIR / "mempalace-2026-01-01_1000-before-x.tar.gz"
        by_hand.write_text("alt")
        dest = a.backup()
        import tarfile
        with tarfile.open(dest) as tar:
            names = tar.getnames()
        self.assertIn(".mempalace/palace/chroma.sqlite3", names)
        self.assertFalse([n for n in names if "/locks" in n])
        self.assertTrue(by_hand.exists())
        self.assertEqual(len(list(patch.BACKUP_DIR.glob("mempalace-2*.tar.gz"))), patch.KEEP_BACKUPS + 1)

    def test_successful_update(self):
        a = self.agent()
        a.update()
        c = self.checks(a)
        self.assertEqual(c["Backup"].level, OK)
        self.assertEqual(c["Update"].level, OK)
        self.assertEqual((lib.load_state("mempalace"), self.loaded), ({}, True))
        self.assertNotIn(["pipx", "install", "--force", "--python", lib.MEMPALACE_PYTHON, "mempalace==3.12.0"],
                         self.commands)

    def test_failed_update_rolls_back_version_and_palace(self):
        a = self.agent(healthy_after_update=False)
        a.update()
        c = self.checks(a)
        self.assertEqual(c["Update"].level, FAIL)
        self.assertIn(["pipx", "install", "--force", "--python", lib.MEMPALACE_PYTHON, "mempalace==3.12.0"],
                      self.commands)
        self.assertEqual((self.home / "palace" / "chroma.sqlite3").read_text(), "v1-daten",
                         "Palast muss aus dem Backup zurückkommen")
        self.assertTrue(list(self.home.parent.glob(".mempalace.broken-*")), "kaputter Stand bleibt zur Analyse")
        self.assertTrue(self.loaded, "Dienst muss am Ende wieder laufen")

    def test_failed_installation_that_already_changed_the_palace(self):
        a = self.agent(install_ok=False)
        a.update()
        self.assertEqual(self.checks(a)["Update"].level, FAIL)
        self.assertEqual((self.home / "palace" / "chroma.sqlite3").read_text(), "v1-daten")
        self.assertEqual((self.loaded, lib.load_state("mempalace")), (True, {}))

    def test_only_the_new_version_itself_counts(self):
        """Something else answers on the port."""
        a = self.agent()
        a._ok = lambda: (True, "3.12.0")
        a.update()
        self.assertIn("es antwortet Version 3.12.0", self.checks(a)["Update"].message)
        self.assertEqual((self.home / "palace" / "chroma.sqlite3").read_text(), "v1-daten")

    def test_new_version_that_does_not_start(self):
        a = self.agent()
        real, starts = a._service, []
        a._service = lambda start: real(start) and not (start and (starts.append(1) or len(starts) == 1))
        a.update()
        self.assertIn("ließ sich nicht starten", self.checks(a)["Update"].message)
        self.assertEqual((self.loaded, lib.load_state("mempalace")), (True, {}))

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
        saved, patch_base.wait_until = patch_base.wait_until, lambda check, *a: check()
        self.addCleanup(setattr, patch_base, "wait_until", saved)

    def test_running_service_is_neither_archived_nor_updated(self):
        a = self.agent()
        self.stuck_service(a)
        a.update()
        self.assertEqual(self.checks(a)["Backup"].level, FAIL)
        self.assertEqual(list(self.home.parent.glob("Backups/*")), [])
        self.assertFalse([c for c in self.commands if c[0] == "pipx"])

    def test_palace_is_not_exchanged_under_a_running_service(self):
        a = self.agent(healthy_after_update=False)
        self.stuck_service(a, after=1)                   # stops for the backup, but not for the rollback
        a.update()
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
                a.update()
                self.assertIn("Palast nicht angefasst, Dienst bleibt gestoppt", self.checks(a)["Update"].message)
                self.assertFalse(self.loaded, "unklare Software darf nicht auf dem migrierten Palast starten")
                self.assertEqual(list(self.home.parent.glob(".mempalace.broken-*")), [])
                self.commands.clear()

    def test_without_network_the_untouched_service_goes_on(self):
        """Neither version could be installed: the old software and its data were never replaced."""
        a = self.agent()
        inner = patch.run
        patch.run = lambda cmd, **kw: (1, "no network") if cmd[0] == "pipx" else inner(cmd, **kw)
        a.update()
        self.assertEqual(self.checks(a)["Update"].level, FAIL)
        self.assertIn("Dienst läuft weiter", self.checks(a)["Update"].message)
        self.assertTrue(self.loaded)

    def test_damaged_archive_leaves_a_complete_palace_and_a_stopped_service(self):
        a = self.agent(healthy_after_update=False)
        real = a.backup

        def backup():
            path = real()
            path.write_bytes(path.read_bytes()[:-60])      # ends in the middle
            return path
        a.backup = backup
        a.update()
        self.assertIn("Dienst bleibt gestoppt", self.checks(a)["Update"].message)
        self.assertEqual((self.home / "palace" / "chroma.sqlite3").read_text(), "v2-migriert")
        self.assertFalse(self.loaded)
        self.assertEqual(list(self.home.parent.glob(".mempalace.*")), [])

    def test_rolled_back_only_if_the_old_version_works(self):
        log = []
        self.addCleanup(setattr, patch, "log_change", patch.log_change)
        patch.log_change = lambda *x, **k: log.append(x[4])
        a = self.agent(healthy_after_update=False)
        a._ok = lambda: (False, "Suche fehlgeschlagen")
        a.update()
        self.assertEqual(log, ["failed"])
        self.assertIn("läuft aber NICHT", self.checks(a)["Update"].message)

    def test_hanging_launchctl_does_not_count_as_stopped(self):
        a = self.agent()
        saved, patch_base.wait_until = patch_base.wait_until, lambda check, *a: check()
        self.addCleanup(setattr, patch_base, "wait_until", saved)
        patch.run = lambda cmd, **kw: (124, "Timeout")
        self.assertFalse(a._service(start=False))

    def test_mark_stays_until_the_service_works(self):
        a = self.agent()
        inner = patch.run
        patch.run = lambda cmd, **kw: (1, "no network") if cmd[0] == "pipx" else inner(cmd, **kw)      # nothing replaced, goes on
        for works in (False, True):
            a._ok = lambda works=works: (works, "Suche fehlgeschlagen")
            lib.save_state("mempalace", {})
            a.update()
            self.assertEqual(bool(lib.load_state("mempalace")), not works)

    def test_mark_is_written_before_the_first_change(self):
        a = self.agent(healthy_after_update=False)
        with mock.patch.object(patch, "save_state", side_effect=OSError("disk full")):
            a.update()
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
                    a.update()
                self.assertEqual((self.loaded, bool(lib.load_state("mempalace").get("held"))), (False, True))
                self.commands.clear()

    def test_unsafe_state_is_kept_over_the_next_runs(self):
        """The next daily run must neither start the service nor push the good backup out with new ones."""
        a = self.agent(healthy_after_update=False)
        a._restore = lambda backup: "disk full"
        a.update()
        self.assertFalse(self.loaded)
        backups = sorted(patch.BACKUP_DIR.iterdir())
        for _ in range(2):
            b, loaded = PatchAgent("daily").mempalace, self.loaded
            b.update()
            self.assertEqual((self.checks(b)["Dienst"].level, loaded, self.loaded), (FAIL, False, False))
            self.assertIn(str(backups[-1]), self.checks(b)["Dienst"].message)
        self.assertEqual(sorted(patch.BACKUP_DIR.iterdir()), backups)
        self.loaded = True                                 # started by hand after the repair
        b._ok = lambda: (False, "kaputt")
        b.update()
        self.assertTrue(lib.load_state("mempalace"))
        b._ok = lambda: (True, "")
        b.update()
        self.assertEqual((lib.load_state("mempalace"), self.checks(b)["Backup"].level), ({}, OK))

    def test_no_update_still_backs_up(self):
        a = self.agent(latest="3.12.0")
        a.update()
        c = self.checks(a)
        self.assertEqual(c["Backup"].level, OK)
        self.assertNotIn("Update", c)
        self.assertFalse([cmd for cmd in self.commands if cmd[0] == "pipx"])

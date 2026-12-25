"""Tests for the release channel."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_base as patch_base
from agents.patch import PatchAgent
import lib
from lib import FAIL, OK, WARN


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
        self.addCleanup(self.tmp.cleanup)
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
        for saved in self.saved:
            self.addCleanup(setattr, *saved)
        release.approved = lambda sha: True
        self.restored, self.backups, self.backup_ok, self.restore_result = [], [], True, None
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

    def sh(self, *cmd, cwd=None):
        lib.subprocess.run(cmd, cwd=cwd or self.repo, check=True, capture_output=True, timeout=60)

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
        a = PatchAgent("daily", dry_run=dry_run, channel="release", retry_failed=retry)
        a.k8s_ready, a.webui.backup = (lambda: True), lambda: (self.backups.append(1), Path("webui.db") if self.backup_ok else None)[1]
        a.webui.rollout, a.webui.started = (lambda: str(self.rollout)), lambda version: self.started
        a.webui.pulled, a.webui.migrated = (lambda version: False), lambda backup: True
        a.webui.restore = lambda path, version: (self.restored.append((self.revision, path.name, version)),
                                                        self.restore_result or (True, path.name))[1]
        a.wait = lambda check, *x: check()
        def components(pins):
            self.log.append(("components", pins["n"]))
            if self.component_fails:
                a.r.add("mlx-lm", "Update", FAIL, "kaputt")
        a.pinned_components = components
        a.recovery.update = a.scan.update = lambda: None
        a.brew.update = a.docker.update = lambda: self.fail("release channel must not update unpinned software")
        return a.run()

    def head_tag(self):
        return lib.git("describe", "--tags", "--exact-match")[1]

    def test_newest_is_numeric_and_ignores_prereleases(self):
        self.assertEqual(self.release.newest(["v1.9.0", "v1.10.0", "v2.0.0-rc1", "x", "v1.2"]), "v1.10.0")
        self.assertEqual(self.release.newest([]), "")

    def test_missing_approval_blocks_before_any_cluster_change(self):
        self.tag("v1.0.0")
        expected = self.sha("v1.0.0")
        self.sh("git", "checkout", "-q", self.start)
        seen = []
        self.release.approved = lambda sha: seen.append(sha) or False
        self.assertEqual(self.sync().level, FAIL)
        self.assertEqual(seen, [expected])
        self.assertEqual((self.revision, self.log, self.restored, self.backups, self.sha("HEAD")), ("main", [], [], [], self.start))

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
        calls, agent = [], PatchAgent("daily")
        agent.wait, agent.webui.rollout = lambda check, *a: check(), lambda: "7"
        agent.webui.migrated = lambda backup: True
        agent.webui.restore = lambda path, version: calls.append((path, version)) or (True, path.name)
        back = lambda started: agent.webui.db_back(lambda: True, "0.14.0", "0.14.3", Path("webui.db"), "7", started)  # noqa: E731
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
                a = PatchAgent("daily", channel="release")
                a.recovery.update = a.scan.update = lambda: None
                a.k8s_ready, a.webui.backup = (lambda: True), lambda: self.fail("no backup needed")
                a.webui.rollout = lambda name=name: "" if name == "rollout" else "1"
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
        a = PatchAgent("daily")
        a.pins = {"mlx-lm": "1.2.3"}
        saved, patch_base.http_json = patch_base.http_json, lambda *x, **k: self.fail("asked PyPI")
        try:
            self.assertEqual((a.wanted("mlx-lm"), a.wanted("mempalace")), ("1.2.3", ""))
        finally:
            patch_base.http_json = saved

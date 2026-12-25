"""Tests for commits and reverts of the ops agents, with throwaway repositories."""
import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_webui as patch
import lib


class TestGitOps(unittest.TestCase):
    """Commit/push/revert in a real throwaway repo with its own remote (never in the real mac-setup)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote, self.repo = root / "remote.git", root / "repo"
        sh = lambda *c, cwd=root: lib.subprocess.run(c, cwd=cwd, check=True, capture_output=True, timeout=60)  # noqa: E731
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
        return self.git("--git-dir", str(self.remote), "show", "main:values.yaml")

    def remote_head(self):
        """The commit itself: a published one that leaves values.yaml alone must not go unnoticed."""
        return self.git("--git-dir", str(self.remote), "rev-parse", "main")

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
        lib.subprocess.run(["git", "remote", "set-url", "--push", "origin", "/nicht/da"], cwd=self.repo, check=True, timeout=60)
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
        return lib.subprocess.run(["git", *cmd], cwd=self.repo, check=True, capture_output=True, text=True, timeout=60).stdout.strip()

    def refused(self, *words):
        """Neither push nor revert may change anything: not the remote, HEAD, index or files."""
        def state():
            return (self.git("rev-parse", "HEAD"), self.git("status", "--porcelain=v1", "--branch"), self.git("diff", "HEAD"),
                    self.git("diff", "--cached"), self.git("ls-remote", "origin", "refs/heads/main"),
                    {p.name: p.read_bytes() for p in self.repo.iterdir() if p.is_file()})
        before = state()
        for change in (lambda: lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x"),
                       lambda: lib.gitops_revert(self.first, "revert: x")):
            ok, why = change()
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
        real, before = lib.git, self.remote_head()
        self.addCleanup(setattr, lib, "git", real)
        for meanwhile in (("commit", "-q", "--allow-empty", "-m", "unfinished work"), ("checkout", "-q", "-b", "feature")):
            with self.subTest(meanwhile[0]):
                def git(*a, meanwhile=meanwhile, **k):
                    result = real(*a, **k)
                    if a[0] == "commit":
                        self.assertEqual(real(*meanwhile)[0], 0)
                    return result
                lib.git = git
                ok, why = lib.gitops_push(self.values, lambda t: patch.set_webui_image(t, "0.14.0"), "chore: x")
                self.assertFalse(ok)
                self.assertIn("nichts gepusht", why)
                self.assertEqual(self.remote_head(), before)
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
                    self.assertEqual((real("add", "-A")[0], real("commit", "-q", "--amend", "--no-edit")[0]), (0, 0))
                return result
            return git
        for name, text in (("notes.txt", "private"), ("values.yaml", "image: x:9\n")):
            with self.subTest(name):
                before = self.remote_head()
                lib.git = amended(lambda name=name, text=text: (self.repo / name).write_text(text))
                ok, why = change()
                lib.git = real
                self.assertEqual((ok, self.remote_head()), (False, before))
                self.assertIn("nichts gepusht", why)
                self.git("reset", "-q", "--hard", "origin/main")
        ok, commit = change()
        self.assertTrue(ok, commit)
        lib.git = amended(lambda: (self.repo / "notes.txt").write_text("private"))
        self.assertFalse(lib.gitops_revert(commit, "revert: x")[0])
        self.assertEqual(self.remote_head(), commit)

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

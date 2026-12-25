"""Tests for the shared functions: versions, state, change log, locks, cluster selection."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import lib
from lib import version_kind


class TestVersions(unittest.TestCase):
    def test_kinds(self):
        self.assertIsNone(version_kind("v3.3.19", "v3.3.19"))
        self.assertIsNone(version_kind("0.13.5", "0.13.4"))
        self.assertEqual(version_kind("v3.3.8", "v3.3.19"), "patch")   # numeric, not alphabetical
        self.assertEqual(version_kind("v1.12.8", "v1.15.1"), "minor")
        self.assertEqual(version_kind("0.32.2", "1.0.0"), "major")
        self.assertEqual(version_kind("4.100.1,247138", "4.101.0,247714"), "minor")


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
    EXEMPT = ("README.md", "LICENSE", ".gitignore", "dotfiles/", "docs/", "ops/test_lib.py")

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

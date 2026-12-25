"""Tests for the shared functions: versions, state, change log, locks, cluster selection."""
import ast
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # first: language, state folder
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
            testing.real_run(["kubectl", "get", "pods"])
            testing.real_run(["git", "status"])
        finally:
            lib.subprocess.run = saved
        self.assertEqual(seen, [["kubectl", *lib.ENVIRONMENT.kubectl, "get", "pods"], ["git", "status"]])
        self.assertIn("--context", seen[0])

    def test_no_kubectl_in_shell_strings(self):   # those would bypass the check above
        def shell_commands(source):
            """Every text (not list) that a call of …run( or …sh( gets, also through a variable or spread over lines."""
            tree = ast.parse(source)
            values = {}                    # everything a name ever stands for, in whatever function
            for n in ast.walk(tree):
                for t in n.targets if isinstance(n, ast.Assign) else ():
                    if isinstance(t, ast.Name):
                        values.setdefault(t.id, []).append(n.value)
            for n in ast.walk(tree):
                if isinstance(n, ast.Call) and n.args and getattr(n.func, "attr", getattr(n.func, "id", "")) in ("run", "sh", "Popen"):
                    for arg in values.get(n.args[0].id, []) if isinstance(n.args[0], ast.Name) else [n.args[0]]:
                        if not isinstance(arg, (ast.List, ast.Tuple, ast.ListComp)):
                            yield "".join(str(c.value) for c in ast.walk(arg) if isinstance(c, ast.Constant))
        for bad in ('run("kubectl get x")', 'run(\n  f"cd {d} && kubectl get x")', 'c = "kubectl get x"\nlib.run(c)', 'c = "kubectl get x"\nrun(c)\nc = []'):
            self.assertTrue([c for c in shell_commands(bad) if "kubectl " in c], bad)
        for path in lib.OPS_DIR.rglob("*.py"):
            if not path.name.startswith("test_"):
                self.assertEqual([c for c in shell_commands(path.read_text()) if "kubectl " in c], [], path.name)


class TestHostLock(unittest.TestCase):
    def test_second_run_waits_or_gives_up(self):
        import threading
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sub" / "host.lock"
            with lib.Lock(path):
                for wait in (0, 0.2):                      # at once, or when the time is over
                    with self.assertRaises(SystemExit), lib.Lock(path, wait=wait):
                        self.fail("two at the same time")
            taken, go = threading.Event(), threading.Event()

            def hold():
                with lib.Lock(path):
                    taken.set()
                    go.wait(10)
            t = threading.Thread(target=hold, daemon=True)
            t.start()
            self.assertTrue(taken.wait(5))
            threading.Timer(0.3, go.set).start()
            with lib.Lock(path, wait=5):
                self.assertTrue(go.is_set())
            t.join(5)
            self.assertFalse(t.is_alive())


class TestNoPersonalPaths(unittest.TestCase):
    """The platform runs from any checkout: no user name, home path, checkout path or repo owner in code or manifests."""
    # README (badges, clone URL), the personal reference ~/.zshrc and docs/ may name them
    EXEMPT, EXEMPT_DIRS = ("README.md", "LICENSE", ".gitignore", "ops/test_lib.py"), ("dotfiles/", "docs/")

    def test_repo_files(self):
        import re as _re
        from lib import REPO_DIR
        bad = _re.compile(r"/Users/[a-z]|com\.yavuz\.|yavuzselim28|(?:~|\$HOME)/mac-setup")
        rc, out = lib.run(["git", "ls-files", "--cached", "--others", "--exclude-standard"], cwd=REPO_DIR)
        self.assertEqual(rc, 0, out)
        hits = []
        for name in out.splitlines():
            path = REPO_DIR / name
            if name in self.EXEMPT or name.startswith(self.EXEMPT_DIRS) or not path.is_file():
                continue
            text = path.read_text(errors="ignore")
            hits += [f"{name}: {line}" for line in text.splitlines() if bad.search(line)]
        # the migration in launchd.sh names the old label prefix in a comment
        self.assertEqual([h for h in hits if not h.startswith("scripts/launchd.sh: # Labels: ")], [])

    def test_plists_render(self):
        import plistlib
        import subprocess
        from lib import REPO_DIR
        for tmpl in ("memory/mempalace.plist.tmpl", "ops/launchd/ops-daily.plist.tmpl", "ops/launchd/ops-watch.plist.tmpl"):
            out = subprocess.run(["bash", "-c", '. "$0/scripts/launchd.sh"; launchd_render "$0/$1"', str(REPO_DIR), tmpl],
                                 capture_output=True, check=True, timeout=30).stdout
            plist = plistlib.loads(out)
            self.assertTrue(plist["Label"].startswith("local-ai-platform."))
            self.assertNotIn(b"@HOME@", out)
            self.assertNotIn(b"@REPO@", out)
            self.assertNotIn(b"@NAME@", out)


class TestPrivateFile(unittest.TestCase):
    def test_only_leftovers_of_the_same_automatic_backup_go(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d)
            stay = (".webui-manual-export.part", ".webui-2026-12-01_093000-before-x.db.part", ".mempalace-2026-12-01_093000.tar.gz.part",
                    ".webui-2026-12-01_093000.db", "webui-2026-12-01_093000.db", "webui-2026-12-01_093000.db.part", ".webui-x-2026-12-01_093000.db.part")
            for name in (*stay, ".webui-2026-12-01_093000.db.part", ".webui-2026-12-01_093000-2.db.part"):
                (folder / name).write_text("x")
            with lib.private_file(folder / "webui-by-hand.db") as part:
                part.write_text("new")
            self.assertEqual(len(list(folder.iterdir())), 10)                   # another name: nothing is cleared up
            with lib.private_file(folder / "webui-2026-12-02_093000.db") as part:
                part.write_text("new")
            self.assertEqual({f.name for f in folder.iterdir()}, {*stay, "webui-by-hand.db", "webui-2026-12-02_093000.db"})

"""Tests for the order of a patch run."""
import json
import unittest

import testing  # noqa: F401  (first: language, state folder)
import agents.patch as patch
import lib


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

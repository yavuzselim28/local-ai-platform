"""Tests for the order of a patch run."""
import json
import unittest
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_host as host
from agents.patch import PatchAgent
import lib


class TestPatchModes(unittest.TestCase):
    """One daily run updates everything (no separate Sunday run since 2026-12-14)."""
    def calls(self, k8s=True):
        a = PatchAgent("daily", dry_run=True)
        seen = []
        for name in ("brew", "docker", "webui", "k8s", "mlxlm", "mempalace"):
            getattr(a, name).update = lambda n=name: seen.append(n)
        a.k8s_ready, a.rotation = (lambda: k8s), lambda: seen.append("rotation")
        a.run()
        return seen, a.r

    def test_daily_runs_everything(self):
        self.assertEqual(self.calls()[0], ["brew", "docker", "webui", "k8s", "rotation", "mlxlm", "mempalace"])

    def test_without_k8s_skips_k8s_parts_as_info(self):
        seen, r = self.calls(k8s=False)
        self.assertEqual(seen, ["brew", "docker", "mlxlm", "mempalace"])
        self.assertEqual(r.level, lib.INFO)

    def test_docker_desktop_never_via_brew(self):
        """2026-12-14: the cask needs sudo; brew quit Docker anyway and every pod restarted."""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["brew", "outdated"]:
                return 0, json.dumps({"formulae": [], "casks": [{"name": "docker-desktop"}]})
            return 0, ""
        with mock.patch.multiple(host, run=fake_run, log_change=lambda *a, **k: None):
            PatchAgent("daily").brew.update()
        self.assertFalse(any("upgrade" in c for c in calls))

    def test_mlx_lm_goes_back_if_the_test_cannot_even_run(self):
        installed, a = [], PatchAgent("daily")
        a.pins = {"mlx-lm": "2.0"}
        run = lambda cmd, **kw: (0, "1.0") if cmd[0] != "pipx" else (installed.append(cmd[-1]), (0, ""))[1]  # noqa: E731
        with mock.patch.multiple(host, run=run, http_status=lambda url: None, log_change=lambda *x, **k: None,
                                 ai_stack=mock.Mock(side_effect=OSError("no such file"))):
            a.mlxlm.update()
        self.assertEqual((installed, a.r.level), (["mlx-lm==2.0", "mlx-lm==1.0"], lib.FAIL))
        self.assertIn("no such file", a.r.checks[-1].message)

    def test_docker_desktop_uses_own_updater(self):
        calls, versions = [], iter([("4.101.0", "4.102.0"), ("4.102.0", "")])
        a = PatchAgent("daily")
        a.k8s_ready, a.wait = (lambda: True), lambda check, *x: check()
        with mock.patch.multiple(host, run=lambda cmd, **kw: (calls.append(cmd), (0, ""))[1], log_change=lambda *a, **k: None,
                                 docker_desktop_update=lambda: next(versions)):
            a.docker.update()
        self.assertIn(["docker", "desktop", "update", "--quiet"], calls)
        self.assertEqual(a.r.level, lib.OK)

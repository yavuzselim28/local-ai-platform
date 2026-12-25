"""Tests for the order of a patch run."""
import contextlib
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_base as patch_base
import agents.patch_host as host
from agents.patch import PatchAgent
import lib


class TestPatchModes(unittest.TestCase):
    """One daily run updates everything (no separate Sunday run since 2026-12-14)."""
    def calls(self, k8s=True):
        a = PatchAgent("daily", dry_run=True)
        seen = []
        for name in ("brew", "docker", "webui", "k8s", "mlxlm", "mempalace", "recovery", "scan"):
            getattr(a, name).update = lambda n=name: seen.append(n)
        a.k8s_ready, a.rotation = (lambda: k8s), lambda: seen.append("rotation")
        a.run()
        return seen, a.r

    def test_daily_runs_everything(self):
        self.assertEqual(self.calls()[0], ["brew", "docker", "webui", "k8s", "rotation", "mlxlm", "mempalace", "recovery", "scan"])

    def test_without_k8s_skips_k8s_parts_as_info(self):
        seen, r = self.calls(k8s=False)
        self.assertEqual(seen, ["brew", "docker", "mlxlm", "mempalace", "recovery", "scan"])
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
                                 ai_stack=mock.Mock(side_effect=OSError("no such file"))), mock.patch.object(a.mlxlm, "_evaluate", lambda: None):
            a.mlxlm.update()
        self.assertEqual((installed, a.r.level), (["mlx-lm==2.0", "mlx-lm==1.0"], lib.FAIL))
        self.assertIn("no such file", a.r.checks[-1].message)

    def test_mlx_lm_says_so_if_the_old_version_does_not_come_back(self):
        a, log = PatchAgent("daily"), []
        a.pins = {"mlx-lm": "2.0"}
        run = lambda cmd, **kw: (0, "1.0") if cmd[0] != "pipx" else (1 if cmd[-1] == "mlx-lm==1.0" else 0, "")  # noqa: E731
        with mock.patch.multiple(host, run=run, http_status=lambda url: None, log_change=lambda *x, **k: log.append(x[4]),
                                 ai_stack=mock.Mock(side_effect=OSError("no such file"))), mock.patch.object(a.mlxlm, "_evaluate", lambda: None):
            a.mlxlm.update()
        self.assertEqual((log, a.r.level), (["failed"], lib.FAIL))

    def mlx_update(self, evaluate, stack=lambda *a: contextlib.nullcontext(True), status=lambda url: None):
        """(installed versions, [(name, level)] of the report) of an update that passes the live test."""
        installed, a = [], PatchAgent("daily")
        a.pins = {"mlx-lm": "2.0"}
        run = lambda cmd, **kw: (0, "1.0") if cmd[0] != "pipx" else (installed.append(cmd[-1]), (0, ""))[1]  # noqa: E731
        with mock.patch.multiple(host, run=run, http_status=status, log_change=lambda *x, **k: None, ai_stack=stack), \
                mock.patch.object(a.mlxlm, "_test_ai_stack", lambda: (True, "")), \
                mock.patch.multiple(host.evaluation, evaluate=evaluate, save=lambda r: None):
            a.mlxlm.update()
        return installed, [(c.name, c.level) for c in a.r.checks]

    def test_mlx_lm_quality_is_only_advice(self):
        def result(speed, *lost):
            return {"tasks": {i: {"ok": i not in lost, "print": "x", "group": "code"} for i in "abc"},
                    "speed": {"qwen-fast": {"tokens_s": speed, "memory_gb": 16.0}}}
        for after, level in ((result(17), lib.OK), (result(17, "a"), lib.OK), (result(17, "a", "b"), lib.WARN), (result(9), lib.WARN)):
            with self.subTest(after=after):
                answers = iter([result(17), after])
                self.assertEqual(self.mlx_update(answers.__next__), (["mlx-lm==2.0"], [("Update", lib.OK), ("ai eval", level)]))

    def test_mlx_lm_update_does_not_depend_on_the_questions(self):
        self.assertEqual(self.mlx_update(mock.Mock(side_effect=KeyError("x"))), (["mlx-lm==2.0"], [("ai eval", lib.WARN), ("Update", lib.OK)]))

    def test_mlx_lm_is_not_replaced_while_it_runs(self):
        @contextlib.contextmanager
        def stays(*a):
            yield True
            raise patch_base.StackLeft("still there")
        self.assertEqual(self.mlx_update(lambda: {}, stays), ([], [("Update", lib.WARN)]))

    def test_mlx_lm_waits_if_the_stack_is_started_during_the_evaluation(self):
        started = []
        result = self.mlx_update(lambda: started.append(1) or {}, status=lambda url: 200 if started else None)
        self.assertEqual(result, ([], [("Update", lib.INFO)]))

    def test_a_stack_started_for_a_test_leaves_nothing_behind(self):
        """Also if the launcher dies without ending its servers, or does not listen."""
        for launcher in ("sleep 60 & echo $!; exec sleep 60", "trap '' TERM; sleep 60 & echo $!; while :; do sleep 1; done"):
            with self.subTest(launcher):
                proc = subprocess.Popen(["bash", "-c", launcher], stdout=subprocess.PIPE, text=True, start_new_session=True)
                child = int(proc.stdout.readline())
                self.assertTrue(patch_base.end_group(proc, patience=0.5))
                proc.stdout.close()
                self.assertIsNotNone(proc.returncode)
                self.assertNotIn(subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True, text=True).stdout.strip()[:1], tuple("SRI"))

    def test_pipx_accepts_environments_of_an_older_pipx(self):
        """Without the entry pipx 1.22 refuses every other version, also the way back (2026-12-25)."""
        with tempfile.TemporaryDirectory() as d, mock.patch.object(lib, "PIPX_VENVS", Path(d)):
            record = Path(d) / "x/pipx_metadata.json"
            record.parent.mkdir()
            for before, after in ((None, []), ([], []), (["wheel"], ["wheel"])):        # what is known stays
                record.write_text(json.dumps({"main_package": {"package": "x", **({} if before is None else {"preinstall_packages": before})}}))
                record.chmod(0o600)
                self.assertEqual(patch_base.pipx_install("x", "2.0", "py"), ["pipx", "install", "--force", "--python", "py", "x==2.0"])
                self.assertEqual(json.loads(record.read_text()), {"main_package": {"package": "x", "preinstall_packages": after}})
                self.assertEqual(record.stat().st_mode & 0o777, 0o600)
            record.write_text(json.dumps({"main_package": {}}))
            with mock.patch.object(patch_base.os, "replace", side_effect=OSError("disk full")):
                patch_base.pipx_install("x", "2.0")
            self.assertEqual([p.name for p in Path(d).rglob("*")], ["x", record.name])        # nothing left behind
            for broken in ("[]", "{"):
                record.write_text(broken)
                self.assertEqual(patch_base.pipx_install("x", "2.0")[-1], "x==2.0")
                self.assertEqual(record.read_text(), broken)
            self.assertEqual(patch_base.pipx_install("missing", "2.0")[-1], "missing==2.0")

    def test_a_stack_that_cannot_be_ended_is_reported(self):
        with mock.patch.multiple(patch_base, model_ready=lambda: False, wait_until=lambda *a: True, end_group=lambda proc: False), \
                mock.patch.object(patch_base.subprocess, "Popen"):
            with self.assertRaises(patch_base.StackLeft), patch_base.ai_stack():
                pass
            with self.assertRaises(ValueError) as ctx, patch_base.ai_stack():        # must not be hidden by the other one
                raise ValueError("the real problem")
            self.assertIn("nicht beenden", ctx.exception.__notes__[0])

    def test_waiting(self):
        answers = iter([False, False, True])
        self.assertTrue(patch_base.wait_until(lambda: next(answers), 5, 0.01))
        self.assertTrue(patch_base.wait_until(lambda: True, 0))              # asked at least once
        t0, asked = time.monotonic(), []
        with mock.patch.object(patch_base.time, "time", side_effect=AssertionError("depends on the clock")):
            self.assertFalse(patch_base.wait_until(lambda: asked.append(1), 0.2, 60))
        self.assertLess(time.monotonic() - t0, 2)                            # not a whole interval
        self.assertEqual(len(asked), 2)                                      # and a last time at the end

    def test_docker_desktop_uses_own_updater(self):
        calls, versions = [], iter([("4.101.0", "4.102.0"), ("4.102.0", "")])
        a = PatchAgent("daily")
        a.k8s_ready, a.wait = (lambda: True), lambda check, *x: check()
        with mock.patch.multiple(host, run=lambda cmd, **kw: (calls.append(cmd), (0, ""))[1], log_change=lambda *a, **k: None,
                                 docker_desktop_update=lambda: next(versions)):
            a.docker.update()
        self.assertIn(["docker", "desktop", "update", "--quiet"], calls)
        self.assertEqual(a.r.level, lib.OK)

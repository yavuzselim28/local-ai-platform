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

    def check(self, pods, replicas="0"):
        def fake_run(cmd, **kw):
            if "pods" in cmd:
                return 0, json.dumps({"items": pods})
            return 0, replicas   # ollama-replicas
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

    def test_incluster_ollama_running_is_warned(self):
        c = self.check([pod("a")], replicas="1")
        self.assertEqual(c["In-Cluster-Ollama"].level, WARN)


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


if __name__ == "__main__":
    unittest.main(verbosity=2)

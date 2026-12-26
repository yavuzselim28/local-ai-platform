"""Tests for the health check."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.health as health
import agents.patch_host as host
from agents.patch import PatchAgent
import lib
from lib import FAIL, INFO, OK, Result, WARN


def pod(name, phase="Running", ready=True, restarts=0, waiting=None, ns="argocd"):
    state = {"waiting": {"reason": waiting}} if waiting else {"running": {}}
    return {"metadata": {"namespace": ns, "name": name},
            "status": {"phase": phase, "containerStatuses": [{"name": "c", "ready": ready,
                                                              "restartCount": restarts, "state": state}]}}


class TestPodCheck(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for module, name, value in ((lib, "STATE_DIR", Path(tmp.name)), (health, "run", None)):
            p = mock.patch.object(module, name, value)
            p.start()
            self.addCleanup(p.stop)

    def check(self, pods):
        def fake_run(cmd, **kw):
            return 0, json.dumps({"items": pods})
        health.run = fake_run
        r = Result("health")
        health.check_pods(r)
        return {c.name: c for c in r.checks}

    def test_crashloop_with_phase_running_is_fail(self):
        # exactly the mistake Holmes made: phase "Running", but the container in CrashLoopBackOff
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


class TestMonitoring(unittest.TestCase):
    def check(self, apps=None, alerts=(), rc=0, on=True):
        r = Result(agent="health")
        state = {"sync": "Synced", "health": "Healthy"}
        apps = {"monitoring": state, "monitoring-key": state} if apps is None else apps
        out = json.dumps({"data": {"alerts": [{"state": s, "labels": {"alertname": n, "severity": v}, "annotations": {}} for n, s, v in alerts]}})
        with mock.patch.multiple(health, argo_app=lambda name: apps.get(name, {}), run=lambda *a, **k: (rc, out),
                                 ENVIRONMENT=mock.Mock(monitored=on)):
            health.check_monitoring(r)
        return [(c.level, c.message) for c in r.checks]

    def test_states(self):
        self.assertEqual(self.check(on=False), [])
        self.assertEqual(self.check(apps={})[0][0], INFO)
        self.assertEqual(self.check(apps={}, rc=1)[0][0], WARN)            # not missing, only not known
        self.assertEqual(self.check(apps={"monitoring": {"sync": "Synced", "health": "Degraded"}})[0][0], WARN)
        self.assertEqual(self.check(rc=1)[0][0], WARN)
        self.assertEqual(self.check()[0][0], OK)

    def test_only_alerts_that_fire_and_matter(self):
        self.assertEqual(self.check(alerts=[("A", "pending", "critical"), ("B", "firing", "info")])[0][0], OK)
        self.assertEqual(self.check(alerts=[("A", "firing", "critical"), ("B", "firing", "warning"), ("B", "firing", "warning")]), [(WARN, "A B")])


class TestVersionsOfTheCluster(unittest.TestCase):
    def test_monitoring(self):
        r = Result(agent="health")
        tags = {"prometheus/prometheus": ["v3.9.0", "v3.18.1", "v3.17.0"], "grafana/grafana": ["v13.4.1", "v13.5.0"],
                "kubernetes/kube-state-metrics": ["kube-state-metrics-helm-chart-9.0.0", "v2.21.0"]}
        images = {"prometheus": "v3.17.0", "grafana": "13.4.1", "kube-state-metrics": "v2.21.0"}
        with mock.patch.multiple(health, run=lambda *a, **k: (1, ""), http_json=lambda *a, **k: None, docker_desktop_update=lambda: ("", ""),
                                 _gh_releases=lambda repo, limit=40: tags.get(repo, []), ENVIRONMENT=mock.Mock(monitored=True),
                                 _image_tag=lambda ns, deploy: images[deploy] if ns == "monitoring" else ""):
            health.check_updates(r, True)
        self.assertEqual([(u.component, u.latest) for u in r.updates], [("Prometheus", "v3.18.1"), ("Grafana", "13.5.0")])

    def test_patch_and_newest_version_whatever_the_date(self):
        r = Result(agent="health")
        tags = {"argoproj/argo-cd": ["v3.6.7"], "envoyproxy/gateway": ["v1.10.4", "v1.9.9", "v1.12.0", "v1.11.0"]}
        with mock.patch.multiple(health, run=lambda *a, **k: (1, ""), http_json=lambda *a, **k: None, docker_desktop_update=lambda: ("", ""),
                                 _gh_releases=lambda repo, limit=40: tags.get(repo, []),
                                 _image_tag=lambda ns, deploy: {"argocd": "v3.6.7", "envoy-gateway-system": "v1.10.1"}.get(ns, "")):
            health.check_updates(r, True)
        self.assertEqual([(u.component, u.latest, u.kind) for u in r.updates], [("Envoy Gateway", "v1.10.4", "patch"), ("Envoy Gateway", "v1.12.0", "minor")])


class TestRobustness(unittest.TestCase):
    """Crash of 2026-12-03: brew wrote a warning to stderr, run() appended it to the JSON → JSONDecodeError."""

    def test_run_stdout_only_keeps_json_parseable(self):
        cmd = """echo '{"formulae": []}'; echo 'Warning: something' >&2"""
        rc, out = lib.run(cmd, stderr=False)
        self.assertEqual(json.loads(out), {"formulae": []})
        rc, out = lib.run(cmd)                       # default: combined as before
        self.assertIn("Warning", out)

    def test_run_stdout_only_shows_stderr_on_failure(self):
        rc, out = lib.run("echo kaputt >&2; exit 3", stderr=False)
        self.assertEqual((rc, out), (3, "kaputt"))

    def test_brew_upgrade_keeps_running_interpreter(self):
        """Crash of 2026-12-10: brew upgraded python@3.15 and deleted the Cellar this process ran from."""
        calls = []
        def fake_run(cmd, **kw):
            calls.append(cmd)
            if cmd[:2] == ["brew", "outdated"]:
                return 0, json.dumps({"formulae": [{"name": "python@3.15"}], "casks": []})
            return 0, ""
        saved_run, saved_log = host.run, host.log_change
        host.run, host.log_change = fake_run, lambda *a, **k: None
        try:
            PatchAgent("daily").brew.update()
        finally:
            host.run, host.log_change = saved_run, saved_log
        upgrade = next(c for c in calls if "upgrade" in c)
        self.assertIn("HOMEBREW_NO_INSTALL_CLEANUP=1", upgrade)
        self.assertLess(calls.index(["brew", "cleanup"]), calls.index(upgrade))

    def test_crashing_check_becomes_warning(self):
        names = ("check_docker_k8s", "check_memory_disk", "check_ai_stack", "check_secrets", "check_repo")
        saved = {n: getattr(health, n) for n in names}
        def boom(r):
            raise ValueError("Extra data")
        boom.__name__ = "check_repo"
        for n in names[:-1]:
            setattr(health, n, lambda r: False)   # other checks silent (no real Mac access in the test)
        health.check_repo = boom
        try:
            r = health.run_health(with_updates=False)
        finally:
            for n, f in saved.items():
                setattr(health, n, f)
        crashed = [c for c in r.checks if c.name == "check_repo"]
        self.assertEqual(len(crashed), 1)
        self.assertEqual(crashed[0].level, WARN)
        self.assertIn("Extra data", crashed[0].message)

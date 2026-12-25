"""Tests for updates of ArgoCD and Envoy Gateway."""
import contextlib
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_k8s as patch
from agents.patch import PatchAgent
import lib
from agents.scout import heuristic


def manifest(url: str) -> str:
    return f"kind: Deployment\n        image: docker.io/envoyproxy/gateway:{re.search(r'v[0-9.]+[0-9]', url)[0]}@sha256:abc\n"


def gateway_state(gateways, proxies):
    """run() for a cluster with {gateway: programmed} and {gateway: image of its Envoy}; None: the query fails."""
    classes = [{"metadata": {"name": n}, "spec": {"controllerName": c}} for n, c in (
        ("envoy", "gateway.envoyproxy.io/gatewayclass-controller"), ("other", "example.org/controller"))]
    found = [{"metadata": {"name": n, "namespace": "g"}, "spec": {"gatewayClassName": "other" if n == "foreign" else "envoy"}, "status": {"conditions": [{"type": "Programmed", "status": str(up)}]}}
             for n, up in (gateways or {}).items()]
    label = "gateway.envoyproxy.io/owning-gateway-"
    running = [{"metadata": {"labels": {label + "name": n, label + "namespace": "g"}},
                "spec": {"template": {"spec": {"containers": [{"name": "envoy", "image": "e:v9"}, *([{"name": "shutdown-manager", "image": i}] if i else [])]}}}}
               for n, i in (proxies or {}).items()]

    def run(cmd, **k):
        state, items = ((proxies, running) if "deploy" in cmd else (gateways, classes) if "gatewayclasses.gateway.networking.k8s.io" in cmd
                        else (gateways, found))
        return int(state is None), "" if state is None else json.dumps({"items": items})
    return run


class TestK8sUpdates(unittest.TestCase):
    def setUp(self):
        self.saved = {k: getattr(patch, k) for k in ("k8s_versions", "assess")}
        lib.save_state("pending", {})
        self.applied = []

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(patch, k, v)

    def agent(self, assessment, apply_ok=True, current="v1.12.7"):
        patch.k8s_versions = lambda name: (current, ["v1.15.1", "v1.15.0", "v1.12.8", "v1.12.7"])
        patch.assess = lambda u: assessment
        a = PatchAgent("daily").k8s
        def fake_apply(name, cur, target, trigger, ass=None):
            self.applied.append((cur, target, trigger))
            return apply_ok
        a.apply = fake_apply
        return a

    def test_auto_when_model_says_setup_unaffected(self):
        a = self.agent({"source": "daily model", "affects_setup": False, "summary": "ok"})
        a.component("Envoy Gateway")
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "auto")])   # straight to the newest, no separate patch
        self.assertEqual(lib.pending_approvals(), {})

    def test_queued_when_setup_affected_but_patch_still_applied(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": "Annotation entfernt"})
        a.component("Envoy Gateway")
        self.assertEqual(self.applied, [("v1.12.7", "v1.12.8", "auto")])
        item = lib.pending_approvals()["Envoy Gateway"]
        self.assertEqual(item["target"], "v1.15.1")
        self.assertIn("Annotation entfernt", item["reason"])

    def test_queued_without_model(self):
        a = self.agent(heuristic("x", "minor"))
        a.component("Envoy Gateway")
        self.assertIn("nicht vom Modell", lib.pending_approvals()["Envoy Gateway"]["reason"])

    def test_failed_auto_update_is_queued(self):
        a = self.agent({"source": "daily model", "affects_setup": False, "summary": ""}, apply_ok=False)
        a.component("Envoy Gateway")
        self.assertIn("zurückgerollt", lib.pending_approvals()["Envoy Gateway"]["reason"])

    def test_failed_auto_update_is_not_repeated_every_day(self):
        good = {"source": "daily model", "affects_setup": False, "summary": ""}
        for _ in range(2):
            self.agent(good, apply_ok=False).component("Envoy Gateway")
        self.assertEqual([t for _, t, _ in self.applied if t == "v1.15.1"], ["v1.15.1"])
        self.assertIn("gescheitert", lib.pending_approvals()["Envoy Gateway"]["reason"])
        a = self.agent(good)
        patch.k8s_versions = lambda name: ("v1.12.7", ["v1.16.0", "v1.12.7"])     # a newer one gets its own try
        a.component("Envoy Gateway")
        self.assertEqual(self.applied[-1][1], "v1.16.0")

    def test_rollback_must_be_proven(self):
        """A rollback counts only if apply worked, everything is ready and the old image is installed."""
        self.addCleanup(setattr, patch, "run", patch.run)
        self.addCleanup(setattr, patch, "_image_tag", patch._image_tag)
        for apply_back, get, ready, tag, ok in ((0, 0, 0, "v1.12.7", True), (1, 0, 0, "v1.12.7", False), (0, 1, 0, "v1.12.7", False),
                                                (0, 0, 1, "v1.12.7", False), (0, 0, 0, "v1.15.1", False), (0, 0, 0, "", False)):
            with self.subTest(apply_back=apply_back, get=get, ready=ready, tag=tag):
                applied = []

                def run(cmd, applied=applied, apply_back=apply_back, get=get, ready=ready, **k):
                    if cmd[0] == "curl":
                        Path(cmd[cmd.index("-o") + 1]).write_text(manifest(cmd[-1]))
                    elif "create" in cmd:
                        image = re.search(r"image: (.*)", Path(cmd[cmd.index("-f") + 1]).read_text())[1]
                        return 0, f"Deployment|envoy-gateway|{image}"
                    elif "apply" in cmd:
                        applied.append(Path(cmd[-1]).read_text())
                        return (1, "kaputt") if len(applied) == 1 else (apply_back, "")
                    if "json" in cmd:                     # the gateways and their Envoy
                        return gateway_state({"main": True}, {"main": "envoyproxy/gateway:v1.12.7"})(cmd)
                    return (get, "deployment.apps/x") if "get" in cmd else (ready, "timed out") if "rollout" in cmd else (0, "")
                patch.run, patch._image_tag = run, lambda ns, d, tag=tag: tag
                a = PatchAgent("daily").k8s
                self.assertIs(a.apply("Envoy Gateway", "v1.12.7", "v1.15.1", "auto"), False)
                self.assertEqual([next(v for v in ("v1.12.7", "v1.15.1") if v in url) for url in applied], ["v1.15.1", "v1.12.7"])
                self.assertEqual(lib.load_changes()[-1]["result"], "rolled back" if ok else "failed")
                self.assertEqual("NICHT bestätigt" in a.r.checks[-1].message, not ok)

    def test_the_gateways_that_work(self):
        for gateways, proxies, want in (({"a": True, "b": False, "foreign": True}, {"a": "x/y:v1@sha256:0", "b": "x/y:v1"}, {("g", "a"): "v1"}),
                                        ({}, {}, {}), ({"a": True}, {"a": None}, {("g", "a"): ""}), (None, {}, None), ({"a": True}, None, None),
                                        ({"a": True}, {}, None), ({"a": True, "c": True}, {"a": "x/y:v1"}, None)):         # its Envoy is missing
            with self.subTest((gateways, proxies)), mock.patch.object(patch, "run", gateway_state(gateways, proxies)):
                self.assertEqual(patch._gateways(), want)

    def test_what_ran_before_must_run_again_on_the_new_version(self):
        a, b = ("g", "a"), ("g", "b")
        for before, now, ok in (({a: "v0"}, {a: "v1", b: "v0"}, True), ({a: "v0", b: "v0"}, {a: "v1"}, False), ({a: "v0"}, {a: "v0"}, False),
                                ({a: "v0"}, {}, False), ({a: "v0"}, None, False), ({}, {}, True)):
            with self.subTest((before, now)), mock.patch.multiple(patch, rollout_ok=lambda ns: (True, ""), wait_until=lambda check, *a: check()):
                self.assertIs(patch.Kubernetes._ready({"ns": "x", "runs": lambda now=now: now}, "v1", before)[0], ok)
        with mock.patch.multiple(patch, rollout_ok=mock.Mock(side_effect=[(True, ""), (False, "proxy down")]), wait_until=lambda check, *a: check()):
            self.assertEqual(patch.Kubernetes._ready({"ns": "x", "runs": lambda: {a: "v1"}}, "v1", {a: "v0"}), (False, "proxy down"))

    def test_nothing_starts_if_it_is_unknown_what_runs(self):
        a = PatchAgent("daily").k8s
        with mock.patch.multiple(patch, download=lambda *x: True, usable=lambda *x: True), mock.patch.dict(patch.K8S["Envoy Gateway"], runs=lambda: None):
            self.assertIsNone(a.apply("Envoy Gateway", "v1.10.0", "v1.10.1", "auto"))
        self.assertEqual(a.r.checks[-1].level, lib.WARN)

    def test_queue_of_a_retired_component_is_cleared(self):
        lib.save_state("pending", {"ingress-nginx": {"target": "v1.15.1"}, "ArgoCD": {"target": "v4.0.0"}})
        a = PatchAgent("daily").k8s
        a.needs_model, a.component = (lambda: False), lambda name: None
        a.update()
        self.assertEqual(list(lib.load_state("pending")), ["ArgoCD"])

    def test_newest_version_first_whatever_the_date(self):
        with mock.patch.multiple(patch, _image_tag=lambda *a: "v1.10.1", _gh_releases=lambda repo: ["v1.9.5", "v1.11.2", "v1.12.0"]):
            self.assertEqual(patch.k8s_versions("Envoy Gateway")[1], ["v1.12.0", "v1.11.2", "v1.9.5"])

    def test_nothing_starts_without_both_manifests(self):
        """Without the old one there would be no way back. It is no failure of the version either: the next run tries again."""
        for lost in ("v1.12.7", "v1.15.1"):
            commands = []

            def run(cmd, lost=lost, commands=commands, **k):
                commands.append(cmd[0])
                if lost in cmd[-1]:
                    return 22, ""
                if cmd[0] == "curl":
                    Path(cmd[cmd.index("-o") + 1]).write_text(manifest(cmd[-1]))
                    return 0, ""
                self.assertIn("--dry-run=client", cmd)
                self.assertIn('containers[?(@.name=="envoy-gateway")]', cmd[-1])       # not a sidecar
                image = re.search(r"image: (.*)", Path(cmd[cmd.index("-f") + 1]).read_text())[1]
                return 0, f"Deployment|envoy-gateway|{image}"
            a = self.agent({"source": "daily model", "affects_setup": False, "summary": ""})
            del a.apply                                    # the real one
            with self.subTest(lost), mock.patch.object(patch, "run", run):
                a.component("Envoy Gateway")
                self.assertEqual((set(commands), lib.pending_approvals()), ({"curl", "kubectl"}, {}))
                self.assertIn(f"Manifest von {lost}", a.r.checks[-1].message)

    def test_a_download_is_not_yet_a_manifest(self):
        good = manifest("v1.12.7")
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "x.yaml"
            f.write_text(good)
            for rc, out, ok in ((0, "Namespace|x|\nDeployment|c|r/c:v1.12.7@sha256:0", True), (0, "Deployment|c|", False), (0, "Deployment|c|v1.12.7", False), (1, "", False), (0, "Deployment|other|r/c:v1.12.7", False),
                                (0, "Deployment|c|r/c:v1.12.70", False), (0, "Deployment|c|r/c:v1.15.1\nDeployment|d|r/c:v1.12.7", False)):
                with self.subTest(out=out), mock.patch.object(patch, "run", lambda *a, rc=rc, out=out, **k: (rc, out)):
                    self.assertIs(patch.usable(f, "c", "main", "v1.12.7"), ok)

    def test_a_stack_that_stays_is_a_warning_after_all_components(self):
        done = []

        @contextlib.contextmanager
        def stack(log):
            yield True
            raise patch.StackLeft("still there")
        a = PatchAgent("daily").k8s
        a.needs_model, a.component = (lambda: True), done.append
        with mock.patch.multiple(patch, model_ready=lambda: False, ai_stack=stack):
            a.update()
        self.assertEqual((done, a.r.checks[-1].level, a.r.checks[-1].message), (list(patch.K8S), lib.WARN, "still there"))

    def test_dry_run_changes_nothing(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": ""})
        a.job.dry_run = True
        a.component("Envoy Gateway")
        self.assertEqual((self.applied, lib.pending_approvals()), ([], {}))

    def test_approve_applies_and_unqueues(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": ""})
        a.component("Envoy Gateway")
        self.applied.clear()
        b = self.agent(None)
        self.assertFalse(b.approve("Envoy Gateway", "v1.14.0"))       # shown was another one: a run changed the queue meanwhile
        self.assertEqual((self.applied, list(lib.pending_approvals())), ([], ["Envoy Gateway"]))
        self.assertTrue(b.approve("Envoy Gateway", "v1.15.1"))
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "approved")])
        self.assertEqual(lib.pending_approvals(), {})

    def test_dry_run_of_an_approval_keeps_the_queue(self):
        self.agent({"source": "daily model", "affects_setup": True, "summary": ""}).component("Envoy Gateway")
        a = self.agent(None, current="v1.15.1")      # already installed by hand
        a.job.dry_run = True
        self.assertTrue(a.approve("Envoy Gateway", "v1.15.1"))
        self.assertEqual(list(lib.pending_approvals()), ["Envoy Gateway"])

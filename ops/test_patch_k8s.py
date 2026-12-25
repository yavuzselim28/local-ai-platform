"""Tests for updates of ArgoCD and ingress-nginx."""
import unittest

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_k8s as patch
from agents.patch import PatchAgent
import lib
from agents.scout import heuristic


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
        a.component("ingress-nginx")
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "auto")])   # straight to the newest, no separate patch
        self.assertEqual(lib.pending_approvals(), {})

    def test_queued_when_setup_affected_but_patch_still_applied(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": "Annotation entfernt"})
        a.component("ingress-nginx")
        self.assertEqual(self.applied, [("v1.12.7", "v1.12.8", "auto")])
        item = lib.pending_approvals()["ingress-nginx"]
        self.assertEqual(item["target"], "v1.15.1")
        self.assertIn("Annotation entfernt", item["reason"])

    def test_queued_without_model(self):
        a = self.agent(heuristic("x", "minor"))
        a.component("ingress-nginx")
        self.assertIn("nicht vom Modell", lib.pending_approvals()["ingress-nginx"]["reason"])

    def test_failed_auto_update_is_queued(self):
        a = self.agent({"source": "daily model", "affects_setup": False, "summary": ""}, apply_ok=False)
        a.component("ingress-nginx")
        self.assertIn("zurückgerollt", lib.pending_approvals()["ingress-nginx"]["reason"])

    def test_failed_auto_update_is_not_repeated_every_day(self):
        good = {"source": "daily model", "affects_setup": False, "summary": ""}
        for _ in range(2):
            self.agent(good, apply_ok=False).component("ingress-nginx")
        self.assertEqual([t for _, t, _ in self.applied if t == "v1.15.1"], ["v1.15.1"])
        self.assertIn("gescheitert", lib.pending_approvals()["ingress-nginx"]["reason"])
        a = self.agent(good)
        patch.k8s_versions = lambda name: ("v1.12.7", ["v1.16.0", "v1.12.7"])     # a newer one gets its own try
        a.component("ingress-nginx")
        self.assertEqual(self.applied[-1][1], "v1.16.0")

    def test_rollback_must_be_proven(self):
        """A rollback counts only if apply worked, everything is ready and the old image is installed."""
        self.addCleanup(setattr, patch, "run", patch.run)
        self.addCleanup(setattr, patch, "_image_tag", patch._image_tag)
        for apply_back, get, tag, ok in ((0, 0, "v1.12.7", True), (1, 0, "v1.12.7", False), (0, 1, "v1.12.7", False),
                                         (0, 0, "v1.15.1", False), (0, 0, "", False)):
            with self.subTest(apply_back=apply_back, get=get, tag=tag):
                applied = []

                def run(cmd, applied=applied, apply_back=apply_back, get=get, **k):
                    if "apply" in cmd:
                        applied.append(cmd[-1])
                        return (1, "kaputt") if len(applied) == 1 else (apply_back, "")
                    return (get, "") if "get" in cmd else (0, "")
                patch.run, patch._image_tag = run, lambda ns, d, tag=tag: tag
                a = PatchAgent("daily").k8s
                self.assertFalse(a.apply("ingress-nginx", "v1.12.7", "v1.15.1", "auto"))
                self.assertEqual(lib.load_changes()[-1]["result"], "rolled back" if ok else "failed")
                self.assertEqual("NICHT bestätigt" in a.r.checks[-1].message, not ok)

    def test_dry_run_changes_nothing(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": ""})
        a.job.dry_run = True
        a.component("ingress-nginx")
        self.assertEqual((self.applied, lib.pending_approvals()), ([], {}))

    def test_approve_applies_and_unqueues(self):
        a = self.agent({"source": "daily model", "affects_setup": True, "summary": ""})
        a.component("ingress-nginx")
        self.applied.clear()
        b = self.agent(None)
        self.assertFalse(b.approve("ingress-nginx", "v1.14.0"))       # shown was another one: a run changed the queue meanwhile
        self.assertEqual((self.applied, list(lib.pending_approvals())), ([], ["ingress-nginx"]))
        self.assertTrue(b.approve("ingress-nginx", "v1.15.1"))
        self.assertEqual(self.applied, [("v1.12.7", "v1.15.1", "approved")])
        self.assertEqual(lib.pending_approvals(), {})

    def test_dry_run_of_an_approval_keeps_the_queue(self):
        self.agent({"source": "daily model", "affects_setup": True, "summary": ""}).component("ingress-nginx")
        a = self.agent(None, current="v1.15.1")      # already installed by hand
        a.job.dry_run = True
        self.assertTrue(a.approve("ingress-nginx", "v1.15.1"))
        self.assertEqual(list(lib.pending_approvals()), ["ingress-nginx"])

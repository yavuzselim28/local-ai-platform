"""Tests for the release scout."""
import json
import unittest
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.scout as scout
import lib
from agents.scout import heuristic
from lib import Update


class TestScoutHeuristic(unittest.TestCase):
    def test_security_and_breaking_together(self):
        h = heuristic("Fixed CVE-2026-1234. BREAKING CHANGE: removed old API")
        self.assertTrue(h["security"] and h["breaking"])
        self.assertIn("CVE-2026-1234", h["summary"])
        self.assertIn("Breaking", h["summary"])

    def test_nothing_special(self):
        h = heuristic("UI polish and minor fixes")
        self.assertFalse(h["security"] or h["breaking"])


class TestScoutDecision(unittest.TestCase):
    """Minor/major versions: automatic only after a model assessment with no impact on this setup."""

    def setUp(self):
        self.saved = {k: getattr(scout, k) for k in ("release_notes", "ai_assessment", "setup_context")}
        scout.release_notes = lambda *a: "## v1.15.0\nNew feature."
        scout.setup_context = lambda c: "Setup"
        lib.save_state("scout", {})

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(scout, k, v)

    def test_heuristic_minor_is_not_reported_as_clean(self):
        self.assertIn("nicht vom Modell geprüft", heuristic("New feature.", "minor")["summary"])
        self.assertEqual(heuristic("New feature.", "patch")["summary"], "keine Auffälligkeiten")

    def test_heuristic_not_cached_model_result_cached(self):
        u = Update("Envoy Gateway", "v1.12.8", "v1.15.1", "minor")
        scout.ai_assessment = lambda *a: None                 # Modell aus
        self.assertEqual(scout.assess(u)["source"], "keyword search")
        self.assertEqual(lib.load_state("scout"), {})           # provisional only
        model = {"security": False, "breaking": True, "affects_setup": False, "summary": "s", "source": "daily model"}
        scout.ai_assessment = lambda *a: model                # model running → re-assessed and cached
        self.assertEqual(scout.assess(u), model)
        scout.ai_assessment = lambda *a: self.fail("nicht erneut fragen")
        self.assertEqual(scout.assess(u), model)

    def test_release_notes_prefer_dot_zero_over_backports(self):
        tags = ["v1.15.1", "v1.14.5", "v1.13.9", "v1.15.0", "v1.14.0", "v1.13.0", "v1.12.9", "v1.12.8"]
        saved_run, saved_rn = scout.run, self.saved["release_notes"]
        scout.run = lambda *a, **k: (0, json.dumps([{"tag": t, "body": "x"} for t in tags]))
        try:
            notes = saved_rn("envoyproxy/gateway", "v", "v1.12.8", "v1.15.1")
        finally:
            scout.run = saved_run
        got = [l[3:] for l in notes.splitlines() if l.startswith("## ")]
        # 1.12.9 (patch of the installed line) stays, 1.13.9/1.14.5 (backports in between) are dropped
        self.assertEqual(got, ["v1.12.9", "v1.13.0", "v1.14.0", "v1.15.0",
                               "v1.15.1"])

    def test_incomplete_information_never_allows_an_automatic_update(self):
        model = {"security": False, "breaking": False, "affects_setup": False, "summary": "s", "source": "daily model"}
        scout.ai_assessment = lambda *a: model
        u = Update("Envoy Gateway", "v1.12.8", "v1.15.1", "minor")
        self.assertTrue(scout.auto_ok(scout.assess(u)))
        scout.setup_context = lambda c: "Setup mit neuer Annotation"
        scout.ai_assessment = lambda *a: {**model, "affects_setup": True}      # asked again, not from the cache
        self.assertFalse(scout.auto_ok(scout.assess(u)))
        scout.ai_assessment = lambda *a: model
        scout.setup_context = lambda c: f"Ingress: {scout.UNKNOWN}"
        before = lib.load_state("scout")
        self.assertFalse(scout.auto_ok(scout.assess(u)))
        self.assertEqual(lib.load_state("scout"), before)
        scout.setup_context, scout.release_notes = lambda c: "Setup 3", lambda *a: f"## v1.15.1\n{scout.CUT}"
        a = scout.assess(u)
        self.assertFalse(scout.auto_ok(a))
        self.assertIn("unvollständig", a["summary"])
        scout.release_notes = lambda *a: "## v1.15.1\ncomplete by now"
        self.assertTrue(scout.auto_ok(scout.assess(u)))

    def test_setup_names_every_object_of_the_gateway(self):
        def said(spec, kinds="httproutes.x\nsecuritypolicies.x"):
            asked = []

            def run(cmd, **k):
                asked.append(cmd)
                if "version" in cmd:
                    return 0, '{"serverVersion": {"gitVersion": "v1"}}'
                return (0, kinds) if "api-resources" in cmd else (0, json.dumps({"items": [{"kind": "Gateway", "apiVersion": "g/v1", "spec": spec}]}))
            with mock.patch.object(scout, "run", run):
                return self.saved["setup_context"]("Envoy Gateway"), asked
        text, asked = said({"tls": {"mode": "Passthrough"}})
        self.assertIn('Gateway (g/v1) {"tls": {"mode": "Passthrough"}}', text)
        self.assertIn("securitypolicies.x", asked[-1][2])                       # also what somebody added by hand
        self.assertNotEqual(text, said({"tls": {"mode": "Terminate"}})[0])        # another setup is assessed again
        self.assertNotIn(scout.UNKNOWN, text)
        self.assertIn(f"complete: {scout.UNKNOWN}", said({}, kinds="")[0])
        self.assertTrue([c for c in asked if "--api-group=gateway.networking.x-k8s.io" in c])

    def test_missing_release_notes_are_marked(self):
        def notes(*releases):
            latest = f"v{releases[0][0]}" if releases[0][0][0] in "23" else "v1.2.0"
            with mock.patch.object(scout, "run", lambda *a, **k: (0, json.dumps([{"tag": f"v{t}", "body": b} for t, b in releases]))):
                return self.saved["release_notes"]("x/y", "v", "v1.0.0", latest)
        ok = ("1.2.0", "b"), ("1.1.0", "a"), ("1.0.0", "x")
        self.assertNotIn(scout.CUT, notes(*ok))
        self.assertNotIn(scout.CUT, notes(("3.1.0", "e"), ("3.0.0", "d"), ("2.0.0", "c"), ("1.1.0", "b"), ("1.0.0", "x")))
        for name, releases in (("target missing", ok[1:]), ("target empty", (("1.2.0", ""), *ok[1:])), ("list too short", ok[:2]),
                               ("major: step of the target missing", (("3.1.0", "c"), ("2.0.0", "b"), ("1.0.0", "x"))),
                               ("major: only a patch of the step before", (("2.0.0", "c"), ("1.1.1", "x"), ("1.0.0", "x"))),
                               ("major: whole version missing", (("3.0.0", "c"), ("1.0.0", "x"))),
                               ("major: step before missing", (("2.0.0", "c"), ("1.2.0", "x"), ("1.0.0", "x"))),
                               ("step missing", (ok[0], ok[2])), ("step empty", (ok[0], ("1.1.0", " "), ok[2])),
                               ("long text", (("1.2.0", "b" * 20_000 + "breaking"), *ok[1:])),
                               ("long sum", (*[(f"1.2.{i}", "b" * 14_000) for i in range(1)], *[(f"1.0.{i}", "b" * 14_000) for i in range(6)]))):
            self.assertIn(scout.CUT, notes(*releases), name)

    def test_failed_queries_are_not_an_empty_setup(self):
        with mock.patch.object(scout, "run", lambda *a, **k: (1, "refused")):
            for component in ("Envoy Gateway", "ArgoCD"):
                lines = self.saved["setup_context"](component).splitlines()
                self.assertEqual([scout.UNKNOWN in line for line in lines if "annotations" not in line], [True, False, True] if component != "ArgoCD" else [True] * 4, lines)

    def test_auto_ok(self):
        m = {"source": "daily model", "affects_setup": False}
        self.assertTrue(scout.auto_ok(m))
        self.assertFalse(scout.auto_ok({**m, "affects_setup": True}))
        self.assertFalse(scout.auto_ok({**m, "affects_setup": None}))
        self.assertFalse(scout.auto_ok({"source": "keyword search", "affects_setup": False}))
        self.assertFalse(scout.auto_ok(None))

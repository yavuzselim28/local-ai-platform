"""Offline gate tests. No model calls, no production paths or cluster operations."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agents import quality as gate, quality_models as models

SHA = "a" * 40
OK = {"summary": "geprüft", "findings": [], "complete": True}
BAD = dict(OK, findings=[dict(severity="high", location="file:1", reason="data loss", fix="abort")])


class QualityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name)
        for obj, key, value in [(gate, "STORE", self.store), (gate, "checks", None),
                                (gate, "report", None), (gate, "git", "approved(sha)"),
                                (gate, "base_for", None), (models, "material", "diff"), (models, "ask", OK)]:
            p = patch.object(obj, key, return_value=value) if key != "STORE" else patch.object(obj, key, value)
            p.start()
            self.addCleanup(p.stop)

    def test_release_and_revocation(self):
        self.assertFalse(gate.approved(SHA))
        self.assertEqual(gate.review(SHA, "release"), 0)
        self.assertTrue(gate.approved(SHA))
        self.assertFalse(gate.approved("b" * 40))
        models.ask.return_value = BAD
        self.assertEqual(gate.review(SHA, "release"), 1)
        self.assertFalse(gate.approved(SHA))

    def test_required_second_review(self):
        with patch.object(gate, "changed", return_value=["ops/agents/release.py"]):
            models.ask.side_effect = [OK, BAD]
            self.assertEqual(gate.review(SHA, "release"), 1)
            self.assertEqual([c.args[0] for c in models.ask.call_args_list], ["codex", "claude"])
            self.assertFalse(gate.approved(SHA))

    def test_gate_requires_checks(self):
        gate.checks.side_effect = subprocess.CalledProcessError(1, ["tests"])
        self.assertEqual(gate.review(SHA, "release"), 2)
        models.ask.assert_not_called()
        self.assertFalse(gate.approved(SHA))

    def test_fallback_is_advisory_only(self):
        models.ask.side_effect = [ValueError("quota"), OK]
        self.assertEqual(gate.review(SHA, "release"), 2)
        self.assertEqual(models.ask.call_args.args[0], "local")
        self.assertFalse(gate.approved(SHA))

    def test_individual_reviews_never_approve(self):
        for name in ("local", "claude", "codex"):
            self.assertEqual(gate.review(SHA, "diff", name), 0)
            self.assertFalse(gate.approved(SHA))

    def test_invalid_records(self):
        path = self.store / "approved" / (SHA + ".json")
        for record in (None, {}, {"sha": SHA}, {"mode": "release", "policy": gate.POLICY, "sha": SHA,
                "checks": True, "critical": True, "reviews": {"codex": OK}}):
            gate.save(path, record)
            self.assertFalse(gate.approved(SHA))
        path.write_text("{")
        self.assertFalse(gate.approved(SHA))
        for value in (None, [], {"summary": "ok"}, dict(OK, findings=[{"severity": "info"}])):
            with self.assertRaises(ValueError):
                models.validate(value)
        self.assertFalse(gate.valid_review(dict(OK, complete=False)))

    def test_subscription_only(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "x", "ANTHROPIC_BASE_URL": "x"}):
            self.assertFalse(set(models.clean_env()) & {"OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"})
        for name, result in (("codex", "Logged in using an API key"),
                             ("claude", json.dumps(dict(loggedIn=True, authMethod="api_key", subscriptionType="pro")))):
            with patch.object(subprocess, "run") as run:
                run.return_value.stdout, run.return_value.stderr = result, ""
                with self.assertRaises(ValueError):
                    models.subscription(name, "review")
                self.assertEqual(run.call_count, 1)

    def test_material_omits_secrets(self):
        with patch.object(subprocess, "check_output") as run:
            models.material(SHA, None, ["secrets/gateway-key.enc.yaml", "x/.env", "x/private.pem",
                                       "terraform/kubeconfig", "terraform/x.tfstate.backup"])
            run.assert_not_called()

    def test_push_resolves_annotated_tag_and_blocks_failure(self):
        tag = "b" * 40
        with patch.object(gate, "resolve", return_value=SHA) as resolve, patch.object(gate, "review", return_value=2) as review:
            self.assertEqual(gate.push([f"refs/tags/v2.0.0 {tag} refs/tags/v2.0.0 {'0'*40}"]), 1)
            resolve.assert_called_once_with(tag)
            review.assert_called_once_with(SHA, "release", reuse=True)

    def test_dev_push_advisory(self):
        with patch.object(gate, "resolve", return_value=SHA), patch.object(gate, "review", return_value=2):
            self.assertEqual(gate.push([f"HEAD {SHA} refs/heads/main {'b'*40}"]), 0)
            gate.checks.assert_called_once_with(SHA)

    def test_release_tag_deletion_denied(self):
        with self.assertRaises(ValueError):
            gate.push([f"(delete) {'0'*40} refs/tags/v1.0.0 {SHA}"])


class SnapshotTests(unittest.TestCase):
    def test_exact_snapshot_and_input(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.object(gate, "ROOT", root), patch.object(models, "ROOT", root):
                gate.git("init", "-q")
                gate.git("config", "core.hooksPath", "/dev/null")
                f = root / "example.txt"
                f.write_text("before")
                gate.git("add", "example.txt")
                gate.git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "test")
                sha = gate.resolve("HEAD")
                f.write_text("after")
                with gate.snapshot(sha) as (repo, env):
                    self.assertEqual((repo / f.name).read_text(), "before")
                    self.assertNotIn("GIT_DIR", env)
                self.assertNotIn("after", models.material(sha, None, [f.name]))


class ModelTests(unittest.TestCase):
    def test_chatgpt_auth_and_schema(self):
        def fake(cmd, **kwargs):
            if cmd[1] == "login":
                return subprocess.CompletedProcess(cmd, 0, "", "Logged in using ChatGPT")
            self.assertEqual(cmd[1], "exec")
            self.assertIn("--ignore-user-config", cmd)
            self.assertIn("read-only", cmd)
            self.assertIn("--output-schema", cmd)
            Path(cmd[cmd.index("--output-last-message") + 1]).write_text(json.dumps(OK))
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with patch.object(subprocess, "run", side_effect=fake):
            self.assertEqual(models.ask("codex", "review"), OK)

    def test_claude_subscription_and_schema(self):
        def fake(cmd, **kwargs):
            if cmd[1] == "auth":
                value = dict(loggedIn=True, authMethod="claude.ai", subscriptionType="max")
            else:
                self.assertIn("--json-schema", cmd)
                self.assertEqual(cmd[cmd.index("--tools") + 1], "")
                value = dict(subtype="success", is_error=False, structured_output=OK)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(value), "")

        with patch.object(subprocess, "run", side_effect=fake):
            self.assertEqual(models.ask("claude", "review"), OK)

    def test_large_local_review_keeps_earlier_findings(self):
        with patch.object(models, "local", side_effect=[BAD, OK]) as local:
            self.assertEqual(models.ask("local", "x" * 28000)["findings"], BAD["findings"])
            self.assertEqual(local.call_count, 2)

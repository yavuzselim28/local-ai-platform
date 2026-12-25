"""Tests for the rollback of Open WebUI."""
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import agents.patch_webui as patch
from agents.patch import PatchAgent
import lib
from lib import FAIL, WARN


class TestWebuiRollback(unittest.TestCase):
    """Open WebUI update of the patch run fails: what happens to the database and what the report says."""
    def setUp(self):
        self.image, self.log, self.restored = "0.14.0", [], []
        self.pulled = False
        fakes = {"_image_tag": lambda *a: self.image, "_gh_releases": lambda *a: ["v0.14.3"],
                 "gitops_push": lambda *a: (True, "c" * 40), "gitops_revert": self.revert, "argo_refresh": lambda n: None,
                 "argo_deployed": lambda app, commit: commit == "r" * 40,
                 "argo_app": lambda n: {"revision": self.synced}, "http_json": lambda *a, **k: {"version": self.image},
                 "log_change": lambda *a, **k: self.log.append(a)}
        for name, fake in fakes.items():
            self.addCleanup(setattr, patch, name, getattr(patch, name))
            setattr(patch, name, fake)

    def revert(self, *a):
        self.image = self.after_revert
        return True, "r" * 40

    def update(self, after_revert, restore=(True, "webui.db"), rollouts=("1", "3"), synced="r" * 40, started=True):
        self.after_revert, self.synced, rollouts = after_revert, synced, iter(rollouts)
        a = PatchAgent("daily").webui
        a.job.wait = lambda check, *x: check()
        a.backup, a.rollout = (lambda: Path("/b/webui.db")), lambda: next(rollouts)
        a.started, a.pulled = (lambda version: started), lambda version: self.pulled
        a.restore = lambda p, version: (self.restored.append((p, version)), restore)[1]
        a.update()
        return a.r.checks[-1].message, self.log[-1][4]

    def test_confirmed_rollback_restores_once(self):
        message, result = self.update("0.14.0")
        self.assertEqual((len(self.restored), result), (1, "rolled back"))
        self.assertIn("Datenbank zurückgespielt", message)

    def test_no_restore_if_the_structure_is_unchanged(self):
        """The new version ran, but the old one can go on with the database: a restore would only take chats away."""
        with mock.patch.object(patch.OpenWebUI, "migrated", staticmethod(lambda backup: False)):
            message, result = self.update("0.14.0")
        self.assertEqual((self.restored, result), ([], "rolled back"))
        self.assertIn("kein Chat verloren", message)
        for unknown in (None, True):
            with mock.patch.object(patch.OpenWebUI, "migrated", staticmethod(lambda backup, unknown=unknown: unknown)):
                self.image = "0.14.0"
                self.assertIn("webui.db.failed", self.update("0.14.0")[0])
        self.assertEqual(len(self.restored), 2)

    def test_no_restore_while_the_new_version_is_still_there(self):
        message, result = self.update("0.14.3")
        self.assertEqual((self.restored, result), ([], "failed"))
        self.assertIn("NICHT bestätigt", message)
        self.assertIn("/b/webui.db", message)

    def test_no_restore_before_argocd_synced_the_revert(self):
        message, result = self.update("0.14.0", synced="c" * 40)
        self.assertEqual((self.restored, result), ([], "failed"))

    def test_no_restore_without_proof_that_the_new_version_ran(self):
        message, result = self.update("0.14.0", rollouts=("7", "7"), started=None)
        self.assertEqual((self.restored, result), ([], "rolled back"))
        self.assertIn("nie gestartet", message)
        message, result = self.update("0.14.0", rollouts=("1", ""))
        self.assertEqual((self.restored, result), ([], "failed"))

    def test_another_rollout_number_alone_restores_nothing(self):
        """The number also changes if the new image cannot even be pulled; new chats would be lost."""
        message, result = self.update("0.14.0", rollouts=("7", "9"), started=False)
        self.assertEqual((self.restored, result), ([], "rolled back"))
        self.image = "0.14.0"
        message, result = self.update("0.14.0", rollouts=("7", "9"), started=None)
        self.assertEqual((self.restored, result), ([], "failed"))
        self.assertIn("nicht feststellbar", message)

    def test_image_that_arrives_after_the_look_is_unknown(self):
        for self.pulled in (True, None):
            with self.subTest(self.pulled):
                self.image = "0.14.0"
                message, result = self.update("0.14.0", rollouts=("7", "9"), started=False)
                self.assertEqual((self.restored, result), ([], "failed"))
                self.assertIn("nicht feststellbar", message)

    def test_unreadable_start_stops_before_the_push(self):
        pushed = []
        patch.gitops_push = lambda *a: pushed.append(a) or (True, "c" * 40)
        a = PatchAgent("daily").webui
        a.backup, a.rollout = (lambda: Path("/b/webui.db")), lambda: ""
        a.update()
        self.assertEqual((pushed, a.r.checks[-1].level), ([], WARN))

    def test_unclear_push_is_not_reported_as_not_installed(self):
        patch.gitops_push = lambda *a: (False, lib.Unverified("Stand auf GitHub nicht prüfbar"))
        a = PatchAgent("daily").webui
        a.backup, a.rollout = (lambda: Path("/b/webui.db")), lambda: "1"
        a.update()
        c = a.r.checks[-1]
        self.assertEqual((c.level, self.log[-1][4]), (FAIL, "failed"))
        self.assertIn("unklar, ob eingespielt", c.message)
        self.assertIn("/b/webui.db", c.message)

    def test_reason_of_a_failed_restore_is_reported(self):
        message, result = self.update("0.14.0", restore=(False, "Hilfs-Pod startet nicht"))
        self.assertEqual(result, "failed")
        self.assertIn("Hilfs-Pod startet nicht", message)
        self.assertNotIn("Datenbank zurückgespielt", message)

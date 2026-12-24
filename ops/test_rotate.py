#!/usr/bin/env python3
"""Tests for the rotation agent (agents/rotate.py) — no cluster, git remote, keychain or models.

The fakes model the real behaviour that matters: the gateway accepts exactly the keys in the key file, Open WebUI
stores its key until told otherwise, git push and revert can fail. Every failure path must leave a working state
behind (old key everywhere) and no secret may end up in the report or the change history.
    python3 ops/test_rotate.py
"""
import http.server
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

os.environ["AI_LANG"] = "de"   # this way the translations are checked as well

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import lib                                   # noqa: E402
from agents import rotate                    # noqa: E402
from lib import FAIL, INFO, OK, WARN, Result  # noqa: E402
from agents.rotate import (Deps, KeyFile, OpenWebUI, Rotator, WebUIError, check_rotation_ready,  # noqa: E402
                          fingerprint, secret_yaml, store_admin_key)

_STATE_TMP = tempfile.TemporaryDirectory()
lib.STATE_DIR = Path(_STATE_TMP.name)

OLD, NEW = "a" * 64, "b" * 64


class FakeWebUI:
    def __init__(self, key=OLD, ocr=OLD, chat=True, fail_on=None):
        self.key, self.ocr, self.chat, self.fail_on, self.calls = key, ocr, chat, fail_on, []

    def _maybe_fail(self, name):
        self.calls.append(name)
        if self.fail_on == name:
            raise WebUIError(f"{name}: HTTP 500")

    def gateway_key(self):
        self._maybe_fail("gateway_key")
        return self.key

    def ocr_token(self):
        self._maybe_fail("ocr_token")
        return self.ocr

    def set_gateway_key(self, key):
        self._maybe_fail("set_gateway_key")
        self.key = key

    def set_ocr_token(self, key):
        self._maybe_fail("set_ocr_token")
        self.ocr = key

    def chat_ok(self):
        self.calls.append("chat_ok")
        return self.chat and self.key in self.gateway_keys()

    gateway_keys = staticmethod(lambda: ())   # replaced per test: what the gateway accepts right now


class RotationTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.key_file = KeyFile(Path(self.dir.name) / "api-key")
        self.key_file.write([OLD])
        self.webui = FakeWebUI()
        self.webui.gateway_keys = self.key_file.read
        self.pushed, self.reverted = [], []
        self.push_result, self.revert_result = (True, "c0ffee1234567"), (True, "dead0001")
        (lib.STATE_DIR / "changes.jsonl").unlink(missing_ok=True)
        (lib.STATE_DIR / "rotation.json").unlink(missing_ok=True)
        self.r = Result(agent="test")

    def tearDown(self):
        self.dir.cleanup()

    def deps(self, **over):
        def push(path, edit, message):
            self.pushed.append((path, edit(""), message))
            return self.push_result

        def revert(commit, message):
            self.reverted.append(commit)
            return self.revert_result

        def gateway_accepts(key, expected):   # the gateway accepts exactly the keys in the file
            return (200 if key in self.key_file.read() else 401) == expected

        base = dict(key_file=self.key_file, webui=lambda: self.webui, encrypt=lambda v: f"ENC[{v}]", push=push,
                    revert=revert, cluster_synced=lambda fp: True, gateway_accepts=gateway_accepts,
                    new_key=lambda: NEW, secret_file=Path("secrets/gateway-key.enc.yaml"), shared=lambda: False)
        return Deps(**{**base, **over})

    def rotator(self, **over):
        return Rotator(self.r, self.deps(**over))

    def changes(self):
        return lib.load_changes()

    def assert_unchanged(self):
        self.assertEqual(self.key_file.read(), [OLD], "Gateway muss beim alten Schlüssel bleiben")
        self.assertEqual((self.webui.key, self.webui.ocr), (OLD, OLD), "Open WebUI muss beim alten bleiben")

    def assert_no_secret_leaked(self):
        dump = json.dumps(self.r.to_dict()) + json.dumps(self.changes())
        self.assertNotIn(OLD, dump)
        self.assertNotIn(NEW, dump)

    def level(self):
        return self.r.checks[-1].level


class TestHappyPath(RotationTest):
    def test_rotates_everywhere_and_rejects_old_key(self):
        self.assertTrue(self.rotator().rotate("manual"))
        self.assertEqual(self.key_file.read(), [NEW])
        self.assertEqual((self.webui.key, self.webui.ocr), (NEW, NEW))
        path, content, message = self.pushed[0]
        self.assertEqual(content, f"ENC[{NEW}]")
        self.assertIn(f"{fingerprint(OLD)} → {fingerprint(NEW)}", message)
        self.assertNotIn(NEW, message)
        self.assertEqual(self.level(), OK)
        self.assertEqual(self.reverted, [])
        state = lib.load_state("rotation")["gateway-key"]
        self.assertEqual((state["commit"], state["fingerprint"]), ("c0ffee123456", fingerprint(NEW)))
        entry = self.changes()[-1]
        self.assertEqual((entry["result"], entry["trigger"], entry["to"]), ("ok", "manual", fingerprint(NEW)))
        self.assert_no_secret_leaked()

    def test_open_webui_is_switched_while_both_keys_are_valid(self):
        seen = []
        original = self.webui.set_gateway_key

        def spy(key):
            seen.append(list(self.key_file.read()))
            original(key)
        self.webui.set_gateway_key = spy
        self.rotator().rotate("manual")
        self.assertEqual(seen, [[NEW, OLD]], "beim Umstellen müssen alter UND neuer Schlüssel gelten")

    def test_old_key_still_accepted_is_not_finished(self):
        for answer in (200, None):                         # None: gateway gone, nobody knows
            with self.subTest(answer):
                self.setUp()
                accepts = lambda k, e, a=answer: (200 if k in self.key_file.read() else a) == e  # noqa: E731
                rot = self.rotator(gateway_accepts=accepts)
                self.assertFalse(rot.rotate("manual"))
                self.assertEqual((self.level(), self.key_file.read(), self.webui.key), (FAIL, [NEW], NEW))
                self.assertEqual(self.changes()[-1]["result"], "unconfirmed")
                check_rotation_ready(self.r, self.deps())
                self.assertEqual(self.level(), WARN)
                self.assertTrue(self.rotator(new_key=lambda: "c" * 64).run_if_due())      # next day, not after 90 days
                self.assertEqual((self.key_file.read(), len(self.pushed)), (["c" * 64], 2))
                self.assertTrue(self.rotator().run_if_due())
                self.assertEqual(len(self.pushed), 2)

    def test_unsynced_cluster_is_a_warning_not_a_rollback(self):
        self.assertTrue(self.rotator(cluster_synced=lambda fp: False).rotate("auto"))
        self.assertEqual(self.key_file.read(), [NEW])
        self.assertEqual(self.level(), WARN)
        self.assertIn("ArgoCD", self.r.checks[-1].message)


class TestRollback(RotationTest):
    def test_unknown_push_result_keeps_both_keys(self):
        """The new key may already be public in git and on its way into the cluster."""
        from lib import Unverified
        old = self.key_file.read()[0]
        self.push_result = (False, Unverified("Stand auf GitHub nicht prüfbar"))
        self.assertFalse(self.rotator().rotate("manual"))
        keys = self.key_file.read()
        self.assertEqual((len(keys), keys[1]), (2, old))

    def test_push_failure_keeps_old_key(self):
        self.push_result = (False, "git push fehlgeschlagen: Hook-Prüfung fehlgeschlagen: Ops-Tests")
        self.assertFalse(self.rotator().rotate("auto"))
        self.assert_unchanged()
        self.assertEqual(self.webui.calls.count("set_gateway_key"), 0, "Open WebUI darf nicht angefasst werden")
        self.assertEqual(self.changes()[-1]["result"], "rolled back")
        self.assert_no_secret_leaked()

    def test_encrypt_failure_keeps_old_key(self):
        def broken(value):
            raise RuntimeError("sops: no key could encrypt")
        self.assertFalse(self.rotator(encrypt=broken).rotate("auto"))
        self.assert_unchanged()
        self.assertEqual(self.pushed, [])

    def test_gateway_not_taking_new_key_keeps_old(self):
        self.assertFalse(self.rotator(gateway_accepts=lambda k, e: k == OLD and e == 200).rotate("auto"))
        self.assert_unchanged()
        self.assertEqual(self.pushed, [])

    def test_open_webui_error_reverts_everything(self):
        self.webui.fail_on = "set_ocr_token"   # connection already switched, OCR fails
        self.assertFalse(self.rotator().rotate("auto"))
        self.assertEqual(self.key_file.read(), [OLD])
        self.assertEqual(self.webui.key, OLD, "die schon umgestellte Verbindung muss zurück")
        self.assertEqual(self.reverted, ["c0ffee1234567"])
        self.assertEqual(self.level(), WARN)
        self.assert_no_secret_leaked()

    def test_failed_chat_reverts_everything(self):
        self.webui.chat = False
        self.assertFalse(self.rotator().rotate("auto"))
        self.assert_unchanged()
        self.assertEqual(self.reverted, ["c0ffee1234567"])

    def test_incomplete_rollback_is_a_failure(self):
        self.webui.chat, self.revert_result = False, (False, "git push (Revert) fehlgeschlagen")
        self.assertFalse(self.rotator().rotate("auto"))
        self.assertEqual(self.level(), FAIL)
        self.assertIn("bitte prüfen", self.r.checks[-1].message)
        self.assertEqual(self.changes()[-1]["result"], "failed")
        self.assertEqual(self.key_file.read(), [NEW, OLD], "der neue Schlüssel steht noch in Git")

    def test_open_webui_stuck_on_the_new_key_is_not_locked_out(self):
        self.webui.chat, real = False, self.webui.set_gateway_key

        def stuck(key):
            if key == OLD:
                raise WebUIError("HTTP 500")
            real(key)
        self.webui.set_gateway_key = stuck
        self.assertFalse(self.rotator().rotate("auto"))
        self.assertEqual((self.webui.key, self.level()), (NEW, FAIL))
        self.assertIn(self.webui.key, self.key_file.read())


class TestInterrupted(RotationTest):
    """The program can end after every step. The next run finishes the rotation, and nobody is locked out meanwhile."""
    def test_after_every_step(self):
        class Killed(BaseException):
            pass

        def killed(*a, **k):
            raise Killed
        steps = {"gateway_accepts": None, "encrypt": None, "push": None, "cluster_synced": None, "set_gateway_key": "webui",
                 "set_ocr_token": "webui", "chat_ok": "webui"}
        for step, where in steps.items():
            with self.subTest(step):
                self.setUp()
                over = {} if where else {step: killed}
                if step == "gateway_accepts":                      # the first question is still part of the preconditions
                    real = self.deps().gateway_accepts
                    over = {step: lambda k, e, real=real: real(k, e) if k == OLD else killed()}
                if where:
                    setattr(self.webui, step, killed)
                with self.assertRaises(Killed):
                    self.rotator(**over).rotate("auto")
                if where:
                    delattr(self.webui, step)
                self.assertLessEqual({self.webui.key, self.webui.ocr}, set(self.key_file.read()))
                check_rotation_ready(self.r, self.deps())
                self.assertEqual(self.level(), WARN)
                self.assertTrue(self.rotator(new_key=lambda: "c" * 64).run_if_due())       # not only after 90 days
                self.assertEqual((self.key_file.read(), self.webui.key, self.webui.ocr), (["c" * 64],) + ("c" * 64,) * 2)

    def test_failure_of_the_second_try_keeps_all_keys(self):
        self.key_file.write([NEW, OLD])
        self.push_result = (False, "offline")
        self.assertFalse(self.rotator(new_key=lambda: "c" * 64).run_if_due())
        self.assertEqual(self.key_file.read(), [NEW, OLD])


    def test_way_back_of_the_second_try_keeps_all_keys(self):
        """git goes back to NEW, Open WebUI to OLD: the gateway has to accept both."""
        self.key_file.write([NEW, OLD])
        self.webui.ocr, self.webui.chat = NEW, False
        self.assertFalse(self.rotator(new_key=lambda: "c" * 64).run_if_due())
        self.assertEqual((self.key_file.read(), self.reverted), ([NEW, OLD], ["c0ffee1234567"]))
        self.assertLessEqual({self.webui.key, self.webui.ocr}, {NEW, OLD})


class TestSharedKey(RotationTest):
    """Another cluster uses the same key; its Open WebUI cannot be switched from here."""
    def test_never_automatic(self):
        old = time.time() - 100 * 86400
        os.utime(self.key_file.path, (old, old))
        self.assertFalse(self.rotator(shared=lambda: True).run_if_due())
        self.assert_unchanged()
        self.assertEqual((self.level(), self.pushed), (WARN, []))

    def test_by_hand_with_a_reminder(self):
        self.assertTrue(self.rotator(shared=lambda: True).rotate("manual"))
        self.assertEqual(self.level(), WARN)
        self.assertIn("anderen Cluster", self.r.checks[-1].message)

    def test_counts_the_clusters_of_the_sops_rule(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(rotate, "REPO_DIR", Path(d)):
            self.assertTrue(rotate.key_is_shared())                # unreadable: be careful
            for clusters in (1, 2):
                keys = ",\n".join(str(i) * 40 for i in range(clusters + 1))
                (Path(d) / ".sops.yaml").write_text(f"# {'9' * 40}\ncreation_rules:\n  - pgp: >-\n{keys}\n")
                self.assertEqual(rotate.key_is_shared(), clusters > 1)
            for keys, shared in ((["a" * 40, "b" * 40, "C" * 40], True), (["a" * 40, "A" * 40, "b" * 40], False),
                                 (["a" * 40], True), (["age1xyz"], True)):
                (Path(d) / ".sops.yaml").write_text("pgp: " + ",".join(keys))
                self.assertEqual(rotate.key_is_shared(), shared)


class TestSopsErrors(unittest.TestCase):
    def test_no_key_in_the_error(self):
        for out, err, rc in ((f"api-key: {NEW}", f"failed near {NEW[:30]}: no matching rule", 1), (f"api-key: {NEW}", "", 0)):
            with mock.patch.object(rotate.subprocess, "run", return_value=mock.Mock(returncode=rc, stdout=out, stderr=err)):
                with self.assertRaises(RuntimeError) as e:
                    rotate.sops_encrypt(NEW)
            self.assertNotIn(NEW[:16], str(e.exception))
            self.assertEqual("no matching rule" in str(e.exception), bool(err))


class TestPreconditions(RotationTest):
    def test_no_admin_key_skips_with_hint(self):
        self.assertFalse(self.rotator(webui=lambda: None).rotate("auto"))
        self.assert_unchanged()
        self.assertIn("secret-rotation.md", self.r.checks[-1].message)
        self.assertEqual(self.changes(), [])

    def test_mismatch_between_open_webui_and_gateway_skips(self):
        self.webui.ocr = "x" * 64
        self.assertFalse(self.rotator().rotate("auto"))
        self.assertEqual(self.key_file.read(), [OLD])
        self.assertEqual(self.pushed, [])
        self.assertIn("angleichen", self.r.checks[-1].message)

    def test_unreachable_open_webui_skips(self):
        self.webui.fail_on = "gateway_key"
        self.assertFalse(self.rotator().rotate("auto"))
        self.assert_unchanged()
        self.assertEqual(self.level(), WARN)

    def test_gateway_without_key_has_nothing_to_rotate(self):
        self.key_file.write([])
        self.assertFalse(self.rotator().rotate("manual"))
        self.assertEqual(self.level(), INFO)

    def test_dry_run_checks_but_changes_nothing(self):
        rot = Rotator(self.r, self.deps(), dry_run=True)
        self.assertTrue(rot.rotate("manual"))
        self.assert_unchanged()
        self.assertEqual(self.pushed, [])
        self.assertTrue(self.r.actions[0].startswith("[Probelauf]"))


class TestDailyReadiness(RotationTest):
    """The health check must spot a broken setup the next day — read-only, never changing anything."""

    def check(self, **over):
        check_rotation_ready(self.r, self.deps(**over))
        return self.r.checks[-1]

    def test_ready_reports_age_and_next_rotation(self):
        c = self.check()
        self.assertEqual((c.area, c.name, c.level), ("Secrets", "Rotation", OK))
        self.assertIn("nächste Rotation in", c.message)
        self.assertEqual(self.webui.calls, ["gateway_key", "ocr_token"], "nur lesen")
        self.assert_unchanged()

    def test_deleted_admin_key_warns_with_hint(self):
        self.webui.fail_on = "gateway_key"
        self.webui._maybe_fail = lambda name: (_ for _ in ()).throw(WebUIError("/openai/config: HTTP 401"))
        c = self.check()
        self.assertEqual(c.level, WARN)
        self.assertIn("ai ops admin-key", c.message)

    def test_missing_admin_key_warns(self):
        self.assertIn("Schlüsselbund", self.check(webui=lambda: None).message)

    def test_hand_edited_open_webui_warns(self):
        self.webui.key = "x" * 64
        c = self.check()
        self.assertEqual(c.level, WARN)
        self.assertIn("angleichen", c.message)

    def test_no_key_file_is_info(self):
        self.key_file.write([])
        self.assertEqual(self.check().level, INFO)

    def test_no_secret_in_health_output(self):
        self.webui.key = NEW
        self.check()
        self.assert_no_secret_leaked()


class TestStoreAdminKey(unittest.TestCase):
    """ops admin-key must never replace a working key with something broken."""
    GOOD = "sk-" + "0123456789abcdef" * 2

    def run_store(self, clip, problem=""):
        self.stored, self.cleared = [], []
        ok, msg = store_admin_key(paste=lambda: clip, store=lambda s, k: self.stored.append((s, k)) or True,
                                  clear=lambda: self.cleared.append(True), check=lambda k: problem)
        return ok, msg

    def test_valid_key_is_stored_and_clipboard_cleared(self):
        ok, msg = self.run_store(f"  {self.GOOD}\n")
        self.assertTrue(ok)
        self.assertEqual(self.stored, [("ai-ops-openwebui-admin", self.GOOD)])
        self.assertEqual(self.cleared, [True])
        self.assertNotIn(self.GOOD, msg)

    def test_masked_dots_are_explained(self):
        ok, msg = self.run_store("•" * 35)
        self.assertFalse(ok)
        self.assertIn("Kopier-Symbol", msg)
        self.assertEqual(self.stored, [])

    def test_copied_command_is_rejected(self):
        ok, _ = self.run_store('security add-generic-password -U -a ops -s ai-ops-openwebui-admin -w "$(pbpaste)"')
        self.assertFalse(ok)
        self.assertEqual((self.stored, self.cleared), ([], []), "Zwischenablage bleibt, damit man sieht, was drin war")

    def test_key_rejected_by_open_webui_is_not_stored(self):
        ok, msg = self.run_store(self.GOOD, problem="/openai/config: HTTP 401")
        self.assertFalse(ok)
        self.assertIn("HTTP 401", msg)
        self.assertEqual(self.stored, [])


class TestSchedule(RotationTest):
    def set_rotated(self, days_ago):
        lib.save_state("rotation", {"gateway-key": {
            "rotated": (datetime.now() - timedelta(days=days_ago)).isoformat(timespec="seconds")}})

    def test_not_due_reports_age(self):
        self.set_rotated(10)
        self.assertTrue(Rotator(self.r, self.deps(), after_days=90).run_if_due())
        self.assertEqual(self.pushed, [])
        self.assertIn("Rotation in 80 Tagen", self.r.checks[-1].message)

    def test_due_rotates(self):
        self.set_rotated(91)
        Rotator(self.r, self.deps(), after_days=90).run_if_due()
        self.assertEqual(self.key_file.read(), [NEW])
        self.assertEqual(self.changes()[-1]["trigger"], "auto")

    def test_without_state_the_key_file_age_counts(self):
        old = time.time() - 100 * 86400
        os.utime(self.key_file.path, (old, old))
        self.assertAlmostEqual(Rotator(self.r, self.deps()).age_days(), 100, delta=0.1)


class TestKeyFile(unittest.TestCase):
    def test_atomic_owner_only(self):
        with tempfile.TemporaryDirectory() as d:
            kf = KeyFile(Path(d) / "api-key")
            self.assertEqual(kf.read(), [])
            kf.write([NEW, OLD])
            self.assertEqual(kf.read(), [NEW, OLD])
            self.assertEqual(oct(kf.path.stat().st_mode & 0o777), "0o600")
            self.assertEqual(sorted(os.listdir(d)), ["api-key"], "keine Temp-Datei bleibt liegen")


class TestSecretFile(unittest.TestCase):
    def test_yaml_is_a_secret_for_the_chart(self):
        text = secret_yaml(NEW)
        for line in ("kind: Secret", "  name: gateway-key", "  namespace: ai", f"  api-key: {NEW}"):
            self.assertIn(line + "\n", text)


class FakeWebUIServer:
    """Speaks the three Open WebUI admin endpoints the client uses, records requests."""
    TOKEN = "sk-admin"

    def __init__(self):
        fake = self
        self.openai = {"ENABLE_OPENAI_API": True, "OPENAI_API_BASE_URLS": [
            "http://10.254.254.254:8000/v1", "http://10.254.254.254:8083/v1"],
            "OPENAI_API_KEYS": ["dummy", OLD], "OPENAI_API_CONFIGS": {"1": {"enable": True}}}
        self.rag = {"PADDLEOCR_VL_TOKEN": OLD, "TOP_K": 3}
        self.posts = []

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def authorized(self):
                return self.headers.get("Authorization") == f"Bearer {fake.TOKEN}"

            def do_GET(self):
                if not self.authorized():
                    return self.reply(401, {"detail": "no"})
                self.reply(200, {"/openai/config": fake.openai, "/api/v1/retrieval/config": fake.rag}[self.path])

            def do_POST(self):
                if not self.authorized():
                    return self.reply(401, {"detail": "no"})
                data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.posts.append((self.path, data))
                if self.path == "/openai/config/update":
                    fake.openai = data
                elif self.path == "/api/v1/retrieval/config/update":
                    fake.rag.update(data)
                elif self.path == "/api/chat/completions":
                    return self.reply(200, {"choices": [{"message": {"content": "pong"}}]})
                self.reply(200, {"status": True})

        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


class TestOpenWebUIClient(unittest.TestCase):
    def setUp(self):
        self.srv = FakeWebUIServer()
        self.client = OpenWebUI(self.srv.url, FakeWebUIServer.TOKEN)

    def tearDown(self):
        self.srv.close()

    def test_reads_and_changes_only_the_gateway_connection(self):
        self.assertEqual(self.client.gateway_key(), OLD)
        self.client.set_gateway_key(NEW)
        self.assertEqual(self.srv.openai["OPENAI_API_KEYS"], ["dummy", NEW], "andere Verbindungen unverändert")
        self.assertEqual(self.srv.openai["OPENAI_API_CONFIGS"], {"1": {"enable": True}})

    def test_ocr_token_partial_update(self):
        self.client.set_ocr_token(NEW)
        self.assertEqual(self.srv.posts[-1], ("/api/v1/retrieval/config/update", {"PADDLEOCR_VL_TOKEN": NEW}))
        self.assertEqual((self.client.ocr_token(), self.srv.rag["TOP_K"]), (NEW, 3))

    def test_chat_check(self):
        self.assertTrue(self.client.chat_ok())
        self.assertEqual(self.srv.posts[-1][1]["messages"][0]["content"], "ping")   # < 12 chars: not filed

    def test_bad_admin_key_raises(self):
        with self.assertRaises(WebUIError):
            OpenWebUI(self.srv.url, "sk-falsch").gateway_key()

    def test_ambiguous_connection_raises(self):
        self.srv.openai["OPENAI_API_BASE_URLS"].append("http://other:8083/v1")
        with self.assertRaises(WebUIError):
            self.client.gateway_key()


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Gateway tests: streaming, priority of chats, thinking budget."""
import dataclasses
import contextlib
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import gateway_fakes  # noqa: F401  (first: language)
from gateway import config
from gateway.coder import CoderManager
from gateway.stats import StatsWriter
from gateway_fakes import FakeThinker, img_msg


# ── Time to first token (ttft_s / answer_s) ───────────────────
class TestFirstToken(unittest.TestCase):
    def sse(self, delta):
        return ("data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n").encode()

    def test_kinds(self):
        from gateway.guard import first_token_kind
        self.assertEqual(first_token_kind(self.sse({"reasoning": "hm"}).decode()), "thinking")
        self.assertEqual(first_token_kind(self.sse({"content": "Hallo"}).decode()), "answer")
        self.assertEqual(first_token_kind(self.sse({"tool_calls": [{"index": 0}]}).decode()), "answer")
        self.assertIsNone(first_token_kind(self.sse({"role": "assistant"}).decode()))
        self.assertIsNone(first_token_kind("data: [DONE]"))

    def test_relay_records_thinking_then_answer(self):
        import io
        from gateway.stream import relay_stream
        t0 = time.time()
        class Slow:                          # model stream: role → (0.1 s) thinking → (0.1 s) answer
            def __iter__(self_):
                yield self.sse({"role": "assistant"}); yield b"\n"
                time.sleep(0.1); yield self.sse({"reasoning": "Überlege"}); yield b"\n"
                time.sleep(0.1); yield self.sse({"content": "51"}); yield b"\n"
                yield b"data: [DONE]\n"
        out = io.BytesIO()
        timing = {"ttft_s": None, "answer_s": None}
        content, loop = relay_stream(out, Slow(), "daily", "m", timing, t0)
        self.assertEqual(content, "51")
        self.assertGreaterEqual(timing["ttft_s"], 0.09)
        self.assertGreaterEqual(timing["answer_s"] - timing["ttft_s"], 0.09)
        self.assertIn(b"51", out.getvalue())    # stream is passed through unchanged


# ── Chats take priority over background tasks ──────────────────
class TestPrefillGate(unittest.TestCase):
    def test_task_waits_until_chat_has_first_token(self):
        from gateway.priority import PrefillGate
        g = PrefillGate(grace_s=0.05, max_wait_s=2)
        g.enter()
        threading.Timer(0.3, g.leave).start()        # chat delivers its first token after 0.3 s
        waited = g.wait_turn()
        self.assertGreaterEqual(waited, 0.28)
        self.assertLess(waited, 1.0)

    def test_task_waits_only_grace_when_idle(self):
        from gateway.priority import PrefillGate
        g = PrefillGate(grace_s=0.05, max_wait_s=2)
        waited = g.wait_turn()
        self.assertGreaterEqual(waited, 0.045)        # the chat of the same question may still be on its way
        self.assertLess(waited, 0.5)

    def test_chat_arriving_during_grace_gets_priority(self):
        from gateway.priority import PrefillGate
        g = PrefillGate(grace_s=0.1, max_wait_s=2)   # Open WebUI often sends the task shortly BEFORE the chat
        threading.Timer(0.02, g.enter).start()
        threading.Timer(0.4, g.leave).start()
        self.assertGreaterEqual(g.wait_turn(), 0.38)

    def test_never_waits_longer_than_max(self):
        from gateway.priority import PrefillGate
        g = PrefillGate(grace_s=0.01, max_wait_s=0.2)
        g.enter()                                     # chat hangs → title comes anyway
        waited = g.wait_turn()
        self.assertGreaterEqual(waited, 0.18)
        self.assertLess(waited, 1.0)
        self.assertEqual(g.busy(), 1)
        g.leave(); g.leave()                          # nie negativ
        self.assertEqual(g.busy(), 0)


class TestThinkBudget(unittest.TestCase):
    def setUp(self):
        from gateway.server import App, GatewayServer
        self.fake = FakeThinker()
        self.addCleanup(self.fake.close)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patches = [mock.patch.dict(config.TARGETS, {"daily": dataclasses.replace(config.DAILY, port=self.fake.port)}),
                   mock.patch.dict(os.environ, {"QWEN_THINK_BUDGET_S": "0.2", "QWEN_AUTO_TRIAGE": "0"})]
        for p in patches:
            p.start(); self.addCleanup(p.stop)
        self.stats = os.path.join(self.tmp.name, "s.jsonl")
        self.gateway = GatewayServer(("127.0.0.1", 0), App(stats=StatsWriter(self.stats, max_bytes=1_000_000)))
        self.addCleanup(self.gateway.server_close)
        threading.Thread(target=self.gateway.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(self.gateway.shutdown)

    def chat(self, model, question="Eine Frage zum Nachdenken?", memory="off"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}/v1/chat/completions",
                                     json.dumps({"model": model, "stream": True, "messages": [
                                         {"role": "user", "content": question}]}).encode(),
                                     {"Content-Type": "application/json", "X-Qwen-Memory": memory})
        t0 = time.time()
        text = urllib.request.urlopen(req, timeout=10).read().decode()
        with open(self.stats) as f:
            return text, time.time() - t0, json.loads(f.readlines()[-1])

    def test_activity_only_for_who_knows_the_key(self):
        from gateway.auth import KeyRing, proof
        url, now = f"http://127.0.0.1:{self.gateway.server_address[1]}/health", time.time()
        good = proof("k", now)
        self.assertNotIn("k", good.split(".")[1])
        for keys, sent, seen in ((("k",), "", False), (("k",), "1", False), (("k",), "k", False), (("k",), proof("x", now), False), (("k",), proof("k", now - 60), False),
                                 (("k",), "²." + good.split(".")[1], False), (("k",), good, True), (("new", "k"), good, True), ((), good, False), ((), proof("", now), False)):
            ring = KeyRing(static=keys)
            with self.subTest(keys=keys, sent=sent), mock.patch.object(self.gateway.app, "keys", ring):
                request = urllib.request.Request(url, headers={"X-Qwen-Dashboard": sent})
                with urllib.request.urlopen(request, timeout=3) as response:
                    self.assertEqual("activity" in json.load(response), seen)      # the rest of /health stays open to all

    def test_text_recognition_counts_once_and_ends(self):
        seen = []

        def recognize(asks, fails=False):
            def layout(payload, ensure_vision):
                for _ in range(asks):
                    ensure_vision()
                seen.append(self.gateway.app.activity.snapshot()["active"])
                if fails:
                    raise ValueError("no")
                return {}, {"pages": 1, "ocr_pages": asks}
            request = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}/layout-parsing", b"{}", {"Content-Type": "application/json"})
            with mock.patch("gateway.server.layout_parsing", layout), mock.patch("gateway.server.target_up", return_value=True), \
                    self.assertRaises(urllib.error.HTTPError) if fails else contextlib.nullcontext() as refused:
                urllib.request.urlopen(request, timeout=5).close()
            if fails:
                refused.exception.close()
                self.assertEqual(refused.exception.code, 500)
        for asks, fails in ((0, False), (3, False), (2, True)):
            recognize(asks, fails)
        self.assertEqual((seen, self.gateway.app.activity.snapshot()["active"]), ([{}, {"ocr": 1}, {"ocr": 1}], {}))

    def test_local_dashboard_observes_request_without_changing_normal_health(self):
        url = f"http://127.0.0.1:{self.gateway.server_address[1]}/health"

        def health(dashboard):
            headers = {"X-Qwen-Dashboard": proof("k", time.time())} if dashboard else {}
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=3) as response:
                return json.load(response)

        from gateway.auth import KeyRing, proof
        from gateway.forward import Forwarder
        keys = mock.patch.object(self.gateway.app.keys, "proven", KeyRing(static=("k",)).proven)
        keys.start()
        self.addCleanup(keys.stop)
        run = Forwarder.run
        observed = []

        def observe(*args, **kwargs):
            observed.append(health(True)["activity"])
            return run(*args, **kwargs)

        with mock.patch.object(Forwarder, "run", observe):
            self.chat("qwen-fast")
        self.assertEqual(observed[0]["active"], {"chat": 1})
        self.assertNotIn("activity", health(False))
        self.assertEqual(health(True)["activity"], {"active": {}, "recent": ["chat"]})

    def test_long_thinking_is_cut_and_answered_directly(self):
        from gateway.policies import THINK_CUT_HINT
        text, took, row = self.chat("qwen-auto")
        self.assertLess(took, 2.0)                                # instead of 4 s of endless thinking
        self.assertIn("Gedanke 0", text)                          # reasoning reached the client live
        self.assertIn('"content": "Antwort"', text)
        self.assertEqual(len(self.fake.bodies), 2)
        second = self.fake.bodies[1]
        self.assertIs(second["chat_template_kwargs"]["enable_thinking"], False)
        self.assertIn(THINK_CUT_HINT.split(".")[0], second["messages"][0]["content"])
        self.assertIn("Gedanke 0", second["messages"][0]["content"])   # the reasoning is not lost
        self.assertTrue(row["think_capped"])
        self.assertNotIn("reasoning", row)                       # reasoning text doesn't end up in the statistics
        self.assertIsNotNone(row["answer_s"])

    def test_second_request_fails_after_the_budget(self):
        """HTTP 500 after the thinking was cut: the open stream ends readably, nothing counts as a good answer."""
        self.fake.fail_direct = (500, b'{"error": "out of memory"}')
        with self.assertLogs("gateway", "ERROR"):
            text, took, row = self.chat("qwen-auto")
        self.assertIn("Gedanke 0", text)
        self.assertIn("HTTP 500", text)                          # visible for the user, as a normal message …
        self.assertNotIn("out of memory", text)                  # … not the raw JSON in the middle of the stream
        self.assertTrue(text.endswith("data: [DONE]\n\n"))
        self.assertIn("HTTP 500", row["error"])
        self.assertFalse(row["memory_saved"])

    def remembered(self) -> list:
        saved = []

        class Memory:
            enrich = staticmethod(lambda msgs, wing: (msgs, 0))
            remember = staticmethod(lambda *a: saved.append(a) or True)
        self.gateway.app.memory = Memory()
        return saved

    def test_model_that_breaks_off_is_not_a_good_answer(self):
        """It ends without [DONE]: said in the chat, not remembered, and what was already visible stays."""
        saved, self.fake.break_off = self.remembered(), "early"
        for model, before in (("qwen-fast", ""), ("qwen-auto", "Gedanke 0")):        # alone, and after the thinking budget
            with self.subTest(model), self.assertLogs("gateway", "ERROR"):
                text, took, row = self.chat(model, memory="on")
                self.assertIn(before, text)
                self.assertIn("Halbe Ant", text)
                self.assertIn("die Antwort brach ab", text)
                self.assertTrue(text.endswith("data: [DONE]\n\n"))
                self.assertEqual((row["error"], row["chars"], row["memory_saved"]), ("die Antwort brach ab", len("Halbe Ant"), False))
        self.assertEqual(saved, [])

    def test_reset_by_the_model_is_not_a_client_that_went_away(self):
        self.fake.break_off = "reset"
        with self.assertLogs("gateway", "ERROR"), self.assertRaises(urllib.error.HTTPError) as ctx:
            self.chat("qwen-fast")
        self.assertEqual(ctx.exception.code, 502)
        ctx.exception.close()

    def test_answers_that_are_not_streamed(self):
        """Read completely before the headers go out: an answer that breaks off is a 502 and not half a 200."""
        import http.server
        good = b'{"choices": [{"message": {"content": "51"}}]}'
        replies = {"good": (good, len(good)), "cut": (good[:20], len(good)), "cut, no length": (good[:20], None), "no text": (b"[]", 2)}

        class Model(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a): pass
            do_GET = lambda self: (self.send_response(200), self.end_headers())  # noqa: E731

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                raw, length = replies[body["messages"][-1]["content"]]
                self.send_response(200)
                if length is not None:
                    self.send_header("Content-Length", str(length))
                self.end_headers()
                self.wfile.write(raw)
        model = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Model)
        self.addCleanup(model.server_close)
        self.addCleanup(model.shutdown)
        threading.Thread(target=model.serve_forever, args=(0.02,), daemon=True).start()

        def rows():
            if not os.path.exists(self.stats):
                return []
            with open(self.stats) as f:
                return [line for line in f.read().splitlines(True) if line.endswith("\n")]
        with mock.patch.dict(config.TARGETS, {"daily": dataclasses.replace(config.DAILY, port=model.server_address[1])}):
            for name, (raw, _) in replies.items():
                before = len(rows())
                broken = name.startswith("cut")
                req = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}/v1/chat/completions",
                                             json.dumps({"model": "qwen-fast", "messages": [{"role": "user", "content": name}]}).encode(),
                                             {"Content-Type": "application/json", "X-Qwen-Memory": "off"})
                with self.subTest(name), self.assertLogs("gateway", "ERROR" if broken else "INFO"):
                    try:
                        with urllib.request.urlopen(req, timeout=10) as r:
                            status, got = r.status, r.read()
                    except urllib.error.HTTPError as e:
                        status, got = e.code, e.read()
                    self.assertEqual(status, 502 if broken else 200)
                    if not broken:
                        self.assertEqual(got, raw)
                    deadline = time.monotonic() + 5
                    while len(rows()) == before and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertEqual(len(rows()), before + 1)
                    row = json.loads(rows()[-1])
                    self.assertEqual((row["status"], bool(row["error"]), row["chars"]), (status, broken, 2 if name == "good" else 0))

    def test_triage_does_not_collect_without_end(self):
        from gateway import stream

        def endless():                    # a model that never gets to the point
            for _ in range(40):
                yield b'data: {"choices": [{"delta": {"reasoning": "hm"}}]}\n'
            self.fail("reads on after the limit")
        with mock.patch.object(stream, "TRIAGE_MAX_BYTES", 1000):
            decision, buffered = stream.triage_peek(endless())
        self.assertEqual(decision, "direkt")
        self.assertLess(len(b"".join(buffered)), 1100)

    def test_a_line_without_end_is_an_error(self):
        import io
        from gateway import stream

        class Model(io.BytesIO):
            def __iter__(self):
                raise AssertionError("reads a whole line, however long")
        with mock.patch.object(stream, "LINE_MAX_BYTES", 100):
            self.assertEqual(list(stream.lines(Model(b"a" * 99 + b"\nb"))), [b"a" * 99 + b"\n", b"b"])
            model = Model(b"x" * 5000)
            with self.assertRaises(stream.UpstreamError):
                stream.triage_peek(model)
            self.assertEqual(model.tell(), 101)

    def test_nothing_after_the_end_of_an_answer_counts(self):
        import io
        from gateway.stream import UpstreamError, relay_stream

        def model(*end):
            yield b'data: {"choices": [{"delta": {"content": "51"}}]}\n'
            yield b"\n"
            yield from end
            raise ConnectionResetError("after the end")
        for end in ((b"data: [DONE]\n",), (b"data: [DONE]",), (b"data:[DONE]\r\n", b"\r\n"),
                    (b"data: [D ONE]\n", b"\n", b"data: [DONE]\n")):
            out = io.BytesIO()
            self.assertEqual(relay_stream(out, model(*end), "daily", "m"), ("51", False))
            self.assertTrue(out.getvalue().endswith(b"\n\ndata: [DONE]\n\n"), "the last event must be complete")
        with self.assertRaises(UpstreamError):
            relay_stream(io.BytesIO(), model(b"data: [D ONE]\n", b"\n"), "daily", "m")

    def test_client_that_goes_away_stops_the_model(self):
        from gateway.forward import Forwarder
        gone = mock.Mock(**{"wfile.write.side_effect": BrokenPipeError()})
        f = Forwarder(gone)
        result = f.run("daily", {"model": "m", "stream": True, "messages": [{"role": "user", "content": "x"}]}, True)
        self.assertEqual((result["error"], [c.sock for c in f.open]), ("client_closed", [None]))

    def test_failed_second_request_is_not_remembered(self):
        saved = self.remembered()
        self.fake.fail_direct = (500, b"{}")
        with self.assertLogs("gateway", "ERROR"):
            self.chat("qwen-auto", memory="on")
        self.assertEqual(saved, [])
        self.fake.fail_direct = None
        self.chat("qwen-auto", memory="on")
        self.assertEqual(len(saved), 1)

    def test_daily_dies_during_the_second_request(self):
        from gateway.watchdog import DailyWatchdog
        kills = []
        self.gateway.app.watchdog = DailyWatchdog(0, kill=lambda: kills.append(1))
        self.fake.fail_direct = (404, b'{"error": "generation thread died"}')
        with self.assertLogs("gateway", "ERROR"):
            text, took, row = self.chat("qwen-auto")
        self.assertIn("neu gestartet", text)
        self.assertEqual((kills, row["error"]), ([1], "daily_dead"))

    def test_crashing_model_start_is_answered_and_released(self):
        """ensure_up() raises (e.g. program missing): coder falls back to Daily, an image gets a 503, no counter leaks."""
        def broken():
            raise FileNotFoundError("mlx_lm.server")
        app = self.gateway.app
        app.coder = CoderManager(start_process=broken, is_up=lambda: False, idle_seconds=60, label="Coder")
        app.vision = CoderManager(start_process=broken, is_up=lambda: False, idle_seconds=60, label="Vision")
        dead = {n: dataclasses.replace(config.TARGETS[n], port=1) for n in ("coder", "vision")}   # nothing listens there
        with mock.patch.dict(config.TARGETS, dead), self.assertLogs("gateway", "ERROR"):
            text, took, row = self.chat("qwen-coder")
            self.assertEqual((row["target"], app.coder._active), ("daily", 0))
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.chat("qwen-vision", img_msg()["content"])
            ctx.exception.close()
        end = time.time() + 5       # the client has its answer a moment before the request is over
        while app.vision._active and time.time() < end:
            time.sleep(0.01)
        self.assertEqual((ctx.exception.code, app.vision._active), (503, 0))

    def test_coder_that_may_not_be_used_gets_no_request(self):
        """It still answers while it is being unloaded; the request would break off in the middle."""
        app = self.gateway.app
        app.coder = CoderManager(start_process=lambda: self.fail("already up"), is_up=lambda: True, idle_seconds=60, rival_wait=0.1)
        app.coder._stopping = True
        with mock.patch.dict(config.TARGETS, {"coder": dataclasses.replace(config.CODER, port=self.fake.port)}):
            with self.assertLogs("gateway", "WARNING"):
                self.assertEqual(self.chat("qwen-coder")[2]["target"], "daily")

    def test_fallback_to_coder_holds_the_coder(self):
        """Daily is down and Coder answers: Vision must not push it out in the middle of that answer."""
        app = self.gateway.app
        app.coder = CoderManager(start_process=lambda: self.fail("already up"), is_up=lambda: True, idle_seconds=60)
        ports = {"daily": dataclasses.replace(config.DAILY, port=1), "coder": dataclasses.replace(config.CODER, port=self.fake.port)}
        with mock.patch.dict(config.TARGETS, ports), self.assertLogs("gateway", "WARNING"):
            seen, done = [], threading.Event()

            def watch():
                while not done.is_set():
                    seen.append(app.coder._active)
                    time.sleep(0.01)
            t = threading.Thread(target=watch)
            t.start()
            try:
                _, _, row = self.chat("qwen-daily")
            finally:
                done.set(); t.join()
            self.assertEqual((row["target"], max(seen)), ("coder", 1))
            deadline = time.time() + 2
            while app.coder._active and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(app.coder._active, 0)
            app.coder._stopping = True                            # just being unloaded: no answer from it
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.chat("qwen-daily")
            ctx.exception.close()
            self.assertEqual((ctx.exception.code, app.coder._active), (503, 0))

    def test_triage_easy_question_answers_without_thinking(self):
        os.environ["QWEN_AUTO_TRIAGE"] = "1"   # off by default in this class — explicitly on here
        text, took, row = self.chat("qwen-auto", "Hauptstadt von Australien?")
        self.assertEqual(len(self.fake.bodies), 1)                # only the no-thinking request
        self.assertIn('"content": "Antwort"', text)
        self.assertEqual(row["triage"], "direkt")
        self.assertLess(took, 1.0)

    def test_triage_hard_question_thinks_without_hint(self):
        from gateway.policies import TRIAGE_HINT
        os.environ["QWEN_AUTO_TRIAGE"] = "1"
        text, took, row = self.chat("qwen-auto", "Eine schwere Rechnung?")
        self.assertEqual(row["triage"], "denken")
        self.assertNotIn("DENKEN", text)                          # the marker never reaches the chat
        self.assertIn("Gedanke 0", text)                          # second request thinks (here with a budget cut)
        second = self.fake.bodies[1]
        self.assertIsNot((second.get("chat_template_kwargs") or {}).get("enable_thinking"), False)
        self.assertNotIn(TRIAGE_HINT, json.dumps(second, ensure_ascii=False))   # instruction only in the triage request

    def test_triage_is_on_by_default(self):
        os.environ.pop("QWEN_AUTO_TRIAGE", None)
        self.assertTrue(config.auto_triage())

    def test_safety_net_rules(self):
        from gateway.policies import needs_care, triage_request
        for q in ("Ist Warren Buffett noch am Leben?", "Wie steht der DAX heute?", "Was kostet der Ball, wenn beide 1,10 € "
                  "kosten und der Schläger 1 € mehr?", "Wer ist aktuell Bundeskanzler?", "Wetter in Ingolstadt?"):
            self.assertTrue(needs_care(q), q)
        for q in ("Wer hat den Faust geschrieben?", "Erkläre mir künstliche Intelligenz", "Was bedeutet ASAP?",
                  "Schreib eine E-Mail an meinen Vermieter wegen der Heizung."):
            self.assertFalse(needs_care(q), q)
        self.assertEqual(triage_request({"messages": [], "temperature": 0.6})["temperature"], 0.0)

    def test_safety_net_skipped_after_search_results(self):
        import urllib.request
        os.environ["QWEN_AUTO_TRIAGE"] = "1"
        msgs = [{"role": "user", "content": "Wie steht der DAX heute?"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function",
                 "function": {"name": "search_web", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "1", "content": "DAX 24.100 Punkte"}]
        req = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}/v1/chat/completions",
                                     json.dumps({"model": "qwen-auto", "stream": True, "messages": msgs}).encode(),
                                     {"Content-Type": "application/json", "X-Qwen-Memory": "off"})
        urllib.request.urlopen(req, timeout=10).read()
        with open(self.stats) as f:
            row = json.loads(f.readlines()[-1])
        self.assertEqual(row["triage"], "direkt")               # summarising search results: no detour via thinking
        self.assertEqual(len(self.fake.bodies), 1)

    def test_research_followup_in_image_chat_uses_triage(self):   # search rounds without thinking first
        import urllib.request
        os.environ["QWEN_AUTO_TRIAGE"] = "1"
        msgs = [img_msg(), {"role": "assistant", "content": "Ein Cartoon."},
                {"role": "user", "content": "Mach kurz eine Recherche dazu"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "1", "type": "function",
                 "function": {"name": "search_web", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "1", "content": "Ergebnisse"}]
        req = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}/v1/chat/completions",
                                     json.dumps({"model": "qwen-auto", "stream": True, "messages": msgs}).encode(),
                                     {"Content-Type": "application/json", "X-Qwen-Memory": "off"})
        urllib.request.urlopen(req, timeout=10).read()
        with open(self.stats) as f:
            row = json.loads(f.readlines()[-1])
        self.assertEqual((row["how"], row["triage"]), ("recherche", "direkt"))
        self.assertEqual(len(self.fake.bodies), 1)

    def test_safety_net_reroutes_direct_answer(self):
        os.environ["QWEN_AUTO_TRIAGE"] = "1"
        text, took, row = self.chat("qwen-auto", "Lebt er heute noch?")    # triage says "direkt", safety net applies
        self.assertEqual(row["triage"], "netz")
        self.assertIn("Gedanke 0", text)                         # thorough path (thinks)
        self.assertNotIn('"content": "Antwort"', text.split("Gedanke 0")[0])   # direct answer never sent

    def test_qwen_fast_thinks_for_current_state_questions(self):
        text, took, row = self.chat("qwen-fast", "Lebt Warren Buffett noch?")
        self.assertIsNot((self.fake.bodies[0].get("chat_template_kwargs") or {}).get("enable_thinking"), False)
        self.assertTrue(row.get("fast_safety"))
        self.assertIn("Gedanke 0", text)                          # thorough path

    def test_qwen_fast_never_thinks(self):
        text, took, row = self.chat("qwen-fast")
        self.assertEqual(len(self.fake.bodies), 1)
        self.assertIs(self.fake.bodies[0]["chat_template_kwargs"]["enable_thinking"], False)
        self.assertIn('"content": "Antwort"', text)
        self.assertNotIn("think_capped", row)
        self.assertIn("qwen-fast", config.PUBLIC_MODELS)
        import urllib.request
        listed = json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.gateway.server_address[1]}/v1/models", timeout=10))
        self.assertEqual([m["id"] for m in listed["data"]], ["qwen-auto", "qwen-coder", "qwen-fast"])


if __name__ == "__main__":
    unittest.main()

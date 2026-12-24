#!/usr/bin/env python3
"""Tests of the routing rules and the AI gateway.

  python3 scripts/test_gateway.py          # quick tests without models
  python3 scripts/test_gateway.py --live   # also against the running stack (ai-qwen-mlx), ~1–2 min

Run them after every change of the package scripts/gateway/ or a `pipx upgrade mlx-lm` (alias: ai-test).
Standard library only (unittest).
"""
import dataclasses, json, os, socket, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.request
from unittest import mock

os.environ["AI_LANG"] = "de"   # this way the translations are checked as well

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway import config                                         # noqa: E402
from gateway.coder import CoderManager, make_rivals                # noqa: E402
from gateway.guard import closing_events, content_delta, detect_loop  # noqa: E402
from gateway.memory import (MAX_CHAT_MEMORY_CHARS, MAX_DISTANCE, MEMORY_FOOTER, MEMORY_HEADER,  # noqa: E402
                            OFF_HEADER, WING, BlockStore, Memory, MemoryClient, format_block, is_background_task,
                            USER_HEADER, block_key, memory_wanted, memory_wing, with_memories)
from gateway.policies import IDENTITY_HINT, LANG_HINT, date_hint, prepare_request, with_system_hint  # noqa: E402
from gateway.routing import FORCED, choose_target, has_images, pick_target, route  # noqa: E402
from gateway.stats import StatsWriter                              # noqa: E402

LIVE = "--live" in sys.argv
GATEWAY = "http://localhost:8083/v1"


# ── Routing rules ─────────────────────────────────────────────
class TestRouting(unittest.TestCase):
    CASES = [
        # (message, expected target)
        ("Schreibe eine Python-Funktion, die prüft ob eine Zahl prim ist.", "coder"),
        ("Schreibe eine Java-Klasse Stack mit push und pop.", "coder"),
        ("Schreib mir eine Funktion die Zahlen sortiert", "coder"),
        ("Schreib mir ein Programm für Primzahlen", "coder"),
        ("Erstelle ein Skript, das Backups macht", "coder"),
        ("Die Funktion wirft einen Fehler", "coder"),
        ("code mir ein hello world", "coder"),
        ("kubectl get pods zeigt CrashLoopBackOff", "coder"),
        ("TypeError: undefined is not a function", "coder"),
        ("bu kodda hata var mı", "coder"),
        ("how do I center a div in css", "coder"),
        ("fix my regex", "coder"),
        ("Wie heißt die Hauptstadt von Australien?", "daily"),
        ("was ist die Hauptstadt von Indonesien?", "daily"),
        ("Was ist der Dresscode für eine Hochzeit?", "daily"),
        ("Erkläre mir wie ein Container-Schiff funktioniert", "daily"),
        ("Wie funktioniert eine Wärmepumpe?", "daily"),
        ("Erkläre mir die Nord-Süd-Achse", "daily"),
        ("Gib mir ein Rezept für Linsensuppe", "daily"),
        ("Schreib mir einen Brief an meine Oma", "daily"),
        ("Schreib mir eine E-Mail an meinen Vermieter", "daily"),
        ("Erstelle mir einen Trainingsplan", "daily"),
        ("wie gehts dir?", "daily"),
    ]

    def test_single_messages(self):
        for text, want in self.CASES:
            with self.subTest(text=text):
                self.assertEqual(route(text, None), want)

    def test_coding_conversation_stays_with_coder(self):
        conv = ["code mir einen dispatcher",
                "Wie kann ich den Dispatcher so erweitern, dass er auch Async-Handler unterstützt?",
                "wie integriere ich den dispatcher in eine Kubernetes pods",
                "Wie kann ich den Dispatcher mit Kubernetes Secrets konfigurieren?",
                "jetzt mit docstring"]
        msgs = []
        for q in conv:
            msgs.append({"role": "user", "content": q})
            with self.subTest(text=q):
                self.assertEqual(pick_target(msgs), "coder")
            msgs.append({"role": "assistant", "content": "..."})

    def test_topic_change_leaves_coder(self):
        msgs = [{"role": "user", "content": "code mir einen dispatcher"},
                {"role": "assistant", "content": "..."},
                {"role": "user", "content": "danke! und was ist die Hauptstadt von Peru?"}]
        self.assertEqual(pick_target(msgs), "daily")

    def test_short_general_question_leaves_coder(self):
        for q in ["Wie wird das Wetter morgen?", "Was ist die Hauptstadt von Frankreich?",
                  "Erzähl mir einen Witz", "Was kann ich heute Abend kochen?", "wie gehts dir?",
                  "Who won the World Cup 2014?", "bugün hava nasıl?"]:
            msgs = [{"role": "user", "content": "Schreibe eine Python-Funktion für Fibonacci"},
                    {"role": "assistant", "content": "..."},
                    {"role": "user", "content": q}]
            with self.subTest(text=q):
                self.assertEqual(pick_target(msgs), "daily")

    def test_short_followup_after_coder(self):
        for q in ["mach es kürzer", "Wie funktioniert das?", "jetzt mit docstring", "now add tests",
                  "make it shorter", "bunu kısalt", "Das klappt nicht"]:
            msgs = [{"role": "user", "content": "Schreibe eine Python-Funktion für Fibonacci"},
                    {"role": "assistant", "content": "..."},
                    {"role": "user", "content": q}]
            with self.subTest(text=q):
                self.assertEqual(pick_target(msgs), "coder")

    def test_short_followup_after_daily(self):
        msgs = [{"role": "user", "content": "Plane eine 3-Tage-Reise nach Rom"},
                {"role": "assistant", "content": "..."},
                {"role": "user", "content": "mach es kürzer"}]
        self.assertEqual(pick_target(msgs), "daily")

    def test_multipart_content(self):
        msgs = [{"role": "user", "content": [{"type": "text", "text": "Schreibe eine Python-Funktion für Fibonacci"}]}]
        self.assertEqual(pick_target(msgs), "coder")


# ── Loop detection ─────────────────────────────────────────────
DEPLOYMENT = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: {name}
spec:
  replicas: 3
  selector:
    matchLabels:
      app: {name}
  template:
    metadata:
      labels:
        app: {name}
    spec:
      containers:
      - name: {name}
        image: {name}:latest
        ports:
        - containerPort: 8080
"""


class TestLoopDetector(unittest.TestCase):
    def test_short_text_never_loops(self):
        self.assertIsNone(detect_loop("abc " * 500))

    def test_normal_answer_with_several_manifests(self):
        text = "Hier die Manifeste:\n```yaml\n" + "---\n".join(
            DEPLOYMENT.format(name=n) for n in ("api", "worker", "dispatcher")) + "```\n" + \
            "Erklärung: " + " ".join(f"Punkt {i} beschreibt Schritt {i}." for i in range(80))
        self.assertIsNone(detect_loop(text))

    def test_verbatim_repetition(self):
        block = DEPLOYMENT.format(name="dispatcher") + "---\n"
        self.assertIsNotNone(detect_loop("```yaml\n" + block * 12))

    def test_paragraph_repetition(self):
        para = ("Möchtest du einen spezifischen Kubernetes-Dispatcher für deine Anwendung? Ich habe einen "
                "Kubernetes-Dispatcher mit Modul-Management und Beispielimplementierung erstellt.\n\n")
        self.assertIsNotNone(detect_loop("Intro.\n\n" + para * 20))

    def test_streaming_simulation_catches_loop_early(self):
        text = "```yaml\n" + (DEPLOYMENT.format(name="dispatcher") + "---\n") * 40
        hit = next((n for n in range(400, len(text) + 400, 400) if detect_loop(text[:n])), None)
        self.assertIsNotNone(hit)
        self.assertLess(hit, 6000, "Schleife sollte nach wenigen tausend Zeichen erkannt werden")


# ── Target choice ──────────────────────────────────────────────
class TestChooseTarget(unittest.TestCase):
    def test_forced_public_and_real_ids(self):
        self.assertEqual(choose_target({"model": "qwen-daily", "messages": [{"role": "user", "content": "python code"}]}), ("daily", "fest"))
        self.assertEqual(choose_target({"model": "qwen-coder"}), ("coder", "fest"))

    def test_background_tasks_with_fixed_model_are_still_tasks(self):
        task = [{"role": "user", "content": "### Task:\nGenerate a concise title."}]
        for model in ("qwen-fast", "qwen-coder", "qwen-daily", config.CODER.hf_id):
            self.assertEqual(choose_target({"model": model, "messages": task}), ("daily", "aufgabe"), model)
        self.assertEqual(choose_target({"model": "qwen-fast", "messages": [{"role": "user", "content": "Hallo"}]}),
                         ("daily", "fest"))

    def test_background_tasks_go_to_daily(self):
        """Open WebUI generates titles/tags with qwen-auto; the history contains code → must not load the coder."""
        task = "### Task:\nGenerate a concise title.\n<chat_history>\nUSER: fix this python traceback in def main()\n</chat_history>"
        self.assertEqual(choose_target({"model": "qwen-auto", "messages": [{"role": "user", "content": task}]}),
                         ("daily", "aufgabe"))
        # also with the coder selected: a title doesn't load 17–24 GB (since 2026-12-04)
        self.assertEqual(choose_target({"model": "qwen-coder", "messages": [{"role": "user", "content": task}]}),
                         ("daily", "aufgabe"))
        self.assertEqual(choose_target({"model": config.CODER.hf_id}), ("coder", "fest"))

    def test_auto_and_unknown_models_route_by_content(self):
        msgs = [{"role": "user", "content": "Schreibe eine Python-Funktion"}]
        self.assertEqual(choose_target({"model": "qwen-auto", "messages": msgs}), ("coder", "auto"))
        self.assertEqual(choose_target({"model": "gpt-4", "messages": msgs}), ("coder", "auto"))
        self.assertEqual(choose_target({}), ("daily", "auto"))


# ── Request rules (policies) ───────────────────────────────────
TOOLS = [{"type": "function", "function": {"name": f"t{i}", "parameters": {"type": "object"}}} for i in range(3)]


class TestPrepareRequest(unittest.TestCase):
    def test_sets_real_model_id_and_sampling_defaults(self):
        out = prepare_request({"model": "qwen-auto", "messages": []}, "daily").body
        self.assertEqual(out["model"], config.DAILY.hf_id)
        for k, v in config.DAILY.request_sampling.items():
            self.assertEqual(out[k], v)

    def test_background_task_without_thinking(self):
        body = {"messages": [{"role": "user", "content": "### Task: Titel"}], "chat_template_kwargs": {"x": 1}}
        out = prepare_request(body, "daily", thinking=False).body
        self.assertEqual(out["chat_template_kwargs"], {"enable_thinking": False, "x": 1})
        self.assertEqual(body["chat_template_kwargs"], {"x": 1})                    # original unchanged
        self.assertNotIn("chat_template_kwargs", prepare_request({"messages": []}, "daily").body)   # Chats denken
        forced = prepare_request({"messages": [], "chat_template_kwargs": {"enable_thinking": True}}, "daily",
                                 thinking=False)
        self.assertTrue(forced.body["chat_template_kwargs"]["enable_thinking"])    # client setting wins

    def test_client_sampling_wins(self):
        out = prepare_request({"messages": [], "temperature": 0.1}, "coder").body
        self.assertEqual(out["temperature"], 0.1)
        self.assertEqual(out["presence_penalty"], config.CODER.request_sampling["presence_penalty"])

    def test_coder_gets_language_hint_and_loses_tools(self):
        p = prepare_request({"messages": [{"role": "user", "content": "x"}], "tools": TOOLS, "tool_choice": "auto"}, "coder")
        self.assertEqual(p.tools_stripped, 3)
        self.assertNotIn("tools", p.body)
        self.assertNotIn("tool_choice", p.body)
        self.assertEqual(p.body["messages"][0]["role"], "system")
        self.assertTrue(p.body["messages"][0]["content"].endswith("\n\n" + LANG_HINT))

    def test_coder_keeps_only_research_tools(self):
        owui = [{"type": "function", "function": {"name": n, "parameters": {"type": "object"}}}
                for n in ("search_web", "fetch_url", "create_tool", "add_memory", "write_note", "view_file")]
        p = prepare_request({"messages": [], "tools": owui, "tool_choice": "auto"}, "coder")
        self.assertEqual([t["function"]["name"] for t in p.body["tools"]], ["search_web", "fetch_url", "view_file"])
        self.assertEqual(p.tools_stripped, 3)
        self.assertEqual(p.body["tool_choice"], "auto")

    def test_coder_tools_can_be_enabled(self):
        p = prepare_request({"messages": [], "tools": TOOLS}, "coder", coder_tools=True)
        self.assertEqual(p.tools_stripped, 0)
        self.assertEqual(len(p.body["tools"]), 3)

    def test_daily_keeps_tools_and_messages(self):
        msgs = [{"role": "user", "content": "x"}]
        p = prepare_request({"messages": msgs, "tools": TOOLS}, "daily")
        self.assertEqual(p.body["tools"], TOOLS)
        self.assertEqual(p.body["messages"][1:], msgs)

    def test_date_hint_in_system_message(self):
        import datetime
        day = datetime.date(2026, 12, 5)
        self.assertTrue(date_hint(day).startswith("Heute ist Samstag, der 5. Dezember 2026. "))
        msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "x"}]
        p = prepare_request({"messages": msgs}, "daily", today=day)
        self.assertEqual(p.body["messages"][0]["content"], "S\n\n" + IDENTITY_HINT + "\n\n" + date_hint(day))
        self.assertEqual(msgs[0]["content"], "S", "Eingabe darf nicht verändert werden")
        again = prepare_request({"messages": msgs}, "daily", today=day)
        self.assertEqual(again.body["messages"], p.body["messages"], "gleicher Tag → gleicher Prompt (Cache)")

    def test_identity_hint_for_every_model(self):
        for target in ("daily", "coder", "vision"):
            p = prepare_request({"messages": [{"role": "user", "content": "Woher kommst du?"}]}, target)
            system = p.body["messages"][0]["content"]
            self.assertIn("lokal auf diesem Rechner", system, target)
            self.assertNotIn("Cloud-Dienst nutzt", system)

    def test_input_is_not_mutated(self):
        body = {"model": "qwen-auto", "messages": [{"role": "system", "content": "S"}], "tools": TOOLS}
        snapshot = json.dumps(body, sort_keys=True)
        prepare_request(body, "coder")
        self.assertEqual(json.dumps(body, sort_keys=True), snapshot)

    def test_system_hint_appended_once(self):
        msgs = with_system_hint(with_system_hint([{"role": "system", "content": "S"}], "H"), "H")
        self.assertEqual(msgs[0]["content"].count("H"), 1)


# ── Stream ending ─────────────────────────────────────────────
class TestClosingEvents(unittest.TestCase):
    def parse(self, raw: bytes):
        lines = [l for l in raw.decode().split("\n\n") if l]
        return lines[-1], [json.loads(l[5:]) for l in lines[:-1]]

    def test_closes_open_code_fence_and_ends_stream(self):
        done, events = self.parse(closing_events("```python\nprint(1)", "m", "NOTE"))
        self.assertEqual(done, "data: [DONE]")
        self.assertTrue(events[0]["choices"][0]["delta"]["content"].startswith("\n```"))
        self.assertEqual(events[-1]["choices"][0]["finish_reason"], "stop")

    def test_no_extra_fence_when_balanced(self):
        _, events = self.parse(closing_events("```a```", "m", "NOTE"))
        self.assertEqual(events[0]["choices"][0]["delta"]["content"], "NOTE")

    def test_content_delta(self):
        self.assertEqual(content_delta('data: {"choices":[{"delta":{"content":"hi"}}]}'), "hi")
        self.assertEqual(content_delta("data: [DONE]"), "")
        self.assertEqual(content_delta(": keepalive"), "")


# ── On-demand coder (simulated process) ────────────────────────
class FakeProc:
    def __init__(self):
        self.alive = True
        self.terminated = 0

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.terminated += 1
        self.alive = False

    def kill(self):
        self.alive = False

    def wait(self, timeout=None):
        return 0


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class TestRivals(unittest.TestCase):
    """Coder and Vision are never loaded together (Daily + both do not fit into 64GB)."""
    WAIT = 0.3      # limit for waiting on a busy rival; tests that must not reach it use a longer one

    def make(self, label, wait):
        procs = []

        def start():
            procs.append(FakeProc())
            self.both_loaded = self.both_loaded or all(m._proc and m._proc.alive for m in self.models if m.label != label)
            return procs[-1]
        m = CoderManager(start_process=start, is_up=lambda: bool(procs) and procs[-1].alive, idle_seconds=600,
                         clock=FakeClock(), start_timeout=5, poll_interval=0, label=label, event=label.lower(),
                         rival_wait=wait)
        return m, procs

    def setUp(self):
        self.pair()

    def pair(self, wait=WAIT):
        self.models, self.both_loaded = [], False
        (self.coder, self.cp), (self.vision, self.vp) = self.make("Coder", wait), self.make("Vision", wait)
        self.models = [self.coder, self.vision]
        make_rivals(self.coder, self.vision)

    def in_background(self, m):
        """A request for m in its own thread; returns (thread, results)."""
        results = []

        def request():
            m.begin()
            try:
                results.append(m.ensure_up())
            finally:
                m.end()
        t = threading.Thread(target=request, daemon=True)
        t.start()
        return t, results

    def test_idle_rival_is_stopped_before_start(self):
        self.coder.ensure_up()
        self.vision.ensure_up()
        self.assertFalse(self.cp[0].alive)
        self.assertTrue(self.vp[0].alive)
        self.coder.ensure_up()          # and back again
        self.assertFalse(self.vp[0].alive)
        self.assertEqual(len(self.cp), 2)
        self.assertFalse(self.both_loaded)

    def test_waits_for_the_running_request_of_the_rival(self):
        self.pair(wait=10)
        self.coder.begin()
        self.coder.ensure_up()
        t, results = self.in_background(self.vision)
        time.sleep(0.1)
        self.assertEqual((self.cp[0].alive, self.vp), (True, []), "Vision darf neben dem rechnenden Coder nicht starten")
        self.coder.end()
        t.join(5)
        self.assertEqual((results, self.cp[0].alive, len(self.vp)), ([True], False, 1))
        self.assertFalse(self.both_loaded)

    def test_waiting_is_limited_and_starts_nothing(self):
        self.coder.begin()
        self.coder.ensure_up()
        self.vision.begin()
        t0 = time.monotonic()
        with self.assertLogs("gateway.coder", "WARNING"):
            self.assertFalse(self.vision.ensure_up())
        self.assertLess(time.monotonic() - t0, 3)
        self.vision.end()
        self.assertEqual((self.cp[0].alive, self.vp), (True, []))
        self.coder.end()
        self.assertTrue(self.vision.ensure_up())        # and nothing stays blocked afterwards

    def test_loaded_model_keeps_serving_while_the_rival_waits(self):
        self.pair(wait=10)
        self.coder.begin()
        self.coder.ensure_up()
        t, results = self.in_background(self.vision)
        time.sleep(0.05)
        self.coder.begin()                               # second coder request while vision is waiting
        self.assertTrue(self.coder.ensure_up())
        self.coder.end()
        self.assertTrue(self.cp[0].alive)
        self.coder.end()
        t.join(5)
        self.assertEqual((results, len(self.cp)), ([True], 1))

    def test_overlapping_requests_never_load_both_and_never_deadlock(self):
        self.pair(wait=20)
        running = [self.in_background(m) for _ in range(15) for m in self.models]
        for t, _ in running:
            t.join(20)
        self.assertEqual([r for _, r in running], [[True]] * 30)
        self.assertFalse(self.both_loaded)

    def test_failed_start_releases_the_memory(self):
        def broken():
            raise FileNotFoundError("mlx_vlm.server")
        self.vision._start_process = broken
        self.vision.begin()
        with self.assertRaises(FileNotFoundError):
            self.vision.ensure_up()
        self.vision.end()
        self.assertTrue(self.coder.ensure_up())

    def test_external_rival_is_never_stopped_and_keeps_the_memory(self):
        ext = FakeProc()
        self.cp.append(ext)             # running, but not started by the gateway
        with self.assertLogs("gateway.coder", "WARNING"):
            self.assertFalse(self.vision.ensure_up())
        self.assertEqual((ext.alive, self.vp), (True, []))
        self.assertEqual(self.coder.state(), "läuft extern")
        ext.alive = False
        self.assertTrue(self.vision.ensure_up())        # nothing stays reserved

    def test_rival_that_does_not_end_keeps_the_memory(self):
        """Counts living processes, not _proc: that field alone looked free while the server was still running."""
        self.coder.ensure_up()
        stuck = self.cp[0]
        stuck.terminate = stuck.kill = lambda: None

        def wait(timeout=None):
            raise subprocess.TimeoutExpired("coder", timeout)
        stuck.wait = wait
        for _ in range(2):
            with self.assertLogs("gateway.coder", "ERROR"):
                self.assertFalse(self.vision.ensure_up())
            self.assertEqual((stuck.alive, self.vp), (True, []))
        self.assertEqual(self.coder.state(), "geladen (vom Gateway gestartet)")
        stuck.alive = False                              # ended after all
        self.assertTrue(self.vision.ensure_up())

    def test_model_on_its_way_down_is_not_offered(self):
        self.coder.ensure_up()
        self.coder._stopping = True                      # still answers, and the stop takes longer than the limit
        self.assertFalse(self.coder.ensure_up())
        self.assertFalse(self.coder.join())
        self.assertEqual(self.coder._active, 0)
        self.coder._stopping = False
        self.assertTrue(self.coder.join())
        self.assertEqual(self.coder._active, 1)


class TestCoderManager(unittest.TestCase):
    def make(self, idle=60):
        self.clock, self.procs, self.events = FakeClock(), [], []
        self.up = False

        def start():
            p = FakeProc()
            self.procs.append(p)
            self.up = True
            return p
        mgr = CoderManager(start_process=start, is_up=lambda: self.up and bool(self.procs) and self.procs[-1].alive,
                           idle_seconds=idle, on_event=lambda **e: self.events.append(e["event"]),
                           clock=self.clock, start_timeout=5, poll_interval=0)
        return mgr

    def test_starts_once_and_reports_state(self):
        m = self.make()
        self.assertTrue(m.ensure_up())
        self.assertTrue(m.ensure_up())
        self.assertEqual(len(self.procs), 1)
        self.assertEqual(m.state(), "geladen (vom Gateway gestartet)")
        self.assertEqual(self.events, ["coder_start"])

    def test_unloads_after_idle(self):
        m = self.make(idle=60)
        m.ensure_up()
        self.clock.t += 30
        self.assertFalse(m.maybe_unload())
        self.clock.t += 61
        self.assertTrue(m.maybe_unload())
        self.assertEqual(self.procs[0].terminated, 1)
        self.assertEqual(self.events, ["coder_start", "coder_stop"])

    def test_active_request_prevents_unload(self):
        m = self.make(idle=60)
        m.begin()
        m.ensure_up()
        self.clock.t += 600
        self.assertFalse(m.maybe_unload())
        m.end()
        self.clock.t += 61
        self.assertTrue(m.maybe_unload())

    def test_begin_resets_idle_timer(self):
        m = self.make(idle=60)
        m.ensure_up()
        self.clock.t += 59
        m.begin(); m.end()
        self.clock.t += 59
        self.assertFalse(m.maybe_unload())

    def test_external_coder_is_never_stopped(self):
        m = CoderManager(start_process=lambda: self.fail("darf nicht starten"), is_up=lambda: True,
                         idle_seconds=0, clock=FakeClock())
        self.assertTrue(m.ensure_up())
        self.assertEqual(m.state(), "läuft extern")
        self.assertFalse(m.maybe_unload())

    def test_failed_start_returns_false(self):
        dead = FakeProc(); dead.alive = False
        m = CoderManager(start_process=lambda: dead, is_up=lambda: False, idle_seconds=60,
                         start_timeout=5, poll_interval=0)
        with self.assertLogs("gateway.coder", "ERROR"):   # expected error: capture it instead of printing a red ❌
            self.assertFalse(m.ensure_up())

    def test_concurrent_ensure_up_starts_one_process(self):
        m = self.make()
        threads = [threading.Thread(target=m.ensure_up) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(len(self.procs), 1)

    def test_stop_terminates_owned_process(self):
        m = self.make()
        m.ensure_up()
        m.stop("test")
        self.assertEqual(self.procs[0].terminated, 1)


# ── Statistics ─────────────────────────────────────────────────
class TestStats(unittest.TestCase):
    def test_writes_jsonl_and_rotates(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.jsonl")
            w = StatsWriter(path, max_bytes=200)
            for i in range(20):
                w.write(event="request", i=i)
            self.assertTrue(os.path.exists(path + ".1"))
            with open(path) as f:
                rows = [json.loads(l) for l in f]
            self.assertEqual(rows[-1]["i"], 19)
            self.assertIn("ts", rows[-1])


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
        import io, time, types
        from gateway.server import Handler
        t0 = time.time()
        class Slow:                          # model stream: role → (0.1 s) thinking → (0.1 s) answer
            def __iter__(self_):
                yield self.sse({"role": "assistant"}); yield b"\n"
                time.sleep(0.1); yield self.sse({"reasoning": "Überlege"}); yield b"\n"
                time.sleep(0.1); yield self.sse({"content": "51"}); yield b"\n"
        fake = types.SimpleNamespace(wfile=io.BytesIO())
        timing = {"ttft_s": None, "answer_s": None}
        content, loop = Handler._relay_stream(fake, Slow(), "daily", "m", timing, t0)
        self.assertEqual(content, "51")
        self.assertGreaterEqual(timing["ttft_s"], 0.09)
        self.assertGreaterEqual(timing["answer_s"] - timing["ttft_s"], 0.09)
        self.assertIn(b"51", fake.wfile.getvalue())    # stream is passed through unchanged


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
        self.assertLess(g.wait_turn(), 0.2)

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
        self.assertLess(g.wait_turn(), 0.4)
        self.assertEqual(g.busy(), 1)
        g.leave(); g.leave()                          # nie negativ
        self.assertEqual(g.busy(), 0)


# ── Thinking budget and qwen-fast ──────────────────────────────
class FakeThinker:
    """Simulated Daily: thinks forever (reasoning every 20 ms), unless enable_thinking=false → answers at once."""
    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        fake = self
        self.bodies = []
        self.fail_direct = None      # (status, body): answer to requests without thinking

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(b'{"data": []}')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.bodies.append(body)
                if fake.fail_direct and (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
                    self.send_response(fake.fail_direct[0]); self.end_headers(); self.wfile.write(fake.fail_direct[1])
                    return
                self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
                ev = lambda d: ("data: " + json.dumps({"choices": [{"delta": d}]}) + "\n\n").encode()
                try:
                    if (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
                        system = body["messages"][0]["content"] if body["messages"][0]["role"] == "system" else ""
                        hard = "schwer" in body["messages"][-1]["content"]
                        if "[DENKEN]" in system and hard:            # triage: needs thinking
                            self.wfile.write(ev({"content": "[DEN"})); self.wfile.flush()
                            self.wfile.write(ev({"content": "KEN]"}) + b"data: [DONE]\n\n")
                            return
                        self.wfile.write(ev({"content": "Antwort"}) + b"data: [DONE]\n\n")
                        return
                    for i in range(200):
                        self.wfile.write(ev({"reasoning": f"Gedanke {i}. "})); self.wfile.flush()
                        time.sleep(0.02)
                except OSError:
                    pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


class TestThinkBudget(unittest.TestCase):
    def setUp(self):
        from gateway.server import App, GatewayServer
        self.fake = FakeThinker()
        self.tmp = tempfile.TemporaryDirectory()
        patches = [mock.patch.dict(config.TARGETS, {"daily": dataclasses.replace(config.DAILY, port=self.fake.port)}),
                   mock.patch.dict(os.environ, {"QWEN_THINK_BUDGET_S": "0.2", "QWEN_AUTO_TRIAGE": "0"})]
        for p in patches:
            p.start(); self.addCleanup(p.stop)
        self.stats = os.path.join(self.tmp.name, "s.jsonl")
        self.gateway = GatewayServer(("127.0.0.1", 0), App(stats=StatsWriter(self.stats, max_bytes=1_000_000)))
        threading.Thread(target=self.gateway.serve_forever, args=(0.02,), daemon=True).start()

    def tearDown(self):
        self.gateway.shutdown(); self.gateway.server_close(); self.fake.close(); self.tmp.cleanup()

    def chat(self, model, question="Eine Frage zum Nachdenken?", memory="off"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}/v1/chat/completions",
                                     json.dumps({"model": model, "stream": True, "messages": [
                                         {"role": "user", "content": question}]}).encode(),
                                     {"Content-Type": "application/json", "X-Qwen-Memory": memory})
        t0 = time.time()
        text = urllib.request.urlopen(req, timeout=10).read().decode()
        with open(self.stats) as f:
            return text, time.time() - t0, json.loads(f.readlines()[-1])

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
        with self.assertLogs("gateway.server", "ERROR"):
            text, took, row = self.chat("qwen-auto")
        self.assertIn("Gedanke 0", text)
        self.assertIn("HTTP 500", text)                          # visible for the user, as a normal message …
        self.assertNotIn("out of memory", text)                  # … not the raw JSON in the middle of the stream
        self.assertTrue(text.endswith("data: [DONE]\n\n"))
        self.assertIn("HTTP 500", row["error"])
        self.assertFalse(row["memory_saved"])

    def test_failed_second_request_is_not_remembered(self):
        saved = []

        class Memory:
            enrich = staticmethod(lambda msgs, wing: (msgs, 0))
            remember = staticmethod(lambda *a: saved.append(a) or True)
        self.gateway.app.memory = Memory()
        self.fake.fail_direct = (500, b"{}")
        with self.assertLogs("gateway.server", "ERROR"):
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
        with mock.patch.dict(config.TARGETS, dead), self.assertLogs("gateway.server", "ERROR"):
            text, took, row = self.chat("qwen-coder")
            self.assertEqual((row["target"], app.coder._active), ("daily", 0))
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.chat("qwen-vision", img_msg()["content"])
            ctx.exception.close()
        self.assertEqual((ctx.exception.code, app.vision._active), (503, 0))

    def test_coder_that_may_not_be_used_gets_no_request(self):
        """It still answers while it is being unloaded; the request would break off in the middle."""
        app = self.gateway.app
        app.coder = CoderManager(start_process=lambda: self.fail("already up"), is_up=lambda: True, idle_seconds=60, rival_wait=0.1)
        app.coder._stopping = True
        with mock.patch.dict(config.TARGETS, {"coder": dataclasses.replace(config.CODER, port=self.fake.port)}):
            with self.assertLogs("gateway.server", "WARNING"):
                self.assertEqual(self.chat("qwen-coder")[2]["target"], "daily")

    def test_fallback_to_coder_holds_the_coder(self):
        """Daily is down and Coder answers: Vision must not push it out in the middle of that answer."""
        app = self.gateway.app
        app.coder = CoderManager(start_process=lambda: self.fail("already up"), is_up=lambda: True, idle_seconds=60)
        ports = {"daily": dataclasses.replace(config.DAILY, port=1), "coder": dataclasses.replace(config.CODER, port=self.fake.port)}
        with mock.patch.dict(config.TARGETS, ports), self.assertLogs("gateway.server", "WARNING"):
            seen, done = [], threading.Event()

            def watch():
                while not done.is_set():
                    seen.append(app.coder._active)
                    time.sleep(0.01)
            t = threading.Thread(target=watch)
            t.start()
            _, _, row = self.chat("qwen-daily")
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
        self.assertNotIn("chat_template_kwargs", {k: v for k, v in second.items() if k != "chat_template_kwargs"})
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
        listed = json.load(urllib.request.urlopen(f"http://127.0.0.1:{self.gateway.server_address[1]}/v1/models"))
        self.assertEqual([m["id"] for m in listed["data"]], ["qwen-auto", "qwen-coder", "qwen-fast"])


class TestKeyRing(unittest.TestCase):
    """Several valid keys from a file that is re-read on change: rotation without restart or downtime."""
    def setUp(self):
        from gateway.auth import KeyRing
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "api-key")
        self.ring = KeyRing(self.path)

    def tearDown(self):
        self.dir.cleanup()

    def write(self, text):
        with open(self.path, "w") as f:
            f.write(text)
        os.utime(self.path, ns=(time.time_ns(), time.time_ns() + 1))   # make sure the change is seen

    def test_no_file_means_no_key_required(self):
        self.assertFalse(self.ring.required)

    def test_first_line_current_all_lines_valid(self):
        from gateway.auth import parse_keys
        self.assertEqual(parse_keys("# Kommentar\n neu \n\nalt\n"), ("neu", "alt"))
        self.write("neu\nalt\n")
        self.assertTrue(self.ring.valid("neu") and self.ring.valid("alt"))
        self.assertFalse(self.ring.valid("anders") or self.ring.valid(""))

    def test_change_is_picked_up_without_restart(self):
        self.write("alt\n")
        self.assertTrue(self.ring.valid("alt"))
        with self.assertLogs("gateway.auth", "INFO"):
            self.write("neu\n")
            self.assertTrue(self.ring.valid("neu"))
        self.assertFalse(self.ring.valid("alt"))

    def test_unreadable_file_never_opens_the_gateway(self):
        from unittest import mock
        self.write("geheim\n")
        for name in ("os.stat", "builtins.open"):
            for error in (PermissionError("nein"), OSError("I/O")):
                self.ring.__init__(self.path)                      # nothing loaded yet
                with self.subTest(name, error=error), self.assertLogs("gateway.auth", "WARNING"):
                    with mock.patch(name, side_effect=error):
                        self.assertTrue(self.ring.required)
                        self.assertFalse(self.ring.valid("geheim") or self.ring.valid(""))
                    self.assertTrue(self.ring.valid("geheim"))     # readable again: works without a restart
                    self.write("neu\n")
                    with mock.patch(name, side_effect=error):
                        self.assertTrue(self.ring.required and self.ring.valid("geheim"))
                self.write("geheim\n")
        os.remove(self.path)
        self.assertFalse(self.ring.required)                       # deleted on purpose

    def test_static_keys_ignore_the_file(self):
        from gateway.auth import KeyRing
        self.write("aus-datei\n")
        ring = KeyRing(self.path, static=("fest",))
        self.assertEqual(ring.keys(), ("fest",))

    def test_current_key_for_clients_is_the_first_line(self):
        from unittest import mock
        self.write("neu\nalt\n")
        with mock.patch.dict(os.environ, {"QWEN_GATEWAY_KEY_FILE": self.path}):
            os.environ.pop("QWEN_GATEWAY_KEY", None)
            with mock.patch.object(config, "GATEWAY_KEY_FILE", self.path):
                self.assertEqual(config.gateway_key(), "neu")
                self.assertEqual(config.auth_headers(), {"Authorization": "Bearer neu"})


class TestGatewayKey(unittest.TestCase):
    """With a key configured, nothing but /health works without it (user headers are only trusted then)."""
    KEY = "geheim-123"

    def setUp(self):
        from gateway.auth import KeyRing
        from gateway.server import App, GatewayServer
        self.tmp = tempfile.TemporaryDirectory()
        stats = StatsWriter(os.path.join(self.tmp.name, "s.jsonl"), max_bytes=1_000_000)
        self.gateway = GatewayServer(("127.0.0.1", 0), App(stats=stats, keys=KeyRing(static=(self.KEY,))))
        threading.Thread(target=self.gateway.serve_forever, args=(0.02,), daemon=True).start()

    def tearDown(self):
        self.gateway.shutdown(); self.gateway.server_close(); self.tmp.cleanup()

    def status(self, path, auth=None, post=False):
        import urllib.error
        import urllib.request
        headers = {"Content-Type": "application/json", **({"Authorization": auth} if auth else {})}
        req = urllib.request.Request(f"http://127.0.0.1:{self.gateway.server_address[1]}{path}",
                                     b"{}" if post else None, headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as e:
            return e.code

    def test_requests_without_valid_key_are_refused(self):
        with self.assertLogs("gateway", "WARNING"):
            self.assertEqual(self.status("/v1/chat/completions", post=True), 401)
            self.assertEqual(self.status("/v1/chat/completions", "Bearer falsch", post=True), 401)
            self.assertEqual(self.status("/layout-parsing", "Bearer", post=True), 401)
            self.assertEqual(self.status("/v1/models"), 401)

    def test_valid_key_passes(self):
        self.assertEqual(self.status("/v1/models", f"Bearer {self.KEY}"), 200)
        self.assertEqual(self.status("/v1/unbekannt", f"Bearer {self.KEY}", post=True), 404)   # past the check
        self.assertEqual(self.status("/v1/unbekannt", f"token {self.KEY}", post=True), 404)    # Open WebUI OCR

    def test_health_stays_open(self):
        self.assertEqual(self.status("/health"), 200)

    def test_auth_headers_follow_config(self):
        from unittest import mock
        with mock.patch.dict(os.environ, {"QWEN_GATEWAY_KEY": " k1 "}):
            self.assertEqual(config.auth_headers(), {"Authorization": "Bearer k1"})
        with mock.patch.dict(os.environ, {"QWEN_GATEWAY_KEY": "", "QWEN_GATEWAY_KEY_FILE": "/nicht/da"}):
            self.assertEqual(config.auth_headers(), {})


# ── Memory (MemPalace) ─────────────────────────────────────────
class FakePalace:
    """Minimal MemPalace stand-in: POST /mcp (tools/call) and GET /healthz, records all calls."""
    def __init__(self, results=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        palace = self
        self.calls, self.results = [], results or []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200 if self.path == "/healthz" else 404)
                self.end_headers()

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name, args = req["params"]["name"], req["params"]["arguments"]
                palace.calls.append((name, args))
                payload = {"results": palace.results} if name == "mempalace_search" else {"success": True}
                body = json.dumps({"jsonrpc": "2.0", "id": req["id"],
                                   "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def hit(text, distance=0.3):
    return {"text": text, "distance": distance, "filed_at": "2026-12-01T10:00:00+00:00"}


class TestMemory(unittest.TestCase):
    def setUp(self):
        self.palace = FakePalace()
        self.mem = MemoryClient(self.palace.url)

    def tearDown(self):
        self.palace.close()

    def test_recall_searches_last_user_message_in_chat_wing(self):
        self.palace.results = [hit("Nutzer: Was esse ich gern?\n\nAssistent: Linsensuppe.")]
        msgs = [{"role": "user", "content": "alt"}, {"role": "assistant", "content": "x"},
                {"role": "user", "content": "Welche Suppe mag ich?"}]
        hits = self.mem.recall(msgs)
        self.assertEqual(len(hits), 1)
        name, args = self.palace.calls[0]
        self.assertEqual(name, "mempalace_search")
        self.assertEqual(args["query"], "Welche Suppe mag ich?")
        self.assertEqual(args["wing"], WING)
        self.assertEqual(args["max_distance"], MAX_DISTANCE)

    def test_recall_drops_far_hits_and_hits_from_current_chat(self):
        self.palace.results = [hit("Nutzer: Frage A ist hier\n\nAssistent: a"),        # already in the history
                               hit("Nutzer: weit weg\n\nAssistent: b", distance=0.9),  # zu weit
                               hit("Nutzer: passend\n\nAssistent: c")]
        msgs = [{"role": "user", "content": "Frage A ist hier"}, {"role": "assistant", "content": "a"},
                {"role": "user", "content": "und weiter?"}]
        self.assertEqual([h.text for h in self.mem.recall(msgs)], ["Nutzer: passend\n\nAssistent: c"])

    def test_background_tasks_are_neither_searched_nor_saved(self):
        msgs = [{"role": "user", "content": "### Task:\nGenerate a concise title for the chat."}]
        self.assertTrue(is_background_task(msgs))
        self.assertEqual(self.mem.recall(msgs), [])
        self.assertFalse(self.mem.remember(msgs, "Titel", "daily"))
        self.assertEqual(self.palace.calls, [])

    def test_remember_files_exchange_verbatim(self):
        msgs = [{"role": "user", "content": "Mein Lieblingsessen ist Linsensuppe."}]
        self.assertTrue(self.mem.remember(msgs, "Notiert!", "daily"))
        self.mem.flush()
        name, args = self.palace.calls[0]
        self.assertEqual(name, "mempalace_add_drawer")
        self.assertEqual((args["wing"], args["room"]), (WING, "daily"))
        self.assertEqual(args["content"], "Nutzer: Mein Lieblingsessen ist Linsensuppe.\n\nAssistent: Notiert!")

    def test_trivial_messages_and_empty_answers_are_not_saved(self):
        self.assertFalse(self.mem.remember([{"role": "user", "content": "danke"}], "Gern!", "daily"))
        self.assertFalse(self.mem.remember([{"role": "user", "content": "Eine längere echte Frage?"}], " ", "daily"))

    def test_palace_down_means_no_memories_fast(self):
        self.palace.close()
        t0 = time.time()
        with self.assertLogs("gateway.memory", "WARNING"):
            self.assertEqual(self.mem.recall([{"role": "user", "content": "Hallo zusammen"}]), [])
        self.assertLess(time.time() - t0, 3)
        self.assertFalse(self.mem.healthy())

    def test_off_header_disables_memory(self):
        self.assertTrue(memory_wanted({}))
        self.assertFalse(memory_wanted({OFF_HEADER: "off"}))
        self.assertFalse(memory_wanted({OFF_HEADER: " OFF "}))

    def test_with_memories_prepends_block_to_user_message(self):
        msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "q"}]
        block = format_block([Memory("Nutzer: a\n\nAssistent: b", 0.2, "2026-12-01T10:00")])
        out = with_memories(msgs, {1: block})
        self.assertEqual(out[0], {"role": "system", "content": "S"}, "System-Nachricht bleibt unangetastet")
        self.assertTrue(out[1]["content"].startswith(MEMORY_HEADER))
        self.assertIn("(2026-12-01) Nutzer: a", out[1]["content"])
        self.assertTrue(out[1]["content"].endswith(MEMORY_FOOTER + "\n\nq"))
        self.assertEqual(msgs[1]["content"], "q", "Eingabe darf nicht verändert werden")
        self.assertIs(with_memories(msgs, {}), msgs)
        self.assertIs(with_memories(msgs, {1: ""}), msgs)
        parts = with_memories([img_msg()], {0: block})[0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": block})


class TestMemoryPerUser(unittest.TestCase):
    """Memories of one Open WebUI user must never reach another (several people share the box)."""
    OWNER, OTHER = "8e922b82-aaaa", "1f00c0de-bbbb"

    def setUp(self):
        self.palace = FakePalace()
        self.dir = tempfile.TemporaryDirectory()
        self.mem = MemoryClient(self.palace.url, blocks=BlockStore(os.path.join(self.dir.name, "b.json")))

    def tearDown(self):
        self.palace.close()
        self.dir.cleanup()

    def test_wing_per_user(self):
        self.assertEqual(memory_wing({}, self.OWNER), WING)                        # ai-chat, scripts
        self.assertEqual(memory_wing({USER_HEADER: self.OWNER}, self.OWNER), WING)  # old memories stay
        self.assertEqual(memory_wing({USER_HEADER: self.OTHER}, self.OWNER), "chats-" + self.OTHER)
        self.assertEqual(memory_wing({USER_HEADER: self.OTHER}, ""), "chats-" + self.OTHER)
        self.assertIsNone(memory_wing({USER_HEADER: self.OTHER, OFF_HEADER: "off"}, self.OWNER))

    def test_require_user_means_no_memory_without_user(self):
        self.assertIsNone(memory_wing({}, self.OWNER, require_user=True))
        self.assertEqual(memory_wing({USER_HEADER: self.OTHER}, "", require_user=True), "chats-" + self.OTHER)

    def test_user_id_is_sanitized(self):
        self.assertEqual(memory_wing({USER_HEADER: "../chats x;"}, ""), "chats-chatsx")
        self.assertEqual(memory_wing({USER_HEADER: "-- __ --"}, ""), WING)   # nothing usable left = no user

    def test_search_and_filing_use_the_users_wing(self):
        wing = "chats-" + self.OTHER
        self.mem.recall([{"role": "user", "content": "Welche Suppe mag ich?"}], wing)
        self.assertTrue(self.mem.remember([{"role": "user", "content": "Ich mag Linsensuppe sehr."}], "Ok", "daily", wing))
        self.mem.flush()
        self.assertEqual([a["wing"] for _, a in self.palace.calls], [wing, wing])

    def test_same_question_does_not_share_stored_block(self):
        msgs = [{"role": "user", "content": "Was habe ich letzte Woche erzählt?"}]
        self.palace.results = [hit("Nutzer: Projekt Müller\n\nAssistent: notiert")]
        out_a, _ = self.mem.enrich(msgs, "chats-a")
        self.palace.results = []
        out_b, _ = self.mem.enrich(msgs, "chats-b")
        self.assertIn("Müller", out_a[0]["content"])
        self.assertEqual(out_b, msgs, "Nutzer B darf den gespeicherten Block von A nicht bekommen")

    def test_owner_keeps_old_block_keys(self):
        import hashlib
        self.assertEqual(block_key(" Frage "), hashlib.sha256(b"Frage").hexdigest())
        self.assertNotEqual(block_key("Frage", "chats-x"), block_key("Frage"))


class TestMemoryBlocks(unittest.TestCase):
    """Memory blocks must come back byte-identical in later turns — otherwise mlx_lm reads the whole prompt again."""
    def setUp(self):
        self.palace = FakePalace()
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "sub", "blocks.json")
        self.mem = MemoryClient(self.palace.url, blocks=BlockStore(self.path))

    def tearDown(self):
        self.palace.close()
        self.dir.cleanup()

    def searches(self):
        return sum(1 for name, _ in self.palace.calls if name == "mempalace_search")

    def test_earlier_block_is_resent_identically(self):
        self.palace.results = [hit("Nutzer: Was esse ich gern?\n\nAssistent: Linsensuppe.")]
        turn1 = [{"role": "system", "content": "S"}, {"role": "user", "content": "Welche Suppe mag ich?"}]
        out1, n1 = self.mem.enrich(turn1)
        self.assertEqual(n1, 1)
        self.palace.results = [hit("Nutzer: Wo wohne ich?\n\nAssistent: In Köln.")]
        turn2 = turn1 + [{"role": "assistant", "content": "Linsensuppe."}, {"role": "user", "content": "Und wo wohne ich?"}]
        out2, n2 = self.mem.enrich(turn2)
        self.assertEqual(n2, 1)
        self.assertEqual(out2[:2], out1, "Prompt von Runde 1 muss unverändert der Anfang von Runde 2 sein")
        self.assertIn("Köln", out2[3]["content"])

    def test_regenerate_reuses_block_without_search(self):
        self.palace.results = [hit("Nutzer: x y z\n\nAssistent: a")]
        msgs = [{"role": "user", "content": "Eine Frage"}]
        out1, _ = self.mem.enrich(msgs)
        self.palace.results = [hit("Nutzer: ganz anders\n\nAssistent: b")]
        out2, n = self.mem.enrich(msgs)
        self.assertEqual((out1, n, self.searches()), (out2, 0, 1))

    def test_nothing_found_stays_nothing(self):
        msgs = [{"role": "user", "content": "Erste Frage"}]
        self.assertEqual(self.mem.enrich(msgs), (msgs, 0))
        self.palace.results = [hit("Nutzer: spät\n\nAssistent: c")]
        later = msgs + [{"role": "assistant", "content": "a"}, {"role": "user", "content": "Zweite"}]
        out, _ = self.mem.enrich(later)
        self.assertEqual(out[0], msgs[0], "erste Frage bekommt nachträglich keinen Block")

    def test_hits_already_shown_are_not_repeated(self):
        same = hit("Nutzer: Lieblingsfarbe?\n\nAssistent: Blau.")
        self.palace.results = [same]
        msgs = [{"role": "user", "content": "Farbe?"}]
        self.mem.enrich(msgs)
        later = msgs + [{"role": "assistant", "content": "Blau"}, {"role": "user", "content": "Welche Farbe noch mal?"}]
        out, n = self.mem.enrich(later)
        self.assertEqual(n, 0)
        self.assertEqual(out[2]["content"], "Welche Farbe noch mal?")

    def test_chat_budget_limits_blocks(self):
        msgs = []
        for i in range(12):
            self.palace.results = [hit(f"Nutzer: Frage {i}-{j}\n\nAssistent: " + "x" * 800) for j in range(3)]
            msgs = msgs + [{"role": "user", "content": f"Frage Nummer {i}"}]
            out, _ = self.mem.enrich(msgs)
            msgs = msgs + [{"role": "assistant", "content": "ok"}]
        pairs = zip(out, msgs[:len(out)], strict=True)
        total = sum(len(m["content"]) - len(o["content"]) for m, o in pairs if m["role"] == "user")
        self.assertGreater(total, MAX_CHAT_MEMORY_CHARS // 2, "Budget wurde gar nicht ausgeschöpft")
        self.assertLessEqual(total, MAX_CHAT_MEMORY_CHARS + 2 * 12)

    def test_blocks_survive_restart(self):
        self.palace.results = [hit("Nutzer: q1 q2\n\nAssistent: a")]
        msgs = [{"role": "user", "content": "Frage vor dem Neustart"}]
        out1, _ = self.mem.enrich(msgs)
        restarted = MemoryClient(self.palace.url, blocks=BlockStore(self.path))
        self.palace.results = []
        self.assertEqual(restarted.enrich(msgs)[0], out1)

    def test_failed_search_is_not_stored(self):
        self.palace.close()
        msgs = [{"role": "user", "content": "Frage bei Ausfall"}]
        with self.assertLogs("gateway.memory", "WARNING"):
            self.assertEqual(self.mem.enrich(msgs), (msgs, 0))
        self.assertIsNone(self.mem.blocks.get("Frage bei Ausfall"))

    def test_background_tasks_untouched(self):
        msgs = [{"role": "user", "content": "### Task:\nGenerate a title"}]
        self.assertEqual(self.mem.enrich(msgs), (msgs, 0))
        self.assertEqual(self.palace.calls, [])

    def test_store_expires_and_bounds(self):
        store = BlockStore(None, max_entries=2, ttl_s=0.05)
        for k in ("a", "b", "c"):
            store.put(k, k.upper())
        self.assertIsNone(store.get("a"))
        self.assertEqual(store.get("c"), "C")
        time.sleep(0.06)
        self.assertIsNone(store.get("c"))


# ── Configuration ──────────────────────────────────────────────

# ── Images → vision ───────────────────────────────────────────
def img_msg(text="Was steht hier?"):
    return {"role": "user", "content": [{"type": "text", "text": text},
                                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}


class TestVision(unittest.TestCase):
    def test_image_goes_to_vision(self):
        self.assertEqual(choose_target({"model": "qwen-auto", "messages": [img_msg()]}), ("vision", "bild"))

    def test_image_beats_forced_text_models(self):
        for model in ("qwen-daily", "qwen-coder", config.DAILY.hf_id):
            self.assertEqual(choose_target({"model": model, "messages": [img_msg()]})[0], "vision", model)

    def test_followup_after_image_stays_on_vision(self):
        msgs = [img_msg(), {"role": "assistant", "content": "Ein Einkaufszettel."},
                {"role": "user", "content": "Und was steht in der letzten Zeile?"}]
        self.assertEqual(choose_target({"model": "qwen-auto", "messages": msgs})[0], "vision")

    def test_research_followup_after_image_goes_to_daily(self):   # 2026-12-08: vision has no web search
        for q in ("Mach kurz eine Recherche in Internet und setze es in Kontext", "Such mal online nach dem Cartoon",
                  "Kannst du das nachschlagen?", "Please look it up"):
            msgs = [img_msg(), {"role": "assistant", "content": "Ein Cartoon."}, {"role": "user", "content": q}]
            self.assertEqual(choose_target({"model": "qwen-auto", "messages": msgs}), ("daily", "recherche"), q)

    def test_tool_loop_after_image_stays_on_daily(self):
        msgs = [img_msg(), {"role": "assistant", "content": "Ein Cartoon."}, {"role": "user", "content": "Und woher?"},
                {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "search_web"}}]},
                {"role": "tool", "content": "Ergebnisse"}]
        self.assertEqual(choose_target({"model": "qwen-auto", "messages": msgs})[0], "daily")

    def test_research_words_with_new_image_stay_on_vision(self):
        msgs = [img_msg("Recherchiere, woher dieses Bild stammt")]
        self.assertEqual(choose_target({"model": "qwen-auto", "messages": msgs})[0], "vision")

    def test_image_questions_are_not_research(self):
        for q in ("Was steht unten rechts?", "Wer ist die Figur links?", "Übersetze den Text"):
            msgs = [img_msg(), {"role": "assistant", "content": "Ein Cartoon."}, {"role": "user", "content": q}]
            self.assertEqual(choose_target({"model": "qwen-auto", "messages": msgs})[0], "vision", q)

    def test_text_models_get_no_images(self):
        body = {"model": "qwen-auto", "messages": [img_msg("Was ist das?"), {"role": "user", "content": "Recherchiere"}],
                "tools": [{"function": {"name": "search_web"}}]}
        for target in ("daily", "coder"):
            out = prepare_request(body, target, coder_tools=True)
            self.assertFalse(has_images(out.body["messages"]), target)
            first = [m for m in out.body["messages"] if m["role"] == "user"][0]["content"]
            self.assertIn("Was ist das?", first)
            self.assertIn("Bild", first)
            self.assertEqual(out.body["tools"], body["tools"], target)
        self.assertTrue(has_images(body["messages"]))   # original unchanged

    def test_text_only_unchanged(self):
        self.assertFalse(has_images([{"role": "user", "content": "Hallo"}]))
        self.assertEqual(choose_target({"model": "qwen-auto", "messages": [{"role": "user", "content": "Hallo"}]})[0],
                         "daily")

    def test_daily_hf_id_still_means_daily(self):   # vision has the same HF ID
        self.assertEqual(FORCED[config.DAILY.hf_id], "daily")
        self.assertEqual(FORCED["qwen-vision"], "vision")

    def test_vision_request_has_no_tools(self):
        body = {"model": "qwen-auto", "messages": [img_msg()], "tools": [{"function": {"name": "search_web"}}],
                "tool_choice": "auto"}
        out = prepare_request(body, "vision")
        self.assertNotIn("tools", out.body)
        self.assertNotIn("tool_choice", out.body)
        self.assertEqual(out.tools_stripped, 1)
        self.assertEqual(out.body["model"], config.VISION.hf_id)

    def test_vision_cmd_uses_mlx_vlm(self):
        cmd = config.server_cmd(config.VISION)
        self.assertEqual(cmd[0], config.MLX_VLM_SERVER)
        self.assertEqual(cmd[cmd.index("--port") + 1], "8084")
        self.assertEqual(cmd[cmd.index("--host") + 1], "127.0.0.1")

    def test_build_app_wires_coder_and_vision(self):
        from gateway import server
        with tempfile.TemporaryDirectory() as d:
            saved = config.STATS_FILE
            config.STATS_FILE = os.path.join(d, "stats.jsonl")
            os.environ["QWEN_MEMORY"] = "0"
            try:
                app = server.build_app()
            finally:
                config.STATS_FILE = saved
                os.environ.pop("QWEN_MEMORY")
        self.assertEqual((app.coder.label, app.vision.label), ("Coder", "Vision"))
        self.assertEqual((app.coder.rivals, app.vision.rivals), ([app.vision], [app.coder]))
        self.assertIs(app.manager("vision"), app.vision)
        self.assertIsNone(app.manager("daily"))

    def test_manager_events_are_named(self):
        events = []
        class P:
            def poll(self): return None
            def terminate(self): pass
            def kill(self): pass
            def wait(self, timeout=None): return 0
        m = CoderManager(start_process=P, is_up=lambda: bool(events), idle_seconds=0,
                         on_event=lambda **e: events.append(e["event"]), label="Vision", event="vision")
        m.ensure_up()
        m.stop("Test")
        self.assertEqual(events, ["vision_start", "vision_stop"])



# ── Text recognition for Open WebUI (/layout-parsing) ──────────
class TestPdfText(unittest.TestCase):
    """Broken text layers (fonts without a Unicode mapping) must count as scans — runs in the mlx-vlm venv."""
    def test_broken_text_layer_is_not_text(self):
        import subprocess
        from gateway.ocr import VLM_PYTHON
        if not os.path.exists(VLM_PYTHON):
            self.skipTest("mlx-vlm-venv fehlt")
        code = ("import sys; sys.path.insert(0, 'gateway'); from pdf_pages import usable_text as u; "
                "print(u('Mietvertrag zwischen Herrn Max Mustermann und Frau Erika Beispiel, Miete 850 Euro.'), "
                "u(''.join(chr(i % 30 + 1) for i in range(300))), u('kurz'))")
        out = subprocess.run([VLM_PYTHON, "-c", code], capture_output=True, text=True,
                             cwd=os.path.dirname(os.path.abspath(__file__))).stdout.split()
        self.assertEqual(out, ["True", "False", "False"])

    def test_markdown_fence_is_removed(self):
        from gateway.ocr import strip_fence
        self.assertEqual(strip_fence("```markdown\n# Titel\nText\n```"), "# Titel\nText")
        self.assertEqual(strip_fence("# Titel ohne Block"), "# Titel ohne Block")


class TestWatchdog(unittest.TestCase):
    def test_dead_reply_detection(self):
        from gateway.watchdog import is_dead_reply
        self.assertTrue(is_dead_reply(404, b'{"error": "generation thread died"}'))
        self.assertFalse(is_dead_reply(200, b'generation thread died'))
        self.assertFalse(is_dead_reply(500, b'{"error": "other"}'))

    def test_restart_is_rate_limited(self):
        from gateway.watchdog import DailyWatchdog
        kills = []
        w = DailyWatchdog(1, kill=lambda: kills.append(1), min_gap_s=60)
        self.assertTrue(w.report_dead())
        self.assertFalse(w.report_dead())
        self.assertEqual(len(kills), 1)

    def test_gateway_answers_friendly_and_restarts(self):
        import http.server, urllib.request, urllib.error
        import dataclasses
        from gateway.server import App, GatewayServer
        from gateway.watchdog import DailyWatchdog

        class Dead(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = b'{"error": "generation thread died"}'
                self.send_response(404); self.send_header("Content-Length", str(len(body))); self.end_headers()
                self.wfile.write(body)
            def do_GET(self):   # /v1/models answers normally — just like the real hung Daily
                body = b'{"data": []}'
                self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
                self.wfile.write(body)
            def log_message(self, *a): pass
        up = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Dead)
        threading.Thread(target=up.serve_forever, daemon=True).start()
        kills = []
        stats = os.path.join(tempfile.mkdtemp(), "s.jsonl")
        app = App(stats=StatsWriter(stats, max_bytes=1_000_000), watchdog=DailyWatchdog(0, kill=lambda: kills.append(1)))
        gateway = GatewayServer(("127.0.0.1", 0), app)
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        old = config.TARGETS["daily"]
        config.TARGETS["daily"] = dataclasses.replace(old, port=up.server_address[1])
        os.environ["QWEN_AUTO_TRIAGE"] = "0"
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{gateway.server_address[1]}/v1/chat/completions",
                                         json.dumps({"model": "qwen-daily", "messages": [{"role": "user", "content": "hi"}]}).encode(),
                                         {"Content-Type": "application/json", "X-Qwen-Memory": "off"})
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=10)
            self.assertEqual(ctx.exception.code, 503)
            self.assertIn("neu gestartet", ctx.exception.read().decode())
            self.assertEqual(kills, [1])
        finally:
            config.TARGETS["daily"] = old
            os.environ.pop("QWEN_AUTO_TRIAGE", None)
            gateway.shutdown(); up.shutdown()


class TestOCR(unittest.TestCase):
    def run_ocr(self, payload, pages=None, vision_ok=True):
        import base64
        from gateway.ocr import layout_parsing
        self.calls = []
        def read(img, mime):
            self.calls.append(mime)
            return f"OCR {base64.b64decode(img)[:4]!r}"
        return layout_parsing(payload, ensure_vision=lambda: vision_ok,
                              split_pdf=lambda data: pages, read_image=read)

    def test_text_pages_skip_the_model(self):
        import base64
        pages = [{"page": 1, "text": "Mietvertrag"}, {"page": 2, "image": base64.b64encode(b"\x89PNGx").decode()}]
        answer, info = self.run_ocr({"file": base64.b64encode(b"%PDF").decode(), "fileType": 0}, pages)
        texts = [r["markdown"]["text"] for r in answer["result"]["layoutParsingResults"]]
        self.assertEqual(texts[0], "Mietvertrag")
        self.assertTrue(texts[1].startswith("OCR"))
        self.assertEqual(info, {"pages": 2, "ocr_pages": 1})

    def test_image_upload_is_one_page_with_mime(self):
        import base64
        answer, info = self.run_ocr({"file": base64.b64encode(b"\xff\xd8jpegdata").decode(), "fileType": 1})
        self.assertEqual(self.calls, ["image/jpeg"])
        self.assertEqual(info["ocr_pages"], 1)

    def test_vision_down_raises(self):
        import base64
        pages = [{"page": 1, "image": "AAAA"}]
        with self.assertRaises(RuntimeError):
            self.run_ocr({"file": base64.b64encode(b"%PDF").decode(), "fileType": 0}, pages, vision_ok=False)

    def test_parallel_pages_keep_order(self):
        import base64, time
        from gateway.ocr import layout_parsing
        pages = [{"page": i, "image": str(i)} if i % 2 else {"page": i, "text": f"T{i}"} for i in range(1, 9)]
        def slow_read(img, mime):          # later pages finish earlier
            time.sleep(0.02 * (9 - int(img)))
            return f"S{img}"
        t0 = time.time()
        answer, info = layout_parsing({"file": base64.b64encode(b"%PDF").decode()}, lambda: True,
                                      split_pdf=lambda d: pages, read_image=slow_read)
        texts = [r["markdown"]["text"] for r in answer["result"]["layoutParsingResults"]]
        self.assertEqual(texts, ["S1", "T2", "S3", "T4", "S5", "T6", "S7", "T8"])
        self.assertEqual(info, {"pages": 8, "ocr_pages": 4})
        self.assertLess(time.time() - t0, 0.3)   # sequentially it would be 0.32 s

    def test_empty_file_rejected(self):
        with self.assertRaises(ValueError):
            self.run_ocr({"file": "", "fileType": 0})


class TestConfig(unittest.TestCase):
    def test_server_cmd_is_local_and_complete(self):
        cmd = config.server_cmd(config.CODER)
        self.assertIn(config.CODER.hf_id, cmd)
        self.assertEqual(cmd[cmd.index("--host") + 1], "127.0.0.1")
        self.assertEqual(cmd[cmd.index("--max-tokens") + 1], str(config.CODER.max_tokens))

    def test_gateway_not_bound_to_all_interfaces(self):
        self.assertNotIn("0.0.0.0", config.GATEWAY_BIND_HOSTS)

    def test_cli_prints_daily_command(self):
        out = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "gateway", "config.py"),
                              "cmd", "daily"], capture_output=True, text=True, check=True).stdout
        self.assertIn(config.DAILY.hf_id, out)


# ── Live tests against the running stack ───────────────────────
def chat(model, text, stream=True, extra=None, timeout=300):
    body = {"model": model, "stream": stream, "max_tokens": 400,
            "messages": [{"role": "user", "content": text}], **(extra or {})}
    req = urllib.request.Request(f"{GATEWAY}/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", OFF_HEADER: "off",  # not into memory
                                          **config.auth_headers()})
    r = urllib.request.urlopen(req, timeout=timeout)
    route_hdr = r.headers.get("X-Qwen-Route")
    if r.headers.get(OFF_HEADER) != "off":   # an old gateway ignores the header → test questions end up in memory
        raise AssertionError("Gateway legt Testanfragen im Gedächtnis ab — läuft noch alter Code? ai-qwen-mlx neu starten")
    if not stream:
        m = json.load(r)["choices"][0]
        return route_hdr, m["message"].get("content") or "", m.get("finish_reason"), True
    content, finish, done = "", None, False
    for raw in r:
        line = raw.decode().strip()
        if line == "data: [DONE]":
            done = True
        elif line.startswith("data:"):
            d = json.loads(line[5:])
            if d.get("choices"):
                ch = d["choices"][0]
                content += ch.get("delta", {}).get("content") or ""
                finish = ch.get("finish_reason") or finish
    return route_hdr, content, finish, done


@unittest.skipUnless(LIVE, "nur mit --live (braucht laufendes ai-qwen-mlx)")
class TestLive(unittest.TestCase):
    def test_models_list(self):
        req = urllib.request.Request(f"{GATEWAY}/models", headers=config.auth_headers())
        ids = [m["id"] for m in json.load(urllib.request.urlopen(req, timeout=10))["data"]]
        self.assertEqual(ids, [m for m in config.PUBLIC_MODELS if m not in config.HIDDEN_MODELS])

    def test_auto_routes_and_streams(self):
        for text, want in [("Wie heißt die Hauptstadt von Kanada? Ein Wort.", "daily"),
                           ("Schreibe eine Python-Funktion die einen String umdreht.", "coder")]:
            with self.subTest(text=text):
                route_hdr, content, finish, done = chat("qwen-auto", text)
                self.assertEqual(route_hdr, want)
                self.assertTrue(done, "Stream endet nicht mit [DONE]")
                self.assertIn(finish, ("stop", "length"))
                self.assertTrue(content.strip())

    def test_forced_models(self):
        self.assertEqual(chat("qwen-daily", "Schreibe eine Python-Funktion.", extra={"max_tokens": 50})[0], "daily")
        self.assertEqual(chat("qwen-coder", "Hauptstadt von Kanada?", extra={"max_tokens": 50})[0], "coder")

    def test_coder_ignores_openwebui_tools(self):
        tools = [{"type": "function", "function": {"name": f"tool_{i}", "description": "builtin",
                                                   "parameters": {"type": "object", "properties": {}}}} for i in range(5)]
        route_hdr, content, finish, _ = chat("qwen-auto", "Schreibe eine Python-Funktion die Fibonacci berechnet.",
                                             extra={"tools": tools})
        self.assertEqual(route_hdr, "coder")
        self.assertIn("def ", content)

    def test_image_is_read_by_vision(self):
        """Image → vision (starts on demand, up to ~20 s); reads German cursive incl. the amount."""
        import base64
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "testdata", "schreibschrift.jpg")
        with open(path, "rb") as f:
            url = "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()
        content = [{"type": "text", "text": "Welcher Betrag und welcher Name stehen in der letzten Zeile? Kurz."},
                   {"type": "image_url", "image_url": {"url": url}}]
        route_hdr, answer, finish, done = chat("qwen-auto", content, extra={"max_tokens": 3000}, timeout=600)
        self.assertEqual(route_hdr, "vision")
        self.assertIn("237,50", answer)
        self.assertIn("Müller", answer)

    def test_not_reachable_from_lan(self):
        try:
            lan_ip = subprocess.run(["ipconfig", "getifaddr", "en0"], capture_output=True, text=True).stdout.strip()
        except OSError:
            lan_ip = ""
        if not lan_ip:
            self.skipTest("keine WLAN-IP")
        with self.assertRaises(OSError):
            socket.create_connection((lan_ip, config.GATEWAY_PORT), timeout=2).close()

    def test_rejects_oversized_body(self):
        # send only the headers with a huge Content-Length: the gateway must refuse without reading the body
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", config.GATEWAY_PORT, timeout=10)
        conn.putrequest("POST", "/v1/chat/completions")
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(config.MAX_BODY_BYTES + 1))
        for name, value in config.auth_headers().items():   # without the key the answer would be 401
            conn.putheader(name, value)
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_health_reports_coder_state(self):
        h = json.load(urllib.request.urlopen(GATEWAY.replace("/v1", "") + "/health", timeout=10))
        self.assertTrue(h["daily"])
        self.assertIn("coder_state", h)
        self.assertTrue(h["memory"], "MemPalace nicht erreichbar (launchd: local-ai-platform.mempalace)")

    def test_parallel_requests_do_not_mix(self):
        tasks = {"java": ("Schreibe eine Java-Klasse Stack mit push und pop. Nur Code.", "class Stack"),
                 "python": ("Schreibe eine Python-Funktion fibonacci(n). Nur Code.", "def fib"),
                 "rust": ("Schreibe eine Rust-Funktion die einen Vec<i32> summiert. Nur Code.", "fn ")}
        results = {}

        def run(name, text):
            results[name] = chat("qwen-coder", text)[1]

        threads = [threading.Thread(target=run, args=(n, t)) for n, (t, _) in tasks.items()]
        [t.start() for t in threads]
        [t.join() for t in threads]
        for name, (_, must) in tasks.items():
            with self.subTest(task=name):
                self.assertIn(must, results.get(name, ""))


if __name__ == "__main__":
    if "-h" in sys.argv or "--help" in sys.argv:
        print(__doc__.strip() + "\n\nWeitere Optionen (unittest):")
    argv = [a for a in sys.argv if a != "--live"]
    unittest.main(argv=argv, verbosity=2)

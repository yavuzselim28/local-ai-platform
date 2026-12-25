"""Gateway tests: which model answers."""
import os
import tempfile
import unittest

import gateway_fakes  # noqa: F401  (first: language)
from gateway import config
from gateway.coder import CoderManager
from gateway.policies import prepare_request
from gateway.routing import FORCED, choose_target, has_images, pick_target, route
from gateway_fakes import img_msg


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
        from gateway.app import build_app
        with tempfile.TemporaryDirectory() as d:
            saved = config.STATS_FILE
            config.STATS_FILE = os.path.join(d, "stats.jsonl")
            os.environ["QWEN_MEMORY"] = "0"
            try:
                app = build_app()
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


if __name__ == "__main__":
    unittest.main()

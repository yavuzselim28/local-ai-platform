#!/usr/bin/env python3
"""Tests für Routing-Regeln und Qwen-Router.

  python3 scripts/test_router.py          # schnelle Tests ohne Modelle (<1s)
  python3 scripts/test_router.py --live   # zusätzlich gegen den laufenden Stack (ai-qwen-mlx), ~1–2 min

Nach jeder Änderung an qwen_routing.py / qwen_router.py oder einem `pipx upgrade mlx-lm` ausführen.
Nur Standardbibliothek (unittest).
"""
import json, os, sys, threading, time, unittest, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qwen_routing import route                      # noqa: E402
from qwen_router import pick_target, detect_loop, add_language_hint, LANG_HINT  # noqa: E402

LIVE = "--live" in sys.argv
ROUTER = "http://localhost:8083/v1"


# ── Routing-Regeln ─────────────────────────────────────────────
class TestRouting(unittest.TestCase):
    CASES = [
        # (Nachricht, erwartetes Ziel)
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

    def test_short_followup_after_daily(self):
        msgs = [{"role": "user", "content": "Plane eine 3-Tage-Reise nach Rom"},
                {"role": "assistant", "content": "..."},
                {"role": "user", "content": "mach es kürzer"}]
        self.assertEqual(pick_target(msgs), "daily")

    def test_multipart_content(self):
        msgs = [{"role": "user", "content": [{"type": "text", "text": "Schreibe eine Python-Funktion für Fibonacci"}]}]
        self.assertEqual(pick_target(msgs), "coder")


# ── Schleifenerkennung ─────────────────────────────────────────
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


# ── Sprachhinweis ──────────────────────────────────────────────
class TestLanguageHint(unittest.TestCase):
    def test_inserts_system_message(self):
        body = {"messages": [{"role": "user", "content": "hi"}]}
        add_language_hint(body)
        self.assertEqual(body["messages"][0], {"role": "system", "content": LANG_HINT})

    def test_appends_once_to_existing_system(self):
        body = {"messages": [{"role": "system", "content": "Du bist hilfreich."}, {"role": "user", "content": "hi"}]}
        add_language_hint(body)
        add_language_hint(body)
        self.assertEqual(body["messages"][0]["content"].count(LANG_HINT), 1)


# ── Live-Tests gegen den laufenden Stack ───────────────────────
def chat(model, text, stream=True, extra=None, timeout=300):
    body = {"model": model, "stream": stream, "max_tokens": 400,
            "messages": [{"role": "user", "content": text}], **(extra or {})}
    req = urllib.request.Request(f"{ROUTER}/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    r = urllib.request.urlopen(req, timeout=timeout)
    route_hdr = r.headers.get("X-Qwen-Route")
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
        ids = [m["id"] for m in json.load(urllib.request.urlopen(f"{ROUTER}/models", timeout=10))["data"]]
        self.assertEqual(ids, ["qwen-auto", "qwen-daily", "qwen-coder"])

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
    argv = [a for a in sys.argv if a != "--live"]
    unittest.main(argv=argv, verbosity=2)

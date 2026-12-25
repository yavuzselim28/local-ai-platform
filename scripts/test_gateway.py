"""Tests of the routing rules and the AI gateway: all of test_gateway_*.py, and here those against the running stack.

  python3 scripts/test_gateway.py          # quick tests without models
  python3 scripts/test_gateway.py --live   # also against the running stack (ai start), ~1–2 min

Run them after every change of the package scripts/gateway/ or a `pipx upgrade mlx-lm` (command: ai test).
Standard library only (unittest).
"""
import importlib
import json
import os
import socket
import subprocess
import sys
import threading
import unittest
import urllib.request
from pathlib import Path

import gateway_fakes  # noqa: F401  (first: language)
from gateway import config
from gateway.memory import OFF_HEADER


LIVE = "--live" in sys.argv
GATEWAY = "http://localhost:8083/v1"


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
        raise AssertionError("Gateway legt Testanfragen im Gedächtnis ab — läuft noch alter Code? ai start neu ausführen")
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


@unittest.skipUnless(LIVE, "nur mit --live (braucht laufendes ai start)")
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
        print(__doc__.strip() + "\n\nMore options (unittest):")
    argv = [a for a in sys.argv if a != "--live"]
    files = sorted(Path(__file__).parent.glob("test_gateway_*.py"))      # by name, so a new file cannot be forgotten
    if not files:
        sys.exit("test_gateway_*.py are missing")          # only skipped tests would look like a success
    for path in files:
        module = importlib.import_module(path.stem)
        found = {n: c for n, c in vars(module).items() if isinstance(c, type) and issubclass(c, unittest.TestCase) and c.__module__ == path.stem}
        if not found or found.keys() & globals().keys():       # nothing may get lost silently
            sys.exit(f"{path.name}: no tests, or a class name that another file has too")
        globals().update(found)          # under their own names: test_gateway.py TestRivals.test_…
    unittest.main(argv=argv, verbosity=2)

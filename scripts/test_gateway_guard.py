"""Gateway tests: loops and the end of a stream."""
import json
import unittest

import gateway_fakes  # noqa: F401  (first: language)
from gateway.guard import closing_events, content_delta, detect_loop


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


if __name__ == "__main__":
    unittest.main()

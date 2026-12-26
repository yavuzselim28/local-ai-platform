"""GET /metrics: the numbers, who gets them, and that nothing else gets out."""
import contextlib
import http.client
import os
import re
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

import gateway_fakes  # noqa: F401  (first: language)
from gateway import metrics
from gateway.app import App
from gateway.auth import KeyRing
from gateway.server import GatewayServer
from gateway.stats import StatsWriter

LINE = re.compile(r'ai_gateway_[a-z_]+(\{[a-z]+="[^"\\\n]*"(,[a-z]+="[^"\\\n]*")*\})? [-+0-9.e]+')


class TestMetrics(unittest.TestCase):
    def setUp(self):
        for name, value in (("target_up", lambda target: target == "daily"), ("host", lambda: {"host_memory_free_ratio": 0.5})):
            p = mock.patch.object(metrics, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.m = metrics.Metrics()
        self.app = App(stats=None, metrics=self.m)

    def values(self) -> dict[str, float]:
        text = self.m.render(self.app)
        lines = [x for x in text.splitlines() if not x.startswith("#")]
        for x in lines:
            self.assertRegex(x, LINE)
        names = [x.rsplit(" ", 1)[0] for x in lines]
        self.assertEqual(len(names), len(set(names)), "a series twice: Prometheus refuses everything")
        return {x.rsplit(" ", 1)[0].removeprefix("ai_gateway_"): float(x.rsplit(" ", 1)[1]) for x in lines}

    def test_everything_starts_at_zero(self):
        v = self.values()
        for name in ('requests_total{target="daily",activity="chat",outcome="error"}', 'model_start_failures_total{model="coder"}',
                     'requests_total{target="coder",activity="eval",outcome="ok"}', 'request_duration_seconds_count{target="coder",activity="coder"}', 'ocr_requests_total{outcome="error"}'):
            self.assertEqual(v[name], 0)
        self.assertEqual((v['model_up{model="daily"}'], v['model_up{model="vision"}']), (1, 0))
        counters = {n for n, (kind, _) in metrics.HELP.items() if kind == "counter"}
        self.assertEqual(counters - {n.partition("{")[0] for n in v}, set(), "Prometheus would not see the first one")
        self.assertNotIn("memory_up", v)                          # not configured is not the same as down

    def test_a_request(self):
        self.m.observe("request", target="daily", activity="chat", status=200, error=None, seconds=12.0, ttft_s=0.4, answer_s=2.0,
                       chars=500, memory_hits=3, memory_saved=True, think_capped=True, loop_guard=False, deferred_s=None)
        v, by = self.values(), '{target="daily",activity="chat"'
        self.assertEqual(v[f'requests_total{by},outcome="ok"}}'], 1)
        buckets = [v[f'request_duration_seconds_bucket{by},le="{le}"}}'] for le in ("10", "20", "640", "+Inf")]
        self.assertEqual(buckets, [0, 1, 1, 1])
        self.assertEqual((v[f"request_duration_seconds_sum{by}}}"], v[f"request_duration_seconds_count{by}}}"]), (12, 1))
        self.assertEqual((v['answer_characters_total{target="daily"}'], v['answer_seconds_total{target="daily"}']), (500, 10))
        self.assertEqual((v["memory_hits_total"], v["memory_saved_total"], v['thinking_capped_total{target="daily"}']), (3, 1, 1))

    def test_failures_count_but_do_not_look_fast(self):
        self.m.observe("request", target="daily", activity="chat", status=None, error="timed out", seconds=0.1)
        self.m.observe("request", target="daily", activity="chat", status=200, error="client_closed", seconds=0.1)
        self.m.observe("request", target="vision", error="failed")
        v = self.values()
        self.assertEqual(v['requests_total{target="daily",activity="chat",outcome="error"}'], 1)
        self.assertEqual(v['requests_total{target="daily",activity="chat",outcome="client_closed"}'], 1)
        self.assertEqual(v['requests_total{target="vision",activity="vision",outcome="error"}'], 1)
        self.assertEqual(v['request_duration_seconds_count{target="daily",activity="chat"}'], 0)

    def test_nothing_a_client_sends_becomes_a_label(self):
        self.m.observe("request", model='x"} secret', target='x"} secret', activity="secret", how="secret", status=200, error=None,
                       seconds=1, anything="secret")
        self.m.observe("ocr", seconds=1, error="secret file.pdf")
        self.m.observe("vision_failed")
        self.m.observe("coder_stop", reason="secret")
        self.assertNotIn("secret", self.m.render(self.app))
        self.assertEqual(self.values()['model_start_failures_total{model="vision"}'], 1)

    def test_every_number_is_described(self):
        for name, labels in (*self.m._counters, *self.m._histograms):
            self.assertIn(name, metrics.HELP, labels)


class TestAccess(unittest.TestCase):
    def get(self, path, key=None):
        req = urllib.request.Request(self.url + path, headers={"Authorization": f"Bearer {key}"} if key else {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, ""

    def serve(self, app):
        server = GatewayServer(("127.0.0.1", 0), app)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def app(self, **keys):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return App(stats=StatsWriter(os.path.join(folder.name, "s.jsonl"), 10_000), **keys)

    def test_each_key_opens_only_its_own_door(self):
        self.serve(self.app(keys=KeyRing(static=("models",)), metrics_keys=KeyRing(static=("numbers",))))
        self.assertEqual(self.get("/metrics", "numbers")[0], 200)
        self.assertEqual([self.get("/metrics")[0], self.get("/metrics", "models")[0], self.get("/v1/models", "numbers")[0]], [401] * 3)

    def test_closed_without_a_key_of_its_own(self):
        self.serve(self.app())                                   # a gateway without any key: the models are open, this is not
        self.assertEqual([self.get("/v1/models")[0], self.get("/metrics")[0], self.get("/metrics", "x")[0]], [200, 401, 401])

    def test_a_missing_key_does_not_fill_the_log(self):
        self.serve(self.app())
        with self.assertLogs("gateway", "WARNING") as logs:
            for path in ("/metrics", "/metrics", "/metrics"):
                self.get(path, "x")
        self.assertEqual(len(logs.output), 1)
        self.assertIn("docs/monitoring.md", logs.output[0])

    def test_a_request_no_model_can_answer_is_an_error(self):
        app = self.app()
        self.serve(app)
        with mock.patch("gateway.server.target_up", lambda target: False):
            req = urllib.request.Request(self.url + "/v1/chat/completions", data=b'{"model": "qwen-fast", "messages": []}')
            with self.assertRaises(urllib.error.HTTPError) as failed:
                urllib.request.urlopen(req, timeout=5)
        self.assertEqual(failed.exception.code, 503)
        with mock.patch("gateway.server.target_up", lambda target: True), mock.patch("gateway.server.Forwarder.run", side_effect=RuntimeError), \
                mock.patch.object(GatewayServer, "handle_error"), contextlib.suppress(OSError, http.client.HTTPException):
            urllib.request.urlopen(req, timeout=5)
        with mock.patch.object(metrics, "target_up", lambda target: False):
            self.assertIn('requests_total{target="daily",activity="chat",outcome="error"} 2.0', app.metrics.render(app))


if __name__ == "__main__":
    unittest.main()

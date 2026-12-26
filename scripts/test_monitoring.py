#!/usr/bin/env python3
"""The monitoring asks only for numbers that exist, and ai grafana. python3 scripts/test_monitoring.py   (no cluster)"""
import contextlib
import io
import json
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_grafana  # noqa: E402
from gateway import metrics  # noqa: E402
from settings import Environment  # noqa: E402

FILES = Path(__file__).resolve().parent.parent / "charts/monitoring/files"
OWN = {"up", "ALERTS"}                    # of Prometheus itself
NAME = re.compile(r"\b(?:ai_gateway|container|machine|kube|argocd|envoy|coredns|prometheus|grafana)_\w+|\bup\b|\bALERTS\b")


def kept(name: str) -> bool:
    """Whether the scrape configuration stores it: the first rule that names metrics, of the job it comes from."""
    job = {"ai": "ai-gateway", "container": "kubelet", "machine": "kubelet", "prometheus": "prometheus"}.get(name.split("_")[0], "kubernetes-pods")
    text = (FILES / "prometheus.yml").read_text().split(f"job_name: {job}\n")[1].split("job_name: ")[0]
    rules = re.findall(r"source_labels: \[__name__\], regex: (.+), action: keep", text)
    return all(re.fullmatch(r, name) for r in rules) if rules else job == "ai-gateway"


def asked(expr: str) -> list[str]:
    return NAME.findall(re.sub(r"\{[^}]*\}|\b(?:by|on) \([^)]*\)", "", expr))


def exists(name: str) -> bool:
    if name not in OWN and not kept(name):
        return False
    if name.startswith(metrics.P):
        name = name.removeprefix(metrics.P)
        if name in metrics.HELP:
            return metrics.HELP[name][0] != "histogram"
        return metrics.HELP.get(re.sub(r"_(bucket|sum|count)$", "", name), ("",))[0] == "histogram"
    return True


class TestDashboards(unittest.TestCase):
    def boards(self):
        return [json.loads(p.read_text()) for p in sorted((FILES / "dashboards").glob("*.json"))]

    def test_the_search_itself(self):
        self.assertTrue(exists("ai_gateway_requests_total") and exists("ai_gateway_time_to_answer_seconds_bucket") and exists("argocd_app_info"))
        self.assertFalse(exists("ai_gateway_nothing") or exists("ai_gateway_time_to_answer_seconds") or exists("container_nothing") or exists("prometheus_nothing"))

    def test_every_panel_explains_itself_and_asks_for_numbers_that_exist(self):
        self.assertEqual([b["uid"] for b in self.boards()], ["ai", "cluster", "overview"])
        for b in self.boards():
            ids = [p["id"] for p in b["panels"]]
            self.assertEqual(len(ids), len(set(ids)))
            for p in b["panels"]:
                with self.subTest(b["uid"], panel=p["title"]):
                    self.assertTrue(p["title"])
                    if p["type"] == "row":
                        continue
                    self.assertTrue(p["description"] and p["targets"])
                    self.assertLessEqual(p["gridPos"]["x"] + p["gridPos"]["w"], 24)
                    for t in p["targets"]:
                        names = asked(t["expr"])
                        self.assertTrue(names, t["expr"])
                        self.assertEqual([n for n in names if not exists(n)], [], t["expr"])

    def test_every_alert_explains_itself_and_can_fire(self):
        rules = re.split(r"\n      - alert: ", (FILES / "rules.yml").read_text())[1:]
        self.assertGreater(len(rules), 10)
        for rule in rules:
            with self.subTest(rule.split("\n")[0]):
                self.assertRegex(rule, r"severity: (critical|warning|info)\}")
                self.assertIn("summary: ", rule)
                names = asked(rule.split("expr:", 1)[1].split("labels:", 1)[0])
                self.assertTrue(names)
                self.assertEqual([n for n in names if not exists(n)], [])


class TestGrafanaCommand(unittest.TestCase):
    def run_main(self, env=None, taken=False, process=None, answers=True, says="Forwarding from 127.0.0.1:3002 -> 3000"):
        started, err = [], io.StringIO()

        def popen(cmd, stdout):
            started.append(cmd)
            stdout.write(says)
            return process
        with mock.patch.multiple(ai_grafana, ENVIRONMENT=env or Environment(), taken=lambda: taken, answers=lambda: answers,
                                 webbrowser=mock.DEFAULT) as mocks, mock.patch.object(ai_grafana.subprocess, "Popen", popen), \
                mock.patch.object(ai_grafana.signal, "signal"), \
                contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = ai_grafana.main([])
        return code, started, err.getvalue(), mocks["webbrowser"].open

    def test_connects_this_mac_only_and_ends_the_connection(self):
        process = mock.Mock(**{"poll.return_value": None})
        process.wait.side_effect = [KeyboardInterrupt, 0]
        code, started, _, browser = self.run_main(process=process)
        self.assertEqual(code, 0)
        self.assertEqual(started[0][started[0].index("--address") + 1], "127.0.0.1")
        browser.assert_called_once()
        process.terminate.assert_called_once()

    def test_ended_while_kubectl_starts(self):
        process, handlers = mock.Mock(), {}

        def popen(*_args, **_kwargs):
            handlers[ai_grafana.signal.SIGHUP]()
            return process
        with mock.patch.multiple(ai_grafana, ENVIRONMENT=Environment(), taken=lambda: False), \
                mock.patch.object(ai_grafana.signal, "signal", handlers.__setitem__), mock.patch.object(ai_grafana.subprocess, "Popen", popen):
            self.assertEqual(ai_grafana.main([]), 0)
        process.terminate.assert_called_once()

    def test_another_program_on_the_port_is_not_opened(self):
        code, _, _, browser = self.run_main(process=mock.Mock(**{"poll.return_value": 1}), says="")
        self.assertEqual(code, 1)
        browser.assert_not_called()

    def test_a_connection_that_does_not_end_is_killed(self):
        process = mock.Mock(**{"poll.return_value": 1})
        process.wait.side_effect = [ai_grafana.subprocess.TimeoutExpired("kubectl", 5), 0]
        self.assertEqual(self.run_main(process=process, answers=False)[0], 1)
        process.kill.assert_called_once()

    def test_says_why_it_does_not_start(self):
        self.assertEqual(self.run_main(taken=True)[:2], (1, []))
        code, started, err, _ = self.run_main(env=Environment(name="prod", context="x"))
        self.assertEqual((code, started), (1, []))
        self.assertIn("prod", err)
        process = mock.Mock(**{"poll.return_value": 1})
        code, _, err, browser = self.run_main(process=process, answers=False)
        self.assertEqual(code, 1)
        self.assertIn("get pods", err)
        browser.assert_not_called()

    def test_on_in_dev_only_unless_set(self):
        self.assertTrue(Environment().monitored)
        self.assertFalse(Environment(name="prod").monitored)
        self.assertTrue(Environment(name="prod", monitoring=True).monitored)
        self.assertFalse(Environment(monitoring=False).monitored)


if __name__ == "__main__":
    unittest.main()

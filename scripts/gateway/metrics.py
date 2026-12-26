"""GET /metrics for Prometheus (charts/monitoring): counters since the start, fed by the same events as the statistics.

Only numbers and fixed labels: no text, no user, no model name or header a client sent. Standard library only.
Text format: https://prometheus.io/docs/instrumenting/exposition_formats/
"""
from __future__ import annotations

import re
import subprocess
import sys
import threading
import time
from collections import defaultdict

from . import config
from .stats import ACTIVITIES, OPS_TASKS
from .upstream import target_up

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
BUCKETS = (0.25, 0.5, 1, 2, 5, 10, 20, 40, 80, 160, 320, 640)
TIMES = ("request_duration_seconds", "time_to_first_token_seconds", "time_to_answer_seconds")
OUTCOMES = ("ok", "client_closed", "error")
P = "ai_gateway_"
HELP = {
    "requests_total": ("counter", "Answered requests by model, kind and outcome."),
    "request_duration_seconds": ("histogram", "Time from the request to the end of the answer."),
    "time_to_first_token_seconds": ("histogram", "Time until the model produced something, thinking included."),
    "time_to_answer_seconds": ("histogram", "Time until the answer itself began, after any thinking."),
    "answer_characters_total": ("counter", "Characters of streamed answers."),
    "answer_seconds_total": ("counter", "Time spent writing these characters."),
    "background_wait_seconds_total": ("counter", "Time background tasks were held back for a chat."),
    "thinking_capped_total": ("counter", "Answers whose thinking used up its budget."),
    "loop_guard_total": ("counter", "Answers stopped because the model repeated itself."),
    "memory_hits_total": ("counter", "Memories added to requests."),
    "memory_saved_total": ("counter", "Exchanges filed in the memory."),
    "ocr_requests_total": ("counter", "Documents whose text was to be recognized."),
    "ocr_pages_total": ("counter", "Pages read by the image model."),
    "model_starts_total": ("counter", "Starts of models that are loaded on demand."),
    "model_start_failures_total": ("counter", "Starts after which the model did not answer."),
    "model_up": ("gauge", "1 if the model answers. Coder and vision are only loaded when they are needed."),
    "memory_up": ("gauge", "1 if the memory (MemPalace) answers."),
    "requests_in_progress": ("gauge", "What the gateway is working on."),
    "start_time_seconds": ("gauge", "Start of the gateway, Unix time."),
    "host_memory_free_ratio": ("gauge", "Memory of the Mac that is still available, as macOS sees it."),
    "host_memory_bytes": ("gauge", "Memory of the Mac."),
    "host_swap_used_bytes": ("gauge", "Swap the Mac uses."),
}


def line(name: str, labels: dict, value: float) -> str:
    inner = ",".join(f'{k}="{v}"' for k, v in labels.items())       # fixed values only, nothing to escape
    return f"{P}{name}{{{inner}}} {float(value)!r}" if inner else f"{P}{name} {float(value)!r}"


def _sysctl(name: str) -> str:
    return subprocess.run(["/usr/sbin/sysctl", "-n", name], capture_output=True, text=True, timeout=2, check=True).stdout


def host() -> dict[str, float]:
    """Memory of the Mac: models, Docker and everything else share it."""
    if sys.platform != "darwin":
        return {}
    try:
        used = re.search(r"used = ([\d.,]+)M", _sysctl("vm.swapusage"))
        return {"host_memory_bytes": float(_sysctl("hw.memsize")),
                "host_memory_free_ratio": int(_sysctl("kern.memorystatus_level")) / 100,
                **({"host_swap_used_bytes": float(used[1].replace(",", ".")) * 2**20} if used else {})}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


class Metrics:
    def __init__(self):
        self._lock = threading.Lock()
        self._counters: dict = defaultdict(float)        # (name, ((label, value), …)): value
        self._histograms: dict = {}                      # the same key: [count per bucket, sum, count]
        self._started = time.time()
        for target, activity in (*((t, self._usual(t)) for t in config.TARGETS), ("daily", "background")):
            for outcome in OUTCOMES:                     # from zero on, otherwise Prometheus does not see the first one
                self._add("requests_total", 0, target=target, activity=activity, outcome=outcome)
            for name in TIMES:
                self._histogram(name, target=target, activity=activity)
        for target in config.TARGETS:
            for activity in (*OPS_TASKS, "background"):
                for outcome in OUTCOMES:
                    self._add("requests_total", 0, target=target, activity=activity, outcome=outcome)
            for name in ("answer_characters_total", "answer_seconds_total", "thinking_capped_total", "loop_guard_total"):
                self._add(name, 0, target=target)
        for name in ("background_wait_seconds_total", "memory_hits_total", "memory_saved_total", "ocr_pages_total"):
            self._add(name, 0)
        for model in ("coder", "vision"):
            for name in ("model_starts_total", "model_start_failures_total"):
                self._add(name, 0, model=model)
        for outcome in OUTCOMES[::2]:
            self._add("ocr_requests_total", 0, outcome=outcome)

    @staticmethod
    def _usual(target: str) -> str:
        return target if target in ACTIVITIES else "chat"

    def _add(self, name: str, value: float, **labels) -> None:
        self._counters[name, tuple(labels.items())] += value

    def _histogram(self, name: str, **labels) -> list:
        return self._histograms.setdefault((name, tuple(labels.items())), [[0] * len(BUCKETS), 0.0, 0])

    def _time(self, name: str, seconds, **labels) -> None:
        if seconds is None:
            return
        h = self._histogram(name, **labels)
        for i, limit in enumerate(BUCKETS):
            h[0][i] += seconds <= limit
        h[1] += seconds
        h[2] += 1

    def observe(self, event: str, **f) -> None:
        """An event as StatsWriter.write gets it."""
        with self._lock:
            if event == "request":
                self._request(f)
            elif event == "ocr":
                self._add("ocr_requests_total", 1, outcome="error" if f.get("error") else "ok")
                self._add("ocr_pages_total", f.get("ocr_pages") or 0)
            elif event in ("coder_start", "vision_start"):
                self._add("model_starts_total", 1, model=event.partition("_")[0])
            elif event in ("coder_failed", "vision_failed"):
                self._add("model_start_failures_total", 1, model=event.partition("_")[0])

    def _request(self, f: dict) -> None:
        target = f["target"] if f.get("target") in config.TARGETS else "other"
        activity = f["activity"] if f.get("activity") in ACTIVITIES else self._usual(target)
        by = {"target": target, "activity": activity}
        ok = f.get("status") == 200 and not f.get("error")
        outcome = "client_closed" if f.get("error") == "client_closed" else "ok" if ok else "error"
        self._add("requests_total", 1, **by, outcome=outcome)
        if outcome == "ok":             # an error after 0.1 s must not make the platform look fast
            self._time("request_duration_seconds", f.get("seconds"), **by)
            self._time("time_to_first_token_seconds", f.get("ttft_s"), **by)
            self._time("time_to_answer_seconds", f.get("answer_s"), **by)
            wrote = (f.get("seconds") or 0) - (f.get("answer_s") or 0)
            if f.get("answer_s") is not None and wrote > 0:
                self._add("answer_characters_total", f.get("chars") or 0, target=target)
                self._add("answer_seconds_total", wrote, target=target)
        self._add("background_wait_seconds_total", f.get("deferred_s") or 0)
        self._add("thinking_capped_total", bool(f.get("think_capped")), target=target)
        self._add("loop_guard_total", bool(f.get("loop_guard")), target=target)
        self._add("memory_hits_total", f.get("memory_hits") or 0)
        self._add("memory_saved_total", bool(f.get("memory_saved")))

    def _now(self, app) -> list[tuple[str, dict, float]]:
        busy = app.activity.snapshot()["active"]
        return [*(("model_up", {"model": t}, target_up(t)) for t in config.TARGETS),
                *([("memory_up", {}, app.memory.healthy())] if app.memory else []),
                *(("requests_in_progress", {"activity": a}, busy.get(a, 0)) for a in ACTIVITIES),
                ("start_time_seconds", {}, self._started), *((name, {}, value) for name, value in host().items())]

    def render(self, app) -> str:
        found = defaultdict(list)
        for name, labels, value in self._now(app):
            found[name].append(line(name, labels, float(value)))
        with self._lock:
            for (name, labels), value in self._counters.items():
                found[name].append(line(name, dict(labels), value))
            for (name, labels), (counts, total, n) in self._histograms.items():
                by = dict(labels)
                found[name] += [line(name + "_bucket", {**by, "le": f"{limit:g}"}, c) for limit, c in zip(BUCKETS, counts)]  # noqa: B905
                found[name] += [line(name + "_bucket", {**by, "le": "+Inf"}, n), line(name + "_sum", by, total), line(name + "_count", by, n)]
        out = []
        for name, (kind, text) in HELP.items():
            if name in found:
                out += [f"# HELP {P}{name} {text}", f"# TYPE {P}{name} {kind}", *found[name]]
        return "\n".join(out) + "\n"

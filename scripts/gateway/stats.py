"""Statistics: one JSON line per request/event (analysed with ai stats), with size-based rotation."""
from __future__ import annotations

import json
import logging
import os
import threading
from collections import Counter
from contextlib import contextmanager
import time

from i18n import tr

log = logging.getLogger("gateway.stats")


class StatsWriter:
    def __init__(self, path: str, max_bytes: int, observe=lambda **_: None):
        self.observe = observe          # also gets every event (metrics.py)
        self.path = path
        self.max_bytes = max_bytes
        self._lock = threading.Lock()

    def write(self, **fields) -> None:
        try:
            self.observe(**fields)
        except Exception as e:      # numbers must never disturb an answer
            log.warning("metrics: %s", type(e).__name__)
        line = json.dumps({"ts": round(time.time(), 1), **fields}, ensure_ascii=False) + "\n"
        try:
            with self._lock:
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.max_bytes:
                    os.replace(self.path, self.path + ".1")   # keep one generation
                with open(self.path, "a") as f:
                    f.write(line)
        except OSError as e:  # statistics must never disturb the gateway
            log.debug(tr("Statistics not written: %s"), e)


OPS_TASKS = ("eval", "review", "scout", "report")
ACTIVITIES = (*OPS_TASKS, "chat", "coder", "vision", "ocr", "memory", "background")


def activity_name(source, target, how):
    """Client labels are hints for display only. Never store arbitrary headers."""
    if source in OPS_TASKS:
        return source
    if how == "aufgabe":
        return "background"
    return target if target in ("vision", "coder") else "chat"


class Activity:
    """Transient phase counts shared by the gateway's HTTP threads. No request data."""
    def __init__(self):
        self.lock = threading.Lock()
        self.active = Counter()
        self.finished = {}

    @contextmanager
    def track(self, name):
        with self.lock:
            self.active[name] += 1
        try:
            yield
        finally:
            with self.lock:
                self.active[name] -= 1
                self.finished[name] = time.monotonic()

    def snapshot(self):
        with self.lock:
            now = time.monotonic()
            recent = sorted(self.finished, key=self.finished.get, reverse=True)
            return {"active": dict(+self.active),
                    "recent": [k for k in recent if not self.active[k] and now - self.finished[k] < 10]}

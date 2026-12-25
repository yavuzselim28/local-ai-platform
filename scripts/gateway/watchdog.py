"""Watchdog for Daily: detects a hung mlx_lm.server and has it restarted.

Found 2026-12-05: after ~11 minutes of continuous thinking mlx_lm's generation thread died
([metal::malloc] Resource limit (499000) exceeded). The process kept running and /v1/models answered normally —
but every chat request only got {"error": "generation thread died"}. Neither the gateway nor the ai ops report
noticed; all chats were broken until a manual restart.

Flow: the gateway sees the error in a response → stops our Daily server (scripts/free_ports.py: never another program) →
ai-qwen.sh restarts Daily automatically (loop there). At most one restart per MIN_GAP_S.
"""
from __future__ import annotations

import http.client
import json
import logging
import threading
import time

from i18n import N_, tr

log = logging.getLogger("gateway.watchdog")

DEAD_MARKERS = (b"generation thread died",)
MIN_GAP_S = 120.0
FRIENDLY = (N_("The Daily model crashed and is being restarted automatically. Please send it again in about a minute."))


def is_dead_reply(status: int | None, body: bytes) -> bool:
    return status != 200 and any(m in body for m in DEAD_MARKERS)


def probe(host: str, port: int, model: str, timeout: float = 30) -> tuple[bool, str]:
    """Real mini request (1 token, no thinking) — /v1/models alone does not detect the state."""
    body = {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}],
            "chat_template_kwargs": {"enable_thinking": False}}
    try:
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        c.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        if r.status == 200:
            return True, tr("answers")
        return False, (tr("Generation hangs") if is_dead_reply(r.status, raw) else f"HTTP {r.status}")
    except OSError as e:
        return False, str(e)[:80]


class DailyWatchdog:
    def __init__(self, port: int, kill=None, min_gap_s: float = MIN_GAP_S):
        self.port, self.min_gap_s = port, min_gap_s
        self._kill = kill or self._kill_port
        self._last = 0.0
        self._lock = threading.Lock()
        self.restarts = 0

    def _kill_port(self) -> None:
        import free_ports          # next to ai_gateway.py; imported here because it imports this package
        if not free_ports.terminate("daily"):
            log.error(tr("No Daily server of ours on port %d — nothing stopped"), self.port)

    def report_dead(self) -> bool:
        """Daily is hung → stop the process (ai-qwen.sh restarts it). True if a restart is happening now."""
        with self._lock:
            if time.time() - self._last < self.min_gap_s:
                return False
            self._last = time.time()
            self.restarts += 1
        log.error(tr("🩺 Daily hangs (generation thread died) → stopping the process, ai-qwen restarts it"))
        try:
            self._kill()
        except (OSError, RuntimeError) as e:
            log.error(tr("Daily could not be stopped: %s"), e)
        return True

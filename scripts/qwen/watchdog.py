"""Wächter für Daily: erkennt einen hängenden mlx_lm.server und lässt ihn neu starten.

Gefunden 05.12.2026: Nach ~11 Minuten Denken am Stück starb der Generierungs-Thread von mlx_lm. Der Prozess lief
weiter und /v1/models antwortete normal — jede Chat-Anfrage bekam aber nur {"error": "generation thread died"}.
Weder Router noch Ops-Bericht merkten das; alle Chats waren kaputt bis zum manuellen Neustart.

Ablauf: Der Router sieht die Fehlermeldung in einer Antwort → beendet den Prozess auf dem Daily-Port →
ai-qwen.sh startet Daily automatisch neu (Schleife dort). Höchstens ein Neustart pro MIN_GAP_S.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import signal
import subprocess
import threading
import time

log = logging.getLogger("qwen-router")

DEAD_MARKERS = (b"generation thread died",)
MIN_GAP_S = 120.0
FRIENDLY = ("Das Daily-Modell ist abgestürzt und wird gerade automatisch neu gestartet. "
            "Bitte in etwa einer Minute noch einmal senden.")


def is_dead_reply(status: int | None, body: bytes) -> bool:
    return status != 200 and any(m in body for m in DEAD_MARKERS)


def probe(host: str, port: int, model: str, timeout: float = 30) -> tuple[bool, str]:
    """Echte Mini-Anfrage (1 Token, ohne Denken) — /v1/models allein erkennt den Zustand nicht."""
    body = {"model": model, "max_tokens": 1, "messages": [{"role": "user", "content": "ok"}],
            "chat_template_kwargs": {"enable_thinking": False}}
    try:
        c = http.client.HTTPConnection(host, port, timeout=timeout)
        c.request("POST", "/v1/chat/completions", json.dumps(body), {"Content-Type": "application/json"})
        r = c.getresponse()
        raw = r.read()
        if r.status == 200:
            return True, "antwortet"
        return False, ("Generierung hängt" if is_dead_reply(r.status, raw) else f"HTTP {r.status}")
    except OSError as e:
        return False, str(e)[:80]


def pids_on_port(port: int) -> list[int]:
    out = subprocess.run(["lsof", "-ti", f"tcp:{port}", "-sTCP:LISTEN"], capture_output=True, text=True).stdout
    return [int(p) for p in out.split() if p.isdigit()]


class DailyWatchdog:
    def __init__(self, port: int, kill=None, min_gap_s: float = MIN_GAP_S):
        self.port, self.min_gap_s = port, min_gap_s
        self._kill = kill or self._kill_port
        self._last = 0.0
        self._lock = threading.Lock()
        self.restarts = 0

    def _kill_port(self) -> None:
        for pid in pids_on_port(self.port):
            if pid != os.getpid():
                os.kill(pid, signal.SIGTERM)

    def report_dead(self) -> bool:
        """Daily hängt → Prozess beenden (ai-qwen.sh startet neu). True, wenn jetzt neu gestartet wird."""
        with self._lock:
            if time.time() - self._last < self.min_gap_s:
                return False
            self._last = time.time()
            self.restarts += 1
        log.error("🩺 Daily hängt (generation thread died) → beende Prozess, ai-qwen startet ihn neu")
        try:
            self._kill()
        except OSError as e:
            log.error("Daily ließ sich nicht beenden: %s", e)
        return True

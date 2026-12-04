"""Modell bei Bedarf (Coder, Vision): startet den Server bei der ersten passenden Anfrage, entlädt ihn nach Leerlauf.

Regeln für das Locking: unter dem Lock wird nur Zustand gelesen/geändert — gewartet (Start, Beenden)
wird immer außerhalb, damit parallele Anfragen nicht blockieren. Ein Coder, den der Router nicht selbst
gestartet hat (läuft extern), wird genutzt, aber nie beendet.

Abhängigkeiten (Prozessstart, Erreichbarkeit, Uhr) werden übergeben → ohne echte Modelle testbar.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from typing import Callable, Protocol

log = logging.getLogger("qwen.coder")


class Process(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


class OnDemandModel:
    def __init__(self, start_process: Callable[[], Process], is_up: Callable[[], bool], idle_seconds: float,
                 on_event: Callable[..., None] = lambda **_: None, clock: Callable[[], float] = time.time,
                 start_timeout: float = 90, poll_interval: float = 1.0, label: str = "Coder", event: str = "coder"):
        self.label, self._event = label, event
        self._start_process = start_process
        self._is_up = is_up
        self.idle_seconds = idle_seconds
        self._on_event = on_event
        self._clock = clock
        self._start_timeout = start_timeout
        self._poll_interval = poll_interval
        self._lock = threading.Lock()
        self._proc: Process | None = None
        self._active = 0
        self._last_used = clock()

    # ── Zustand ───────────────────────────────────────────────
    def _owned_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def state(self) -> str:
        with self._lock:
            if self._owned_running():
                return "geladen (vom Router gestartet)"
        return "läuft extern" if self._is_up() else "nicht geladen (startet bei Bedarf)"

    # ── Nutzung ───────────────────────────────────────────────
    def begin(self) -> None:
        """Vor ensure_up() aufrufen: eine aktive Anfrage verhindert das Entladen."""
        with self._lock:
            self._active += 1
            self._last_used = self._clock()

    def end(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            self._last_used = self._clock()

    def ensure_up(self) -> bool:
        if self._is_up():
            return True
        with self._lock:                      # nur entscheiden + starten, nicht warten
            if not self._owned_running():
                log.info("▶️  %s wird gestartet (erste passende Anfrage) …", self.label)
                self._on_event(event=f"{self._event}_start")
                self._proc = self._start_process()
            proc = self._proc
        deadline = self._clock() + self._start_timeout
        while self._clock() < deadline:       # außerhalb des Locks warten
            if self._is_up():
                return True
            if proc.poll() is not None:
                break
            time.sleep(self._poll_interval)
        log.error("❌ %s konnte nicht gestartet werden (siehe Log)", self.label)
        return False

    # ── Entladen ──────────────────────────────────────────────
    def maybe_unload(self) -> bool:
        """Vom Watchdog aufgerufen; True, wenn entladen wurde."""
        with self._lock:
            idle_for = self._clock() - self._last_used
            if not (self._owned_running() and self._active == 0 and idle_for > self.idle_seconds):
                return False
            proc, self._proc = self._proc, None
        self._terminate(proc, f"{int(idle_for // 60)} min Leerlauf")
        return True

    def stop(self, reason: str) -> None:
        with self._lock:
            proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            self._terminate(proc, reason)

    def _terminate(self, proc: Process, reason: str) -> None:
        log.info("⏹  %s wird beendet (%s) → Speicher frei", self.label, reason)
        self._on_event(event=f"{self._event}_stop", reason=reason)
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()

    def start_watchdog(self, interval: float = 30) -> None:
        def loop():
            while True:
                time.sleep(interval)
                try:
                    self.maybe_unload()
                except Exception:  # Watchdog darf nie sterben
                    log.exception("Watchdog-Fehler")
        threading.Thread(target=loop, name=f"{self._event}-watchdog", daemon=True).start()


CoderManager = OnDemandModel   # alter Name (Tests, Importe)

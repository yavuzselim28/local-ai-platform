"""On-demand model (Coder, Vision): starts the server on the first matching request, unloads it when idle.

Rivals (Coder ↔ Vision): only one on-demand model stays loaded — before one starts, the other frees its memory
(right away if idle, otherwise as soon as its running request ends). Daily + both would not fit into 64GB.

Locking rules: only state is read/changed under the lock — waiting (start, stop) always happens outside,
so parallel requests never block. A server the gateway did not start itself (running externally) is used
but never stopped.

Dependencies (process start, reachability, clock) are injected → testable without real models.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from typing import Callable, Protocol

log = logging.getLogger("gateway.coder")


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
        self._evict_when_idle: str | None = None   # a rival wants the memory: stop as soon as no request is active
        self.rivals: list[OnDemandModel] = []

    # ── State ───────────────────────────────────────────────────
    def _owned_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def state(self) -> str:
        with self._lock:
            if self._owned_running():
                return "geladen (vom Gateway gestartet)"
        return "läuft extern" if self._is_up() else "nicht geladen (startet bei Bedarf)"

    # ── Usage ───────────────────────────────────────────────────
    def begin(self) -> None:
        """Call before ensure_up(): an active request prevents unloading."""
        with self._lock:
            self._active += 1
            self._last_used = self._clock()

    def end(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            self._last_used = self._clock()
            reason, proc = self._evict_when_idle, None
            if reason and self._active == 0:
                self._evict_when_idle = None
                if self._owned_running():
                    proc, self._proc = self._proc, None
        if proc is not None:
            self._terminate(proc, reason)

    def ensure_up(self) -> bool:
        up = self._is_up()
        if up and not self._evict_when_idle:
            return True
        for rival in self.rivals:             # outside our own lock: two rivals starting at once must not deadlock
            rival.make_room(self.label)
        with self._lock:
            self._evict_when_idle = None      # needed again (the latest request wins) → stay loaded
        if up:
            return True
        with self._lock:                      # only decide + start, don't wait
            if not self._owned_running():
                log.info("▶️  %s wird gestartet (erste passende Anfrage) …", self.label)
                self._on_event(event=f"{self._event}_start")
                self._proc = self._start_process()
            proc = self._proc
        deadline = self._clock() + self._start_timeout
        while self._clock() < deadline:       # wait outside the lock
            if self._is_up():
                return True
            if proc.poll() is not None:
                break
            time.sleep(self._poll_interval)
        log.error("❌ %s konnte nicht gestartet werden (siehe Log)", self.label)
        return False

    # ── Unloading ──────────────────────────────────────────────
    def maybe_unload(self) -> bool:
        """Called by the idle watchdog; True if the model was unloaded."""
        with self._lock:
            idle_for = self._clock() - self._last_used
            if not (self._owned_running() and self._active == 0 and idle_for > self.idle_seconds):
                return False
            proc, self._proc = self._proc, None
        self._terminate(proc, f"{int(idle_for // 60)} min Leerlauf")
        return True

    def make_room(self, for_label: str) -> None:
        """A rival is about to start: free the memory now if idle, otherwise right after the running request.
        Waits until the process is gone, so the rival starts with the memory already free."""
        reason = f"Platz für {for_label}"
        with self._lock:
            if not self._owned_running():
                return
            if self._active:
                self._evict_when_idle = reason
                log.info("⏳ %s bleibt bis zum Ende der laufenden Anfrage, dann Platz für %s", self.label, for_label)
                return
            proc, self._proc = self._proc, None
        self._terminate(proc, reason)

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
                except Exception:  # the idle watchdog must never die
                    log.exception("Watchdog-Fehler")
        threading.Thread(target=loop, name=f"{self._event}-watchdog", daemon=True).start()


CoderManager = OnDemandModel   # old name (tests, imports)

"""On-demand model (Coder, Vision): starts the server on the first matching request, unloads it when idle.

Rivals (Coder ↔ Vision, make_rivals): only one of them is loaded at a time, Daily + both would not fit into 64GB. Before
one starts, an idle rival is stopped; a busy one finishes its requests first. That wait is limited (rival_wait): after
it ensure_up() returns False and nothing is started. Requests for the model that is loaded are always served, so a
waiting rival can lose its turn to them, but never longer than that limit.

Locking rules: rivals share one condition, so "who may load" is decided in one place. Only state is read/changed under
it — starting up, stopping and probing happen outside. A waiting request holds nothing the other side needs (no
deadlock); _starting/_stopping mark the memory as taken while a server is on its way up or down. A server that does not
end even after SIGKILL stays ours and keeps the memory. A server the gateway did not start itself (running externally) is
used but never stopped; as a rival it holds the memory, so nothing is started next to it.

Dependencies (process start, reachability, clock) are injected → testable without real models.
"""
from __future__ import annotations

import contextlib
import logging
import subprocess
import threading
import time
from typing import Callable, Protocol

from i18n import tr

log = logging.getLogger("gateway.coder")


class Process(Protocol):
    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


class OnDemandModel:
    def __init__(self, start_process: Callable[[], Process], is_up: Callable[[], bool], idle_seconds: float,
                 on_event: Callable[..., None] = lambda **_: None, clock: Callable[[], float] = time.time,
                 start_timeout: float = 90, poll_interval: float = 1.0, label: str = "Coder", event: str = "coder",
                 rival_wait: float = 180):
        self.label, self._event = label, event
        self._start_process = start_process
        self._is_up = is_up
        self.idle_seconds = idle_seconds
        self._on_event = on_event
        self._clock = clock
        self._start_timeout = start_timeout
        self._poll_interval = poll_interval
        self._rival_wait = rival_wait
        self._cond = threading.Condition()         # shared by rivals (make_rivals); notified when memory may be free
        self._proc: Process | None = None
        self._failed: Process | None = None        # whose failure was already reported
        self._active = 0
        self._starting = 0                         # requests that are bringing the server up right now
        self._stopping = False                     # our process was told to end but still holds its memory
        self._last_used = clock()
        self.rivals: list[OnDemandModel] = []

    # ── State ───────────────────────────────────────────────────
    def _owned_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _take(self) -> Process:
        """Under the lock: hand our process over for stopping (_finish_stop must follow, outside the lock)."""
        proc, self._proc, self._stopping = self._proc, None, True
        return proc

    def _finish_stop(self, proc: Process, reason: str) -> None:
        try:
            self._terminate(proc, reason)
        finally:
            with self._cond:
                if proc.poll() is None:           # did not end: its memory is not free, so do not forget it
                    log.error(tr("❌ %s could not be stopped, its memory stays in use"), self.label)
                    self._proc = proc
                self._stopping = False
                self._cond.notify_all()

    def state(self) -> str:
        with self._cond:
            if self._owned_running():
                return tr("loaded (started by the gateway)")
        return tr("runs externally") if self._is_up() else tr("not loaded (starts on demand)")

    # ── Usage ───────────────────────────────────────────────────
    def begin(self) -> None:
        """Call before ensure_up(): an active request prevents unloading."""
        with self._cond:
            self._active += 1
            self._last_used = self._clock()

    def join(self) -> bool:
        """begin() for a server that must already be loaded; False (and nothing to end) if it is on its way down."""
        with self._cond:
            if self._stopping:
                return False
            self._active += 1
            self._last_used = self._clock()
            return True

    def end(self) -> None:
        with self._cond:
            self._active = max(0, self._active - 1)
            self._last_used = self._clock()
            self._cond.notify_all()               # a rival may be waiting for the memory

    def ensure_up(self) -> bool:
        with self._cond:                          # just being unloaded: it still answers, but not for long
            if not self._cond.wait_for(lambda: not self._stopping, timeout=self._rival_wait):
                return False
        if self._is_up():
            return True
        if not self._claim():
            return False
        try:
            return self._start()
        finally:
            self._release()

    def _claim(self) -> bool:
        """Reserve the memory: wait until no rival needs it, then stop idle ones. False after rival_wait, or if a rival
        cannot be stopped (not ours, or it does not end)."""
        def blocked() -> list[OnDemandModel]:
            return [m for m in (self, *self.rivals) if m._stopping] + \
                [r for r in self.rivals if r._starting or (r._owned_running() and r._active)]
        with self._cond:
            if waiting_for := blocked():
                log.info(tr("⏳ %s waits for memory (%s is still working)"), self.label, waiting_for[0].label)
            if not self._cond.wait_for(lambda: not blocked(), timeout=self._rival_wait):
                log.warning(tr("⚠️ %s not started: %s has needed the memory for %.0f s"), self.label,
                            blocked()[0].label, self._rival_wait)
                return False
            self._starting += 1                   # from here on rivals wait for us
            idle = [(r, r._take()) for r in self.rivals if r._owned_running()]
        try:
            for rival, proc in idle:              # returns once the process is gone → memory is free
                rival._finish_stop(proc, tr("room for {label}", label=self.label))
            # we hold the reservation: a rival that still answers or runs now will not go away by itself
            holding = next((r for r in self.rivals if r._owned_running() or r._is_up()), None)
        except BaseException:
            self._release()
            raise
        if holding:
            log.warning(tr("⚠️ %s not started: %s keeps running and uses the memory"), self.label, holding.label)
            self._release()
        return holding is None

    def _release(self) -> None:
        with self._cond:
            self._starting -= 1
            self._cond.notify_all()

    def _start(self) -> bool:
        with self._cond:                          # only decide + start, don't wait
            if not self._owned_running():
                log.info(tr("▶️  starting %s (first matching request) …"), self.label)
                self._on_event(event=f"{self._event}_start")
                try:
                    self._proc = self._start_process()
                except Exception:
                    self._on_event(event=f"{self._event}_failed")
                    raise
            proc = self._proc
        deadline = self._clock() + self._start_timeout
        while self._clock() < deadline:           # wait outside the lock
            if self._is_up():
                return True
            if proc.poll() is not None:
                break
            time.sleep(self._poll_interval)
        with self._cond:                          # several may wait for the same start
            first, self._failed = self._failed is not proc, proc
        if first:
            self._on_event(event=f"{self._event}_failed")
        log.error(tr("❌ %s could not be started (see the log)"), self.label)
        return False

    # ── Unloading ──────────────────────────────────────────────
    def maybe_unload(self) -> bool:
        """Called by the idle watchdog; True if the model was unloaded."""
        with self._cond:
            idle_for = self._clock() - self._last_used
            if not (self._owned_running() and self._active == 0 and not self._starting and idle_for > self.idle_seconds):
                return False
            proc = self._take()
        self._finish_stop(proc, tr("{idle_for} min idle", idle_for=int(idle_for // 60)))
        return proc.poll() is not None

    def stop(self, reason: str) -> None:
        with self._cond:
            if not self._owned_running():
                self._proc = None
                return
            proc = self._take()
        self._finish_stop(proc, reason)

    def _terminate(self, proc: Process, reason: str) -> None:
        log.info(tr("⏹  stopping %s (%s) → memory free"), self.label, reason)
        self._on_event(event=f"{self._event}_stop", reason=reason)
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)              # its memory is only free once it is really gone

    def start_watchdog(self, interval: float = 30) -> None:
        def loop():
            while True:
                time.sleep(interval)
                try:
                    self.maybe_unload()
                except Exception:  # the idle watchdog must never die
                    log.exception(tr("Watchdog error"))
        threading.Thread(target=loop, name=f"{self._event}-watchdog", daemon=True).start()


def make_rivals(*models: OnDemandModel) -> None:
    """At most one of these models is loaded at a time. Call before the first request."""
    cond = threading.Condition()
    for m in models:
        m._cond = cond
        m.rivals = [r for r in models if r is not m]


CoderManager = OnDemandModel   # old name (tests, imports)

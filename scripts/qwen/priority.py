"""Priority for your chats: background tasks (title, tags, follow-ups) wait while a chat is being prefilled.

Measured 2026-12-04: a new chat needs ~5 s to the first token (the model reads ~2,300 tokens; on Qwen3.8 the
prompt cache only helps when a prompt continues the previous one exactly). Open WebUI sends the title task at
the same moment — often a fraction of a second earlier — and prefilling both prompts at once doubles the time:
11.6 s instead of 5.2 s.

Hence: a task first waits briefly (GRACE_S) to see whether a chat follows, then until no chat is in the prefill
phase any more (until its first token) — at most MAX_WAIT_S so titles are never lost.
"""
from __future__ import annotations

import threading
import time

GRACE_S = 1.5
MAX_WAIT_S = 15.0


class PrefillGate:
    def __init__(self, grace_s: float = GRACE_S, max_wait_s: float = MAX_WAIT_S):
        self.grace_s, self.max_wait_s = grace_s, max_wait_s
        self._busy = 0
        self._cond = threading.Condition()

    def enter(self) -> None:
        """A chat starts prefilling."""
        with self._cond:
            self._busy += 1

    def leave(self) -> None:
        """First token arrived (or request finished) — the caller avoids calling this more than once per chat."""
        with self._cond:
            self._busy = max(0, self._busy - 1)
            if not self._busy:
                self._cond.notify_all()

    def busy(self) -> int:
        with self._cond:
            return self._busy

    def wait_turn(self) -> float:
        """For background tasks: waits the grace period + until no chat is prefilling. Returns the time waited."""
        t0 = time.time()
        time.sleep(self.grace_s)
        with self._cond:
            self._cond.wait_for(lambda: self._busy == 0, timeout=max(0.0, self.max_wait_s - self.grace_s))
        return time.time() - t0

"""Vorrang für deine Chats: Hintergrundaufgaben (Titel, Tags, Folgefragen) warten, solange ein Chat eingelesen wird.

Gemessen 04.12.2026: Ein neuer Chat braucht ~5 s bis zum ersten Zeichen (das Modell liest ~2.300 Tokens ein; der
Prompt-Cache hilft bei Qwen3.8 nur, wenn ein Prompt den vorigen exakt fortsetzt). Open WebUI schickt die
Titel-Aufgabe im selben Moment — oft sogar Sekundenbruchteile vorher — und beide Prompts gleichzeitig einzulesen
verdoppelt die Zeit: 11,6 s statt 5,2 s.

Darum: Eine Aufgabe wartet erst kurz (GRACE_S), ob ein Chat nachkommt, und dann, bis kein Chat mehr in der
Einlesephase ist (bis zum ersten Token) — höchstens MAX_WAIT_S, damit Titel nie ausbleiben.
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
        """Ein Chat beginnt mit dem Einlesen."""
        with self._cond:
            self._busy += 1

    def leave(self) -> None:
        """Erstes Token da (oder Anfrage beendet) — mehrfaches Aufrufen pro Chat vermeidet der Aufrufer."""
        with self._cond:
            self._busy = max(0, self._busy - 1)
            if not self._busy:
                self._cond.notify_all()

    def busy(self) -> int:
        with self._cond:
            return self._busy

    def wait_turn(self) -> float:
        """Für Hintergrundaufgaben: wartet Schonfrist + bis kein Chat einliest. Gibt die Wartezeit zurück."""
        t0 = time.time()
        time.sleep(self.grace_s)
        with self._cond:
            self._cond.wait_for(lambda: self._busy == 0, timeout=max(0.0, self.max_wait_s - self.grace_s))
        return time.time() - t0

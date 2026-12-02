"""Gedächtnis über MemPalace (lokaler Dienst, MCP über HTTP auf 127.0.0.1:8765).

  recall(messages)        → Erinnerungen aus früheren Gesprächen, passend zur letzten Nutzernachricht
  with_memories(msgs, …)  → Nachrichtenliste mit den Erinnerungen in der System-Nachricht (reine Funktion)
  remember(messages, a)   → Austausch (Frage + Antwort) wörtlich ablegen, im Hintergrund

Der Router macht Suche und Ablage selbst, statt den Modellen 47 MemPalace-Tools zu geben: lokale Modelle
rufen Tools unzuverlässig auf, und die Tool-Beschreibungen würden jeden Prompt verlängern.
Fällt MemPalace aus, läuft der Router normal weiter (kurzer Timeout, Fehler werden nur geloggt).
Nur Standardbibliothek.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass

from .routing import text_of

log = logging.getLogger("qwen.memory")

WING = "chats"                 # alle Chats der lokalen AI; Raum = Ziel (daily/coder)
MAX_DISTANCE = 0.45            # Kosinus-Abstand; gemessen 02.12.2026: passend 0.22–0.31, unpassend ≥ 0.55
MAX_HITS = 3
HIT_CHARS = 700                # pro Erinnerung im Prompt
QUERY_CHARS = 250              # Grenze von mempalace_search
MIN_SAVE_CHARS = 12            # "danke", "ok" … nicht ablegen
MAX_SAVE_CHARS = 20_000        # sehr lange Antworten gekürzt ablegen
OFF_HEADER = "X-Qwen-Memory"    # "off": diese Anfrage weder mit Erinnerungen anreichern noch ablegen (Tests)
MEMORY_HEADER = ("Erinnerungen aus früheren Gesprächen mit dem Nutzer (automatisch gefunden). "
                 "Nutze sie nur, wenn sie zur aktuellen Frage passen; erwähne sie sonst nicht.")


def memory_wanted(headers) -> bool:
    return (headers.get(OFF_HEADER) or "").strip().lower() != "off"


def last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return text_of(m.get("content")).strip()
    return ""


def is_background_task(messages: list[dict]) -> bool:
    """Open WebUI schickt Hintergrundaufgaben (Titel, Tags, Folgefragen, Suchanfragen) als normale Chat-Anfrage.
    Sie beginnen alle mit '### Task:' — weder suchen noch ablegen."""
    return last_user_text(messages).startswith("### Task:")


@dataclass(frozen=True)
class Memory:
    text: str
    distance: float
    filed_at: str = ""


def with_memories(messages: list[dict], memories: list[Memory]) -> list[dict]:
    """Neue Nachrichtenliste mit einem Erinnerungsblock in der System-Nachricht; ohne Treffer unverändert."""
    if not memories:
        return messages
    lines = [MEMORY_HEADER] + [f"- ({m.filed_at[:10] or '?'}) {m.text[:HIT_CHARS]}" for m in memories]
    block = "\n".join(lines)
    msgs = list(messages)
    if msgs and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        msgs[0] = {**msgs[0], "content": msgs[0]["content"] + "\n\n" + block}
    else:
        msgs.insert(0, {"role": "system", "content": block})
    return msgs


def exchange_text(question: str, answer: str) -> str:
    return f"Nutzer: {question}\n\nAssistent: {answer}"[:MAX_SAVE_CHARS]


class MemoryClient:
    def __init__(self, url: str, search_timeout: float = 2.0, write_timeout: float = 60.0):
        self.url = url.rstrip("/")
        self.search_timeout = search_timeout
        self.write_timeout = write_timeout
        self._queue: queue.Queue = queue.Queue(maxsize=100)
        self._worker: threading.Thread | None = None

    # ── MCP (zustandsloses JSON-RPC über POST /mcp) ───────────
    def call(self, tool: str, arguments: dict, timeout: float) -> dict:
        req = urllib.request.Request(
            f"{self.url}/mcp", headers={"Content-Type": "application/json"},
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                             "params": {"name": tool, "arguments": arguments}}).encode())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            reply = json.load(r)
        if "error" in reply:
            raise RuntimeError(reply["error"].get("message", "MCP-Fehler"))
        result = reply.get("result") or {}
        if result.get("isError"):
            raise RuntimeError(text_of(result.get("content")) or "Tool-Fehler")
        return json.loads(result["content"][0]["text"])

    def healthy(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.url}/healthz", timeout=2) as r:
                return r.status == 200
        except (OSError, urllib.error.URLError):
            return False

    # ── Suche ─────────────────────────────────────────────────
    def recall(self, messages: list[dict]) -> list[Memory]:
        """Treffer zur letzten Nutzernachricht. Was schon im aktuellen Verlauf steht, wird nicht wiederholt."""
        query = last_user_text(messages)
        if not query or is_background_task(messages):
            return []
        try:
            res = self.call("mempalace_search", {"query": query[:QUERY_CHARS], "limit": MAX_HITS + 2,
                                                 "wing": WING, "max_distance": MAX_DISTANCE},
                            self.search_timeout)
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            log.warning("Gedächtnis-Suche fehlgeschlagen: %s", e)
            return []
        current = "\n".join(text_of(m.get("content")) for m in messages)
        hits = []
        for r in res.get("results") or []:
            text = r.get("text") or ""
            question = text.split("\n\nAssistent:", 1)[0].removeprefix("Nutzer: ").strip()
            if not text or (question and question in current):   # stammt aus diesem Gespräch
                continue
            if r.get("distance", 2) > MAX_DISTANCE:
                continue
            hits.append(Memory(text, r["distance"], r.get("filed_at") or ""))
        return hits[:MAX_HITS]

    # ── Ablage (Hintergrund, eine Schreibanfrage nach der anderen) ─
    def remember(self, messages: list[dict], answer: str, room: str) -> bool:
        """Legt Frage + Antwort ab, ohne die Antwort an den Client zu verzögern. False = übersprungen."""
        question = last_user_text(messages)
        if is_background_task(messages) or len(question) < MIN_SAVE_CHARS or not answer.strip():
            return False
        try:
            self._queue.put_nowait((room, exchange_text(question, answer.strip())))
        except queue.Full:
            log.warning("Gedächtnis-Warteschlange voll — Austausch nicht abgelegt")
            return False
        self._ensure_worker()
        return True

    def _ensure_worker(self) -> None:
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(target=self._run, name="memory-writer", daemon=True)
            self._worker.start()

    def _run(self) -> None:
        while True:
            room, content = self._queue.get()
            try:
                self.call("mempalace_add_drawer", {"wing": WING, "room": room, "content": content,
                                                   "added_by": "qwen-router"}, self.write_timeout)
            except (OSError, ValueError, KeyError, RuntimeError) as e:
                log.warning("Gedächtnis-Ablage fehlgeschlagen: %s", e)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 10.0) -> None:
        """Wartet, bis alle Ablagen geschrieben sind (für Tests und sauberes Beenden)."""
        done = threading.Event()
        threading.Thread(target=lambda: (self._queue.join(), done.set()), daemon=True).start()
        done.wait(timeout)

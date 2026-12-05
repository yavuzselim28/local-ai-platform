"""Memory via MemPalace (local service, MCP over HTTP on 127.0.0.1:8765).

  recall(messages)        → memories from earlier conversations matching the last user message
  with_memories(msgs, …)  → message list with the memories in the system message (pure function)
  remember(messages, a)   → file the exchange (question + answer) verbatim, in the background

The gateway does recall and filing itself instead of giving the models 47 MemPalace tools: local models
call tools unreliably, and the tool descriptions would lengthen every prompt.
If MemPalace is down, the gateway keeps working (short timeout, errors are only logged).
Standard library only.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass

from .routing import is_background_task, text_of

log = logging.getLogger("gateway.memory")

WING = "chats"                 # all chats of the local AI; room = target (daily/coder)
MAX_DISTANCE = 0.45            # cosine distance; measured 2026-12-02: relevant 0.22–0.31, irrelevant ≥ 0.55
MAX_HITS = 3
HIT_CHARS = 700                # per memory in the prompt
QUERY_CHARS = 250              # limit of mempalace_search
MIN_SAVE_CHARS = 12            # don't file "thanks", "ok" …
MAX_SAVE_CHARS = 20_000        # file very long answers truncated
OFF_HEADER = "X-Qwen-Memory"    # "off": neither enrich this request with memories nor file it (tests)
MEMORY_HEADER = ("Erinnerungen aus früheren Gesprächen mit dem Nutzer (automatisch gefunden). "
                 "Nutze sie nur, wenn sie zur aktuellen Frage passen; erwähne sie sonst nicht.")


def memory_wanted(headers) -> bool:
    return (headers.get(OFF_HEADER) or "").strip().lower() != "off"


def last_user_text(messages: list[dict]) -> str:
    for m in reversed(messages):
        if m.get("role") == "user":
            return text_of(m.get("content")).strip()
    return ""


@dataclass(frozen=True)
class Memory:
    text: str
    distance: float
    filed_at: str = ""


def with_memories(messages: list[dict], memories: list[Memory]) -> list[dict]:
    """New message list with a memory block in the system message; unchanged if nothing matched."""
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

    # ── MCP (stateless JSON-RPC over POST /mcp) ───────────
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

    # ── Recall ────────────────────────────────────────────────
    def recall(self, messages: list[dict]) -> list[Memory]:
        """Hits for the last user message. Anything already in the current conversation is not repeated."""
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
            if not text or (question and question in current):   # comes from this conversation
                continue
            if r.get("distance", 2) > MAX_DISTANCE:
                continue
            hits.append(Memory(text, r["distance"], r.get("filed_at") or ""))
        return hits[:MAX_HITS]

    # ── Filing (background, one write request at a time) ─
    def remember(self, messages: list[dict], answer: str, room: str) -> bool:
        """Files question + answer without delaying the answer to the client. False = skipped."""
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
                                                   "added_by": "ai-gateway"}, self.write_timeout)
            except (OSError, ValueError, KeyError, RuntimeError) as e:
                log.warning("Gedächtnis-Ablage fehlgeschlagen: %s", e)
            finally:
                self._queue.task_done()

    def flush(self, timeout: float = 10.0) -> None:
        """Waits until all filings are written (for tests and clean shutdown)."""
        done = threading.Event()
        threading.Thread(target=lambda: (self._queue.join(), done.set()), daemon=True).start()
        done.wait(timeout)

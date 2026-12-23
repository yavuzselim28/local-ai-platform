"""Memory via MemPalace (local service, MCP over HTTP on 127.0.0.1:8765).

  enrich(messages)        → message list with memory blocks in front of the user messages they were found for
  recall(messages)        → memories from earlier conversations matching the last user message
  with_memories(msgs, …)  → message list with given blocks in front of user messages (pure function)
  remember(messages, a)   → file the exchange (question + answer) verbatim, in the background

Prompt cache: mlx_lm reuses its cache only if the new prompt extends the previous one unchanged. Measured
2026-12-05 (daily, ~8k tokens history): memories in the system message, changing every turn, 19–25 s to the
first token; the same block kept on its user message in later turns 2.6 s; no memories 1.3 s. So every block is
stored per user message (BlockStore) and re-sent byte-identical in every later turn — never in the system message.

The gateway does recall and filing itself instead of giving the models 47 MemPalace tools: local models
call tools unreliably, and the tool descriptions would lengthen every prompt.
If MemPalace is down, the gateway keeps working (short timeout, errors are only logged).
Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from .routing import is_background_task, text_of

log = logging.getLogger("gateway.memory")

WING = "chats"                 # chats of the owner and of local clients without a user; room = target (daily/coder)
USER_WING_PREFIX = "chats-"    # every other Open WebUI user gets an own wing: memories never cross between users
USER_HEADER = "X-OpenWebUI-User-Id"   # sent by Open WebUI with ENABLE_FORWARD_USER_INFO_HEADERS=True
MAX_DISTANCE = 0.45            # cosine distance; measured 2026-12-02: relevant 0.22–0.31, irrelevant ≥ 0.55
MAX_HITS = 3
HIT_CHARS = 700                # per memory in the prompt
QUERY_CHARS = 250              # limit of mempalace_search
MIN_SAVE_CHARS = 12            # don't file "thanks", "ok" …
MAX_SAVE_CHARS = 20_000        # file very long answers truncated
MAX_CHAT_MEMORY_CHARS = 8_000  # all blocks of one conversation together (~2.5k tokens), then no new ones
BLOCK_TTL_S = 30 * 86400       # stored blocks older than this are dropped (chat resumed later → one slow turn)
MAX_BLOCKS = 5_000
OFF_HEADER = "X-Qwen-Memory"    # "off": neither enrich this request with memories nor file it (tests)
MEMORY_HEADER = ("[Erinnerungen aus früheren Gesprächen mit dem Nutzer — automatisch eingefügt, nicht vom Nutzer "
                 "geschrieben. Nutze sie nur, wenn sie zur Frage passen; erwähne sie sonst nicht.]")
MEMORY_FOOTER = "[Ende der Erinnerungen]"


def memory_wanted(headers) -> bool:
    return (headers.get(OFF_HEADER) or "").strip().lower() != "off"


def user_id(headers) -> str:
    """Open WebUI user id from the request, reduced to safe characters ("" = no user)."""
    return re.sub(r"[^A-Za-z0-9-]", "", headers.get(USER_HEADER) or "")[:64].strip("-")


def memory_wing(headers, owner: str = "", require_user: bool = False) -> str | None:
    """Wing for this request's memories, or None = no memory at all.

    The owner (QWEN_MEMORY_OWNER) and local clients without a user (ai-chat, scripts) share WING, so memories
    filed before the split stay reachable. Every other user gets USER_WING_PREFIX + id. require_user: requests
    without a user get no memory (several users)."""
    if not memory_wanted(headers):
        return None
    uid = user_id(headers)
    if not uid:
        return None if require_user else WING
    return WING if uid == owner else USER_WING_PREFIX + uid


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


def memory_line(m: Memory) -> str:
    return f"- ({m.filed_at[:10] or '?'}) {m.text[:HIT_CHARS]}"


def format_block(memories: list[Memory]) -> str:
    """Block put in front of a user message ("" = no memories)."""
    if not memories:
        return ""
    return "\n".join([MEMORY_HEADER, *map(memory_line, memories), MEMORY_FOOTER])


def with_memories(messages: list[dict], blocks: dict[int, str]) -> list[dict]:
    """New message list: blocks[i] in front of the content of user message i; unchanged if there is nothing."""
    if not any(blocks.values()):
        return messages
    msgs = list(messages)
    for i, block in blocks.items():
        if not block or msgs[i].get("role") != "user":
            continue
        content = msgs[i].get("content")
        if isinstance(content, list):   # text + image parts: block as an extra text part in front
            content = [{"type": "text", "text": block}, *content]
        else:
            content = f"{block}\n\n{content or ''}"
        msgs[i] = {**msgs[i], "content": content}
    return msgs


def block_key(text: str, wing: str = WING) -> str:
    """Key of a stored block. Per wing, otherwise two users asking the same question would share memories;
    WING keeps the old key so blocks stored before the split stay valid."""
    scoped = text.strip() if wing == WING else f"{wing}\0{text.strip()}"
    return hashlib.sha256(scoped.encode()).hexdigest()


class BlockStore:
    """Memory block per user message (key: hash of its text), persisted so a gateway restart keeps chats fast.
    "" is stored too: "searched, nothing found" must stay nothing in later turns."""

    def __init__(self, path: str | None, max_entries: int = MAX_BLOCKS, ttl_s: float = BLOCK_TTL_S):
        self.path, self.max_entries, self.ttl_s = path, max_entries, ttl_s
        self._lock = threading.Lock()
        self._data: dict[str, list] = {}     # key → [block, last_used]; insertion order ≈ LRU order
        if path:
            try:
                with open(path) as f:
                    self._data = {k: v for k, v in json.load(f).items() if isinstance(v, list) and len(v) == 2}
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e:
                log.warning("Gedächtnis-Blöcke nicht lesbar (%s) — beginne leer", e)

    def get(self, text: str, wing: str = WING) -> str | None:
        key = block_key(text, wing)
        with self._lock:
            entry = self._data.pop(key, None)
            if entry is None or time.time() - entry[1] > self.ttl_s:
                return None
            entry[1] = time.time()
            self._data[key] = entry          # move to the end (recently used)
            return entry[0]

    def put(self, text: str, block: str, wing: str = WING) -> None:
        key = block_key(text, wing)
        with self._lock:
            self._data.pop(key, None)
            self._data[key] = [block, time.time()]
            while len(self._data) > self.max_entries:
                del self._data[next(iter(self._data))]
            snapshot = json.dumps(self._data)
        self._save(snapshot)

    def _save(self, snapshot: str) -> None:
        if not self.path:
            return
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = f"{self.path}.tmp{threading.get_ident()}"
            with open(tmp, "w") as f:
                f.write(snapshot)
            os.replace(tmp, self.path)
        except OSError as e:   # memory must never disturb the gateway
            log.warning("Gedächtnis-Blöcke nicht gespeichert: %s", e)


def exchange_text(question: str, answer: str) -> str:
    return f"Nutzer: {question}\n\nAssistent: {answer}"[:MAX_SAVE_CHARS]


class MemoryClient:
    def __init__(self, url: str, search_timeout: float = 2.0, write_timeout: float = 60.0,
                 blocks: BlockStore | None = None):
        self.url = url.rstrip("/")
        self.blocks = blocks or BlockStore(None)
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

    # ── Enrich (cache-stable) ─────────────────────────────────
    def enrich(self, messages: list[dict], wing: str = WING) -> tuple[list[dict], int]:
        """Message list with memory blocks + number of NEW hits (for the last user message).
        Earlier user messages get exactly the block they got when they were asked; the last one gets its stored
        block (regenerate) or a new search — without hits already shown in this chat and within the chat budget."""
        if is_background_task(messages):
            return messages, 0
        users = [i for i, m in enumerate(messages) if m.get("role") == "user"]
        if not users:
            return messages, 0
        blocks: dict[int, str] = {}
        for i in users[:-1]:
            block = self.blocks.get(text_of(messages[i].get("content")), wing)
            if block:
                blocks[i] = block
        last, question = users[-1], text_of(messages[users[-1]].get("content"))
        block, new_hits = self.blocks.get(question, wing), 0
        if block is None:
            shown = "\n".join(blocks.values())
            budget = MAX_CHAT_MEMORY_CHARS - len(shown)
            chosen = []
            found = self._recall(messages, wing)
            for m in found or []:
                line = memory_line(m)
                if line in shown:
                    continue
                cost = len(line) + 1 + (len(MEMORY_HEADER) + len(MEMORY_FOOTER) + 2 if not chosen else 0)
                if cost > budget:
                    break
                chosen.append(m)
                budget -= cost
            block, new_hits = format_block(chosen), len(chosen)
            if question.strip() and found is not None:   # search failed → try again next time
                self.blocks.put(question, block, wing)
        if block:
            blocks[last] = block
        return with_memories(messages, blocks), new_hits

    # ── Recall ────────────────────────────────────────────────
    def recall(self, messages: list[dict], wing: str = WING) -> list[Memory]:
        """Hits for the last user message. Anything already in the current conversation is not repeated."""
        return self._recall(messages, wing) or []

    def _recall(self, messages: list[dict], wing: str = WING) -> list[Memory] | None:
        """Like recall, but None if the search failed."""
        query = last_user_text(messages)
        if not query or is_background_task(messages):
            return []
        try:
            res = self.call("mempalace_search", {"query": query[:QUERY_CHARS], "limit": MAX_HITS + 2,
                                                 "wing": wing, "max_distance": MAX_DISTANCE},
                            self.search_timeout)
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            log.warning("Gedächtnis-Suche fehlgeschlagen: %s", e)
            return None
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
    def remember(self, messages: list[dict], answer: str, room: str, wing: str = WING) -> bool:
        """Files question + answer without delaying the answer to the client. False = skipped."""
        question = last_user_text(messages)
        if is_background_task(messages) or len(question) < MIN_SAVE_CHARS or not answer.strip():
            return False
        try:
            self._queue.put_nowait((wing, room, exchange_text(question, answer.strip())))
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
            wing, room, content = self._queue.get()
            try:
                self.call("mempalace_add_drawer", {"wing": wing, "room": room, "content": content,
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

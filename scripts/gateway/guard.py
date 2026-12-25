"""Loop detection for streamed answers and clean stream termination (SSE).

Background: Qwen3-Coder (4-bit) sometimes keeps writing YAML forever in long Kubernetes conversations.
"""
from __future__ import annotations

import json
import time

from i18n import N_, tr

MIN_CHARS = 3000          # never report a loop below this
CHECK_EVERY = 400         # check interval in characters (used by the server)
BLOCK = 300               # length of the trailing block for verbatim repetition
BLOCK_WINDOW = 10_000     # … searched in the last N characters
BLOCK_REPEATS = 4
LINE_WINDOW = 150         # last N non-empty lines …
MIN_UNIQUE_RATIO = 0.30   # … at least this share of them distinct

LOOP_NOTE = N_("\n\n> ⚠️ *Answer ended automatically: the model was repeating itself. Ask about a specific part to "
               "continue.*")      # translated when it is shown


def detect_loop(text: str) -> str | None:
    """Reason string on a loop, otherwise None. One of two signals is enough:
    - the last block occurs ≥ BLOCK_REPEATS× within the last BLOCK_WINDOW characters (verbatim repetition)
    - fewer than MIN_UNIQUE_RATIO of the last LINE_WINDOW lines are distinct (variants of the same blocks)
    Calibration (2026-11-29): clean answers 42–100 % distinct lines, loops 9–26 %."""
    if len(text) < MIN_CHARS:
        return None
    block = text[-BLOCK:]
    if block.strip() and text[-BLOCK_WINDOW:].count(block) >= BLOCK_REPEATS:
        return tr("a block repeats")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][-LINE_WINDOW:]
    if len(lines) >= LINE_WINDOW:
        ratio = len(set(lines)) / len(lines)
        if ratio < MIN_UNIQUE_RATIO:
            return tr("only {ratio:.0%} distinct lines", ratio=ratio)
    return None


def closing_events(content_so_far: str, model: str, note: str) -> bytes:
    """SSE events that end a stream cleanly: close an open code block, note, finish, [DONE]."""
    text = ("\n```" if content_so_far.count("```") % 2 else "") + note
    base = {"id": "ai-gateway", "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
    events = [{**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
              {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
    return b"".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n".encode() for e in events) + b"data: [DONE]\n\n"


def first_token_kind(sse_line: str) -> str | None:
    """"answer", "thinking" or None — which kind of token this SSE event carries (for time to first token).
    Tool calls count as an answer: they are also what Open WebUI is waiting for."""
    line = sse_line.strip()
    if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
        return None
    try:
        delta = (json.loads(line[5:]).get("choices") or [{}])[0].get("delta") or {}
    except (ValueError, AttributeError, IndexError):
        return None
    if delta.get("content") or delta.get("tool_calls"):
        return "answer"
    if delta.get("reasoning") or delta.get("reasoning_content"):
        return "thinking"
    return None


def reasoning_delta(sse_line: str) -> str:
    """Reasoning text of an SSE 'data:' event ('' for anything else)."""
    line = sse_line.strip()
    if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
        return ""
    try:
        delta = (json.loads(line[5:]).get("choices") or [{}])[0].get("delta") or {}
        return delta.get("reasoning") or delta.get("reasoning_content") or ""
    except (ValueError, AttributeError, IndexError):
        return ""


def content_delta(sse_line: str) -> str:
    """Text content of an SSE 'data:' event ('' for anything else)."""
    line = sse_line.strip()
    if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
        return ""
    try:
        choices = json.loads(line[5:]).get("choices") or [{}]
        return choices[0].get("delta", {}).get("content") or ""
    except (ValueError, AttributeError, IndexError):
        return ""

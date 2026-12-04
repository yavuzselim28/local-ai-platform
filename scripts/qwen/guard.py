"""Schleifenerkennung für gestreamte Antworten und sauberer Stream-Abschluss (SSE).

Hintergrund: Qwen3-Coder (4-bit) schreibt bei langen Kubernetes-Gesprächen teils endlos YAML weiter.
"""
from __future__ import annotations

import json
import time

MIN_CHARS = 3000          # darunter nie eine Schleife melden
CHECK_EVERY = 400         # Prüfintervall in Zeichen (vom Server genutzt)
BLOCK = 300               # Länge des Endblocks für wörtliche Wiederholung
BLOCK_WINDOW = 10_000     # … gesucht in den letzten N Zeichen
BLOCK_REPEATS = 4
LINE_WINDOW = 150         # letzte N nicht-leere Zeilen …
MIN_UNIQUE_RATIO = 0.30   # … davon mindestens so viel Anteil verschieden

LOOP_NOTE = "\n\n> ⚠️ *Antwort automatisch beendet: Das Modell hat sich wiederholt. Frag gezielter nach einem Teil weiter.*"


def detect_loop(text: str) -> str | None:
    """Grund-String bei Schleife, sonst None. Eines von zwei Signalen reicht:
    - der letzte Block steht in den letzten BLOCK_WINDOW Zeichen ≥ BLOCK_REPEATS× (wörtliche Wiederholung)
    - von den letzten LINE_WINDOW Zeilen sind < MIN_UNIQUE_RATIO verschieden (Varianten derselben Blöcke)
    Kalibrierung (29.11.2026): saubere Antworten 42–100 % verschiedene Zeilen, Schleifen 9–26 %."""
    if len(text) < MIN_CHARS:
        return None
    block = text[-BLOCK:]
    if block.strip() and text[-BLOCK_WINDOW:].count(block) >= BLOCK_REPEATS:
        return "Block wiederholt sich"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()][-LINE_WINDOW:]
    if len(lines) >= LINE_WINDOW:
        ratio = len(set(lines)) / len(lines)
        if ratio < MIN_UNIQUE_RATIO:
            return f"nur {ratio:.0%} verschiedene Zeilen"
    return None


def closing_events(content_so_far: str, model: str, note: str) -> bytes:
    """SSE-Events, die einen Stream sauber beenden: offenen Codeblock schließen, Hinweis, finish, [DONE]."""
    text = ("\n```" if content_so_far.count("```") % 2 else "") + note
    base = {"id": "qwen-router", "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
    events = [{**base, "choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]},
              {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]
    return b"".join(f"data: {json.dumps(e, ensure_ascii=False)}\n\n".encode() for e in events) + b"data: [DONE]\n\n"


def first_token_kind(sse_line: str) -> str | None:
    """"answer", "thinking" oder None — welche Art Token dieses SSE-Event trägt (für die Zeit bis zum ersten Wort).
    Tool-Aufrufe zählen als Antwort: Auch sie sind das, worauf Open WebUI wartet."""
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
    """Denktext eines SSE-'data:'-Events ('' für alles andere)."""
    line = sse_line.strip()
    if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
        return ""
    try:
        delta = (json.loads(line[5:]).get("choices") or [{}])[0].get("delta") or {}
        return delta.get("reasoning") or delta.get("reasoning_content") or ""
    except (ValueError, AttributeError, IndexError):
        return ""


def content_delta(sse_line: str) -> str:
    """Text-Inhalt eines SSE-'data:'-Events ('' für alles andere)."""
    line = sse_line.strip()
    if not line.startswith("data:") or line[5:].strip() in ("", "[DONE]"):
        return ""
    try:
        choices = json.loads(line[5:]).get("choices") or [{}]
        return choices[0].get("delta", {}).get("content") or ""
    except (ValueError, AttributeError, IndexError):
        return ""

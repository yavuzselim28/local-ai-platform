"""Pass the answer of a model on to the client: line by line, with loop guard, thinking budget and time measurement."""
from __future__ import annotations

import http.client
import io
import json
import logging
import time

from i18n import tr

from . import config
from .guard import CHECK_EVERY, LOOP_NOTE, closing_events, content_delta, detect_loop, first_token_kind, reasoning_delta
from .policies import TRIAGE_MARKER, TRIAGE_PEEK_CHARS

log = logging.getLogger("gateway.stream")


def post(target: str, body: dict) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """Chat request to a model; returns the connection (closing it later stops generation) and the response."""
    conn = http.client.HTTPConnection(config.MODEL_HOST, config.TARGETS[target].port, timeout=config.UPSTREAM_TIMEOUT_S)
    conn.request("POST", "/v1/chat/completions", body=json.dumps(body),
                 headers={"Content-Type": "application/json", "Authorization": "Bearer local"})
    return conn, conn.getresponse()


class Replay:
    """Pass an already read error response through again (for relay_body)."""
    def __init__(self, raw: bytes):
        self._buf = io.BytesIO(raw)

    def read1(self, n: int) -> bytes:
        return self._buf.read(n)


def relay_stream(out, resp, target: str, model: str, timing: dict | None = None,
                 t0: float = 0.0, on_first_token=None, think_budget_s: float = 0.0) -> tuple[str, bool]:
    """Passes the stream through. With think_budget_s: if the model thinks longer, cut BEFORE passing it on
    (timing["think_cut"], timing["reasoning"]) — the caller then lets it answer without thinking."""
    content, checked_at = "", 0
    timing = timing if timing is not None else {}
    think_start, reasoning = None, ""
    for raw in resp:
        line = raw.decode("utf-8", "replace")
        if think_budget_s > 0 and timing.get("answer_s") is None:
            piece = reasoning_delta(line)
            if piece:
                think_start = think_start or time.time()
                reasoning += piece
                if time.time() - think_start > think_budget_s:
                    out.flush()
                    timing["think_cut"], timing["reasoning"] = True, reasoning
                    return content, False
        out.write(raw)
        if timing.get("answer_s") is None:
            kind = first_token_kind(line)
            if kind:
                now = round(time.time() - t0, 2)
                if timing.get("ttft_s") is None:
                    timing["ttft_s"] = now
                    if on_first_token:
                        on_first_token()
                if kind == "answer":
                    timing["answer_s"] = now
        content += content_delta(line)
        if raw in (b"\n", b"\r\n"):  # end of an SSE event → flush and check
            out.flush()
            if len(content) - checked_at >= CHECK_EVERY:
                checked_at = len(content)
                reason = detect_loop(content)
                if reason:
                    log.warning(tr("⚠️ Loop detected in %s (%s, %d characters) → stopped"), target, reason, len(content))
                    out.write(closing_events(content, model, LOOP_NOTE))
                    out.flush()
                    return content, True
    out.flush()
    return content, False


def triage_peek(resp) -> tuple[str, list[bytes]]:
    """Reads the start of the no-thinking answer until it is clear: direct answer (incl. tool call) or "[DENKEN]".
    Returns the decision and the lines already read (passed through unchanged on "direkt")."""
    buffered, text = [], ""
    for raw in resp:
        buffered.append(raw)
        line = raw.decode("utf-8", "replace")
        if first_token_kind(line) == "answer" and '"tool_calls"' in line:
            return "werkzeug", buffered
        text += content_delta(line)
        if len(text.strip()) >= TRIAGE_PEEK_CHARS:
            break
    return ("denken" if text.lstrip().startswith(TRIAGE_MARKER) else "direkt"), buffered


def relay_body(out, resp) -> str:
    chunks = []
    while chunk := resp.read1(8192):
        chunks.append(chunk)
        out.write(chunk)
    out.flush()
    try:
        return json.loads(b"".join(chunks))["choices"][0]["message"].get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError):
        return ""

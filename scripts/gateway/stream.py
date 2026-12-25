"""Pass the answer of a model on to the client: line by line, with loop guard, thinking budget and time measurement."""
from __future__ import annotations

import http.client
import io
import json
import logging
import time
from contextlib import contextmanager

from i18n import tr

from . import config
from .guard import CHECK_EVERY, LOOP_NOTE, closing_events, content_delta, detect_loop, first_token_kind, reasoning_delta
from .policies import TRIAGE_MARKER, TRIAGE_PEEK_CHARS

log = logging.getLogger("gateway.stream")


class UpstreamError(Exception):
    """The model failed, not the client. content: what of its answer has already been passed on."""

    def __init__(self, why: str, content: str = ""):
        super().__init__(why)
        self.content = content


@contextmanager
def upstream():
    """Around everything that talks to a model: a reset connection there must not look like a client that went away."""
    try:
        yield
    except (OSError, http.client.HTTPException) as e:
        raise UpstreamError(str(e) or type(e).__name__) from e


def lines(resp):
    """The lines of a response; an error while reading them is one of the model."""
    source = iter(resp)
    while True:
        with upstream():
            raw = next(source, None)
        if raw is None:
            return
        yield raw


def connect(target: str) -> http.client.HTTPConnection:
    return http.client.HTTPConnection(config.MODEL_HOST, config.TARGETS[target].port, timeout=config.UPSTREAM_TIMEOUT_S)


def post(conn: http.client.HTTPConnection, body: dict) -> http.client.HTTPResponse:
    """Chat request to a model; closing the connection later stops generation."""
    with upstream():
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body),
                     headers={"Content-Type": "application/json", "Authorization": "Bearer local"})
        return conn.getresponse()


class Replay:
    """Pass an already read error response through again (for relay_body)."""
    def __init__(self, raw: bytes):
        self._buf = io.BytesIO(raw)

    def read1(self, n: int) -> bytes:
        return self._buf.read(n)


def relay_stream(out, resp, target: str, model: str, timing: dict | None = None,
                 t0: float = 0.0, on_first_token=None, think_budget_s: float = 0.0) -> tuple[str, bool]:
    """Passes the stream through. With think_budget_s: if the model thinks longer, cut BEFORE passing it on
    (timing["think_cut"], timing["reasoning"]) — the caller then lets it answer without thinking.
    UpstreamError if the model breaks off: only an answer that ends with [DONE] is complete."""
    content, checked_at, done = "", 0, False
    timing = timing if timing is not None else {}
    think_start, reasoning = None, ""
    source = lines(resp)
    while True:
        try:
            raw = next(source, None)
        except UpstreamError as e:
            if done:            # nothing is missing
                break
            raise UpstreamError(str(e), content) from e
        if raw is None:
            break
        line = raw.decode("utf-8", "replace")
        done = done or line.replace(" ", "").strip() == "data:[DONE]"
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
            if done:            # do not wait for the model to close the connection
                break
            if len(content) - checked_at >= CHECK_EVERY:
                checked_at = len(content)
                reason = detect_loop(content)
                if reason:
                    log.warning(tr("⚠️ Loop detected in %s (%s, %d characters) → stopped"), target, reason, len(content))
                    out.write(closing_events(content, model, LOOP_NOTE))
                    out.flush()
                    return content, True
    out.flush()
    if not done:
        raise UpstreamError(tr("the answer broke off"), content)
    return content, False


def triage_peek(resp) -> tuple[str, list[bytes]]:
    """Reads the start of the no-thinking answer until it is clear: direct answer (incl. tool call) or "[DENKEN]".
    Returns the decision and the lines already read (passed through unchanged on "direkt")."""
    buffered, text = [], ""
    for raw in lines(resp):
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
    while True:
        with upstream():
            chunk = resp.read1(8192)
        if not chunk:
            break
        chunks.append(chunk)
        out.write(chunk)
    out.flush()
    try:
        return json.loads(b"".join(chunks))["choices"][0]["message"].get("content") or ""
    except (ValueError, KeyError, IndexError, TypeError):
        return ""

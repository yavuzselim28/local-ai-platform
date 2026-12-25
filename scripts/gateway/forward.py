"""One chat request to a model and its answer back to the client: triage, watchdog, thinking budget, clean ending."""
from __future__ import annotations

import itertools
import logging
import time

from i18n import N_, tr

from . import config
from .guard import closing_events
from .policies import after_think_cut
from .stream import UpstreamError, answer_text, connect, lines, post, relay_stream, triage_peek, upstream
from .watchdog import FRIENDLY, is_dead_reply

log = logging.getLogger("gateway.forward")

TRIAGE_LOG = {"direkt": N_("direct (without thinking)"), "werkzeug": N_("searches/uses a tool (without thinking)"),
              "netz": N_("safety net → thinks first"), "denken": N_("thinks first")}


class Forwarder:
    """Writes to the client through `http`, the request handler."""

    def __init__(self, http, watchdog=None):
        self.http, self.wfile, self.watchdog = http, http.wfile, watchdog
        self.open: list = []        # every connection to a model, closed at the end whatever happened

    def _post(self, target: str, body: dict):
        conn = connect(target)
        self.open.append(conn)
        return conn, post(conn, body)

    def run(self, target: str, body: dict, stream: bool, memory_state: str = "off",
            t0: float | None = None, on_first_token=None, triage_body: dict | None = None,
            careful: bool = False) -> dict:
        """Forwards and returns statistics fields plus the answer text ("answer"). Flow:
        triage (optional) → request to the model → watchdog on a hung Daily → headers → stream with thinking budget.
        Errors after the answer has started end the stream cleanly (instead of writing a second HTTP response)."""
        # ttft_s: first visible token (reasoning included), answer_s: first answer token — both from arrival at the gateway
        result = {"chars": 0, "loop_guard": False, "status": None, "error": None, "answer": "",
                  "ttft_s": None, "answer_s": None}
        t0 = t0 or time.time()
        headers_sent, raw = False, None      # raw: the whole response, unless it is a stream
        try:
            picked = self._triage(target, triage_body, careful, result) if triage_body is not None else None
            if picked:
                conn, resp, content_type = picked
            else:
                conn, resp = self._post(target, body)
                result["status"] = resp.status
                content_type = resp.getheader("Content-Type", "application/json")
                if resp.status != 200 or not stream:      # read before the headers go out: an error is still a 502 then
                    with upstream():
                        raw = resp.read()
                    if self._daily_dead(target, resp.status, raw, result):
                        return result
                    if resp.status == 200:
                        result["answer"] = answer_text(raw)
            self._send_headers(result["status"], content_type, target, memory_state)
            headers_sent = True
            if raw is None:
                result["answer"] = self._stream_with_budget(conn, resp, target, body, result, t0, on_first_token)
            else:
                self.wfile.write(raw)
                self.wfile.flush()
            result["chars"] = len(result["answer"])
        except UpstreamError as e:
            result["chars"] = len(e.content)
            self._fail(target, e, result, headers_sent, stream, e.content, body["model"])
        except OSError:              # everything else is writing to the client
            log.info(tr("the client closed the connection"))
            result["error"] = "client_closed"
        finally:
            result.pop("reasoning", None)
            for c in self.open:
                c.close()  # on client abort/loop also close the connection to the model → generation stops
        return result

    def _triage(self, target: str, triage_body: dict, careful: bool, result: dict):
        """Ask without thinking first. If the model answers directly or calls a tool → (conn, resp, content_type)
        to pass through; if it needs thinking (or the safety net applies) → None."""
        tconn, tresp = self._post(target, triage_body)
        decision, buffered = triage_peek(tresp) if tresp.status == 200 else ("denken", [])
        if decision == "direkt" and careful:   # safety net: current state / numbers → thorough path
            decision = "netz"
        result["triage"] = decision
        log.info("🧭 Triage: %s", tr(TRIAGE_LOG[decision]))
        if decision in ("direkt", "werkzeug"):
            result["status"] = 200
            return tconn, itertools.chain(buffered, lines(tresp)), tresp.getheader("Content-Type")
        tconn.close()   # stop generation; same question with thinking
        return None

    def _daily_dead(self, target: str, status: int, raw: bytes, result: dict) -> bool:
        """Is Daily hung (generation thread died)? Then trigger the watchdog and send an understandable 503."""
        if target != "daily" or not is_dead_reply(status, raw):
            return False
        result["error"], result["status"] = "daily_dead", 503      # what the client gets
        if self.watchdog:
            self.watchdog.report_dead()
        self.http.send_json(503, {"error": {"message": tr(FRIENDLY), "type": "daily_restarting"}})
        return True

    def _send_headers(self, status: int, content_type: str | None, target: str, memory_state: str) -> None:
        self.http.send_response(status)
        self.http.send_header("Content-Type", content_type or "text/event-stream")
        self.http.send_header("X-Qwen-Route", target)
        self.http.send_header("X-Qwen-Memory", memory_state)   # shows whether memory was active for this request
        self.http.end_headers()

    def _stream_with_budget(self, conn, resp, target: str, body: dict, result: dict, t0: float, on_first_token) -> str:
        """Pass the stream through; if the thinking budget runs out, let the model answer directly without thinking."""
        content, result["loop_guard"] = relay_stream(self.wfile, resp, target, body["model"], result, t0,
                                                     on_first_token, config.think_budget_s())
        if result.pop("think_cut", False):
            reasoning = result.pop("reasoning", "")
            log.warning(tr("⏱  Thinking budget (%.0f s) used up by %s → answers directly now (%d characters of reasoning)"),
                        config.think_budget_s(), target, len(reasoning))
            result["think_capped"] = True
            conn.close()   # stop the first generation
            try:
                conn, resp = self._post(target, after_think_cut(body, reasoning))
                if resp.status != 200:   # the client already has 200 and part of the stream: end it readably
                    self._second_request_failed(target, resp, body["model"], content, result)
                    return content
                more, result["loop_guard"] = relay_stream(self.wfile, resp, target, body["model"], result, t0)
            except UpstreamError as e:
                raise UpstreamError(str(e), content + e.content) from e
            content += more
        return content

    def _second_request_failed(self, target: str, resp, model: str, content: str, result: dict) -> None:
        """result["error"] keeps the exchange out of the memory and shows it in the statistics."""
        with upstream():
            raw = resp.read()
        dead = target == "daily" and is_dead_reply(resp.status, raw)
        result["error"] = "daily_dead" if dead else tr("HTTP {status} after the thinking budget", status=resp.status)
        log.error(tr("Error from %s after the thinking budget: HTTP %d %s"), target, resp.status, raw[:200])
        if dead and self.watchdog:
            self.watchdog.report_dead()
        note = tr(FRIENDLY) if dead else tr("{target} could not answer after thinking (HTTP {status}). Please send it again.",
                                        target=target, status=resp.status)
        self.wfile.write(closing_events(content, model, f"\n\n> ⚠️ *{note}*"))
        self.wfile.flush()

    def _fail(self, target: str, e: UpstreamError, result: dict, headers_sent: bool, stream: bool, content: str,
              model: str) -> None:
        log.error(tr("Error from %s: %s"), target, e)
        result["error"] = str(e)[:120]
        try:
            if not headers_sent:
                result["status"] = 502
                self.http.send_json(502, {"error": {"message": f"{target}: {e}"}})
            elif stream:
                note = tr("\n\n> ⚠️ *Connection to {target} lost: {e}*", target=target, e=e)
                self.wfile.write(closing_events(content, model, note))
                self.wfile.flush()
        except OSError:
            pass

"""AI gateway: OpenAI-compatible endpoint in front of the local models (orchestration only).

  GET  /v1/models            → qwen-auto, qwen-fast, qwen-coder (qwen-daily, qwen-vision hidden but usable)
  GET  /health               → reachability of Daily/Coder/Vision/memory, state of the on-demand models
  POST /v1/chat/completions  → choose_target → prepare_request → Daily (:8081) / Coder (:8082) / Vision (:8084)
  POST /layout-parsing       → text recognition for Open WebUI (scanned PDFs, images) via the vision model (ocr.py)

Flow of a request: pick target (routing) → start on-demand model if needed (coder) → fallback if target offline →
rewrite request (policies) → memory blocks (memory) → triage / forward, streams with loop guard and thinking
budget (guard) → file the exchange (memory, background) → statistics (stats).
Standard library only; deliberately no framework for a local single-user service.
"""
from __future__ import annotations

import argparse
import http.client
import itertools
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from i18n import N_, tr

from . import config
from .auth import KeyRing
from .coder import OnDemandModel, make_rivals
from .guard import (CHECK_EVERY, LOOP_NOTE, closing_events, content_delta, detect_loop, first_token_kind,
                    reasoning_delta)
from .memory import WING, BlockStore, MemoryClient, memory_wing
from .ocr import layout_parsing
from .policies import (TRIAGE_MARKER, TRIAGE_PEEK_CHARS, after_think_cut, needs_care, prepare_request,
                       triage_request)
from .priority import PrefillGate
from .routing import choose_target, text_of
from .stats import StatsWriter
from .upstream import is_up, target_up
from .watchdog import FRIENDLY, DailyWatchdog, is_dead_reply

log = logging.getLogger("gateway.server")


@dataclass
class App:
    stats: StatsWriter
    coder: OnDemandModel | None = None
    vision: OnDemandModel | None = None

    def manager(self, target: str) -> OnDemandModel | None:
        return {"coder": self.coder, "vision": self.vision}.get(target)
    memory: MemoryClient | None = None
    started: float = field(default_factory=time.time)
    gate: PrefillGate = field(default_factory=PrefillGate)   # chats take priority over background tasks
    watchdog: DailyWatchdog | None = None                   # restarts a hung Daily (production only)
    keys: KeyRing = field(default_factory=KeyRing)          # no keys = no key needed (config.key_ring)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close the connection after every response → streaming without Content-Length
    server: "GatewayServer"

    def log_message(self, *args) -> None:  # own logging instead of the access log
        pass

    @property
    def app(self) -> App:
        return self.server.app

    def send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        """True if no key is configured or the request carries it; otherwise answers 401 itself."""
        if not self.app.keys.required:
            return True
        scheme, _, given = (self.headers.get("Authorization") or "").strip().partition(" ")
        if scheme.lower() in ("bearer", "token") and given.strip() and self.app.keys.valid(given.strip()):
            return True
        log.warning(tr("Request without a valid key refused: %s %s from %s"), self.command, self.path,
                    self.client_address[0])
        self.send_json(401, {"error": {"message": "invalid or missing API key", "type": "invalid_request_error",
                                       "code": "invalid_api_key"}})
        return False

    # ── GET ───────────────────────────────────────────────────
    def do_GET(self) -> None:
        path = self.path.rstrip("/")
        if path in ("/v1/models", "/models"):
            if not self._authorized():
                return
            now = int(time.time())
            self.send_json(200, {"object": "list", "data": [
                {"id": mid, "object": "model", "created": now, "owned_by": "local", "meta": {"description": desc}}
                for mid, (_, desc) in config.PUBLIC_MODELS.items() if mid not in config.HIDDEN_MODELS]})
        elif path in ("/health", ""):
            coder, vision, memory = self.app.coder, self.app.vision, self.app.memory
            self.send_json(200, {"daily": is_up(config.DAILY.port), "coder": is_up(config.CODER.port),
                                 "coder_state": coder.state() if coder else tr("not managed"),
                                 "vision": target_up("vision"),
                                 "vision_state": vision.state() if vision else tr("not managed"),
                                 "memory": memory.healthy() if memory else None})
        else:
            self.send_json(404, {"error": "not found"})

    # ── POST ──────────────────────────────────────────────────
    def do_POST(self) -> None:
        t0 = time.time()
        if not self._authorized():
            return
        if self.path.rstrip("/") == "/layout-parsing":
            return self._ocr(t0)
        if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
            return self.send_json(404, {"error": "not found"})
        body = self._read_json()
        if body is None:
            return

        requested = body.get("model", "qwen-auto")
        target, how = choose_target(body)
        wanted = target
        held = self.app.manager(target)   # on-demand model (Coder/Vision): keeps it loaded during the request
        if held:
            held.begin()           # BEFORE ensure_up: otherwise the idle watchdog could unload the model in between
        try:                       # directly after begin(): whatever fails below, end() follows
            up = True
            if held:
                try:
                    up = held.ensure_up()   # False: do not use it, even if it still answers (it may be on its way down)
                except Exception:  # e.g. the server program is missing: go on as if it were offline
                    log.exception(tr("❌ %s: start failed"), target)
                    up = False
            target = self._available_target(target, up)
            if target is None:
                msg = (tr("Image model (qwen-vision) not available: the start failed, or the coder is still working and "
                          "needs the memory — log: ~/Library/Logs/mlxvlm-vision.log")
                       if wanted == "vision" else tr("Neither Daily nor Coder is running — start ai models mlx"))
                return self.send_json(503, {"error": {"message": msg}})
            if target != wanted:   # answered by the other model: hold that one instead
                if held:
                    held.end()
                held = self.app.manager(target)
                if held and not held.join():
                    held = None    # it is being unloaded right now
                    return self.send_json(503, {"error": {"message": tr("The model is being switched right now — please send it again")}})
            wing = memory_wing(self.headers, config.memory_owner(), config.memory_require_user())
            memory = self.app.memory if wing else None
            msgs = body.get("messages") or []
            last_user_i = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
            # If tool results already follow the question (web search), the model has fresh data → no safety net
            fresh_data = any(m.get("role") == "tool" for m in msgs[last_user_i + 1:])
            careful = (last_user_i >= 0 and not fresh_data
                       and needs_care(text_of(msgs[last_user_i].get("content"))))
            # qwen-fast never thinks — except for questions about the current state ("lebt … noch?"): answered from
            # memory without thinking they were out of date (2026-12-23). The thinking path searches first.
            fast_safety = requested in config.NO_THINKING_MODELS and how != "aufgabe" and careful
            thinking = how != "aufgabe" and (requested not in config.NO_THINKING_MODELS or fast_safety)
            if fast_safety:
                log.info(tr("🧭 %s: question about the current state → thinks first (safety net)"), requested)
            prepared = prepare_request(body, target, config.coder_tools_enabled(), thinking=thinking)
            new_hits = 0
            if memory:   # after prepare: blocks go to the user messages as the model sees them
                prepared.body["messages"], new_hits = memory.enrich(prepared.body.get("messages") or [], wing)
            stream = bool(prepared.body.get("stream"))
            log.info("%s → %s (%s, stream=%s, msgs=%d, tools=%d%s%s%s)", requested, target, how, stream,
                     len(prepared.body.get("messages") or []), len(prepared.body.get("tools") or []),
                     tr(", {tools_stripped} tools removed", tools_stripped=prepared.tools_stripped) if prepared.tools_stripped else "",
                     tr(", {new_hits} memories", new_hits=new_hits) if new_hits else "",
                     tr(", memory {wing}", wing=wing) if wing and wing != WING else "")
            # Self-assessment (qwen-auto → Daily, streamed only): first ask without thinking whether thinking is needed.
            # Also for research follow-ups in image chats: without it every search round thought first (2026-12-08:
            # 6 rounds, 5.5 min, budget hit twice; triaged tool rounds take ~4 s)
            triage = (triage_request(prepared.body) if how in ("auto", "recherche") and target == "daily" and stream
                      and thinking
                      and config.auto_triage() else None)
            prep_s = round(time.time() - t0, 2)   # memory recall + model start if needed, before the model computes
            waited = None
            if how == "aufgabe":
                waited = round(self.app.gate.wait_turn(), 2)
                if waited > self.app.gate.grace_s + 0.5:
                    log.info(tr("⏸  Background task held back for %.1f s (a chat had priority)"), waited)
                result = self._forward(target, prepared.body, stream, "on" if memory else "off", t0)
            else:
                self.app.gate.enter()
                gate_open = [True]
                def first_token() -> None:   # release waiting tasks at the first token (or at the end at the latest)
                    if gate_open[0]:
                        gate_open[0] = False
                        self.app.gate.leave()
                try:
                    result = self._forward(target, prepared.body, stream, "on" if memory else "off", t0, first_token,
                                           triage, careful)
                finally:
                    first_token()
            answer = result.pop("answer")
            saved = bool(memory and result["status"] == 200 and not result["error"] and not result["loop_guard"]
                         and memory.remember(body.get("messages") or [], answer, target, wing))
            self.app.stats.write(event="request", model=requested, target=target, how=how, stream=stream,
                                 msgs=len(body.get("messages") or []), tools_stripped=bool(prepared.tools_stripped),
                                 memory="on" if memory else "off", memory_hits=new_hits, memory_saved=saved,
                                 seconds=round(time.time() - t0, 2), prep_s=prep_s,
                                 **({"deferred_s": waited} if waited is not None else {}),
                                 **({"fast_safety": True} if fast_safety else {}), **result)
        finally:
            if held:
                held.end()

    def _ocr(self, t0: float) -> None:
        """Open WebUI sends scanned PDFs/images to be transcribed (engine "PaddleOCR-vl")."""
        payload = self._read_json(config.MAX_OCR_BODY_BYTES)
        if payload is None:
            return
        vision = self.app.vision
        if vision:
            vision.begin()
        try:
            def ensure_vision() -> bool:
                return vision.ensure_up() if vision else target_up("vision")
            answer, info = layout_parsing(payload, ensure_vision)
            log.info(tr("📄 Text recognition: %d page(s), %d of them by the image model (%.0f s)"), info["pages"],
                     info["ocr_pages"], time.time() - t0)
            self.send_json(200, answer)
            self.app.stats.write(event="ocr", seconds=round(time.time() - t0, 2), **info)
        except Exception as e:  # Open WebUI shows the message as the document content
            log.error(tr("❌ Text recognition failed: %s"), e)
            self.send_json(500, {"errorCode": 1, "errorMsg": str(e)[:300]})
            self.app.stats.write(event="ocr", seconds=round(time.time() - t0, 2), error=str(e)[:120])
        finally:
            if vision:
                vision.end()

    def _read_json(self, max_bytes: int = config.MAX_BODY_BYTES) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            self.send_json(400, {"error": "invalid Content-Length"})
            return None
        if length > max_bytes:
            self.send_json(413, {"error": f"request body too large (max {max_bytes // 1_000_000} MB)"})
            return None
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            self.send_json(400, {"error": "invalid json"})
            return None
        if not isinstance(body, dict):
            self.send_json(400, {"error": "json object expected"})
            return None
        return body

    @staticmethod
    def _available_target(target: str, usable: bool = True) -> str | None:
        if usable and target_up(target):
            return target
        if target == "vision":   # no fallback: Daily/Coder reject images
            return None
        other = "coder" if target == "daily" else "daily"
        if target_up(other):
            log.warning("%s offline → %s", target, other)
            return other
        return None

    def _forward(self, target: str, body: dict, stream: bool, memory_state: str = "off",
                 t0: float | None = None, on_first_token=None, triage_body: dict | None = None,
                 careful: bool = False) -> dict:
        """Forwards and returns statistics fields plus the answer text ("answer"). Flow:
        triage (optional) → request to the model → watchdog on a hung Daily → headers → stream with thinking budget.
        Errors after the answer has started end the stream cleanly (instead of writing a second HTTP response)."""
        # ttft_s: first visible token (reasoning included), answer_s: first answer token — both from arrival at the gateway
        result = {"chars": 0, "loop_guard": False, "status": None, "error": None, "answer": "",
                  "ttft_s": None, "answer_s": None}
        t0 = t0 or time.time()
        conn, headers_sent, content = None, False, ""
        try:
            picked = self._triage(target, triage_body, careful, result) if triage_body is not None else None
            if picked:
                conn, resp, content_type = picked
            else:
                conn, resp = _post(target, body)
                result["status"] = resp.status
                content_type = resp.getheader("Content-Type", "application/json")
                if resp.status != 200:
                    raw = resp.read()
                    if self._daily_dead(target, resp.status, raw, result):
                        return result
                    resp = _Replay(raw)
            self._send_headers(result["status"], content_type, target, memory_state)
            headers_sent = True
            if stream and result["status"] == 200:
                conn, content = self._stream_with_budget(conn, resp, target, body, result, t0, on_first_token)
                result["answer"] = content
            else:
                result["answer"] = self._relay_body(resp)
            result["chars"] = len(result["answer"])
        except (BrokenPipeError, ConnectionResetError):
            log.info(tr("the client closed the connection"))
            result["error"] = "client_closed"
        except OSError as e:
            self._fail(target, e, result, headers_sent, stream, content, body["model"])
        finally:
            if conn:
                conn.close()  # on client abort/loop also close the connection to the model → generation stops
        return result

    def _triage(self, target: str, triage_body: dict, careful: bool, result: dict):
        """Ask without thinking first. If the model answers directly or calls a tool → (conn, resp, content_type)
        to pass through; if it needs thinking (or the safety net applies) → None."""
        tconn, tresp = _post(target, triage_body)
        decision, buffered = self._triage_peek(tresp) if tresp.status == 200 else ("denken", [])
        if decision == "direkt" and careful:   # safety net: current state / numbers → thorough path
            decision = "netz"
        result["triage"] = decision
        log.info("🧭 Triage: %s", tr(TRIAGE_LOG[decision]))
        if decision in ("direkt", "werkzeug"):
            result["status"] = 200
            return tconn, itertools.chain(buffered, tresp), tresp.getheader("Content-Type")
        tconn.close()   # stop generation; same question with thinking
        return None

    def _daily_dead(self, target: str, status: int, raw: bytes, result: dict) -> bool:
        """Is Daily hung (generation thread died)? Then trigger the watchdog and send an understandable 503."""
        if target != "daily" or not is_dead_reply(status, raw):
            return False
        result["error"] = "daily_dead"
        if self.app.watchdog:
            self.app.watchdog.report_dead()
        self.send_json(503, {"error": {"message": tr(FRIENDLY), "type": "daily_restarting"}})
        return True

    def _send_headers(self, status: int, content_type: str | None, target: str, memory_state: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type or "text/event-stream")
        self.send_header("X-Qwen-Route", target)
        self.send_header("X-Qwen-Memory", memory_state)   # shows whether memory was active for this request
        self.end_headers()

    def _stream_with_budget(self, conn, resp, target: str, body: dict, result: dict, t0: float, on_first_token):
        """Pass the stream through; if the thinking budget runs out, let the model answer directly without thinking.
        Returns the (possibly new) connection and the answer text."""
        content, result["loop_guard"] = self._relay_stream(resp, target, body["model"], result, t0,
                                                           on_first_token, config.think_budget_s())
        if result.pop("think_cut", False):
            reasoning = result.pop("reasoning", "")
            log.warning(tr("⏱  Thinking budget (%.0f s) used up by %s → answers directly now (%d characters of reasoning)"),
                        config.think_budget_s(), target, len(reasoning))
            result["think_capped"] = True
            conn.close()   # stop the first generation
            conn, resp = _post(target, after_think_cut(body, reasoning))
            if resp.status != 200:   # the client already has 200 and part of the stream: end it readably
                self._second_request_failed(target, resp, body["model"], content, result)
                return conn, content
            more, result["loop_guard"] = self._relay_stream(resp, target, body["model"], result, t0)
            content += more
        result.pop("reasoning", None)
        return conn, content

    def _second_request_failed(self, target: str, resp, model: str, content: str, result: dict) -> None:
        """result["error"] keeps the exchange out of the memory and shows it in the statistics."""
        raw = resp.read()
        dead = target == "daily" and is_dead_reply(resp.status, raw)
        result["error"] = "daily_dead" if dead else tr("HTTP {status} after the thinking budget", status=resp.status)
        log.error(tr("Error from %s after the thinking budget: HTTP %d %s"), target, resp.status, raw[:200])
        if dead and self.app.watchdog:
            self.app.watchdog.report_dead()
        note = tr(FRIENDLY) if dead else tr("{target} could not answer after thinking (HTTP {status}). Please send it again.",
                                        target=target, status=resp.status)
        self.wfile.write(closing_events(content, model, f"\n\n> ⚠️ *{note}*"))
        self.wfile.flush()

    def _fail(self, target: str, e: OSError, result: dict, headers_sent: bool, stream: bool, content: str,
              model: str) -> None:
        log.error(tr("Error from %s: %s"), target, e)
        result["error"] = str(e)[:120]
        try:
            if not headers_sent:
                self.send_json(502, {"error": {"message": f"{target}: {e}"}})
            elif stream:
                note = tr("\n\n> ⚠️ *Connection to {target} lost: {e}*", target=target, e=e)
                self.wfile.write(closing_events(content, model, note))
                self.wfile.flush()
        except OSError:
            pass

    def _relay_stream(self, resp, target: str, model: str, timing: dict | None = None,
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
                        self.wfile.flush()
                        timing["think_cut"], timing["reasoning"] = True, reasoning
                        return content, False
            self.wfile.write(raw)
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
                self.wfile.flush()
                if len(content) - checked_at >= CHECK_EVERY:
                    checked_at = len(content)
                    reason = detect_loop(content)
                    if reason:
                        log.warning(tr("⚠️ Loop detected in %s (%s, %d characters) → stopped"), target, reason, len(content))
                        self.wfile.write(closing_events(content, model, LOOP_NOTE))
                        self.wfile.flush()
                        return content, True
        self.wfile.flush()
        return content, False

    @staticmethod
    def _triage_peek(resp) -> tuple[str, list[bytes]]:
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

    def _relay_body(self, resp) -> str:
        chunks = []
        while chunk := resp.read1(8192):
            chunks.append(chunk)
            self.wfile.write(chunk)
        self.wfile.flush()
        try:
            return json.loads(b"".join(chunks))["choices"][0]["message"].get("content") or ""
        except (ValueError, KeyError, IndexError, TypeError):
            return ""


TRIAGE_LOG = {"direkt": N_("direct (without thinking)"), "werkzeug": N_("searches/uses a tool (without thinking)"),
              "netz": N_("safety net → thinks first"), "denken": N_("thinks first")}


def _post(target: str, body: dict) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """Chat request to a model; returns the connection (closing it later stops generation) and the response."""
    conn = http.client.HTTPConnection(config.MODEL_HOST, config.TARGETS[target].port, timeout=config.UPSTREAM_TIMEOUT_S)
    conn.request("POST", "/v1/chat/completions", body=json.dumps(body),
                 headers={"Content-Type": "application/json", "Authorization": "Bearer local"})
    return conn, conn.getresponse()


class _Replay:
    """Pass an already read error response through again (for _relay_body)."""
    def __init__(self, raw: bytes):
        import io
        self._buf = io.BytesIO(raw)

    def read1(self, n: int) -> bytes:
        return self._buf.read(n)


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app: App):
        super().__init__(address, Handler)
        self.app = app


# ── Start ─────────────────────────────────────────────────────
def build_app() -> App:
    stats = StatsWriter(config.STATS_FILE, config.STATS_MAX_BYTES)
    app = App(stats=stats, memory=MemoryClient(config.MEMORY_URL, blocks=BlockStore(config.MEMORY_BLOCKS_FILE))
                                    if config.memory_enabled() else None,
              watchdog=DailyWatchdog(config.DAILY.port), keys=config.key_ring())
    if config.coder_on_demand():
        def start_coder():
            return subprocess.Popen(config.server_cmd(config.CODER), stdout=open(config.CODER_LOG, "a"),
                                    stderr=subprocess.STDOUT, start_new_session=True)
        app.coder = OnDemandModel(start_process=start_coder, is_up=lambda: is_up(config.CODER.port),
                                 idle_seconds=config.coder_idle_minutes() * 60, on_event=stats.write,
                                 rival_wait=config.rival_wait_s())
        app.coder.start_watchdog()
    if config.vision_on_demand():
        def start_vision():
            env = {**os.environ, "HF_HUB_OFFLINE": "1"}   # model is in the HF cache; never download silently
            return subprocess.Popen(config.server_cmd(config.VISION), stdout=open(config.VISION_LOG, "a"),
                                    stderr=subprocess.STDOUT, start_new_session=True, env=env)
        app.vision = OnDemandModel(start_process=start_vision, is_up=lambda: target_up("vision"),
                                   idle_seconds=config.vision_idle_minutes() * 60, on_event=stats.write,
                                   start_timeout=180, label="Vision", event="vision", rival_wait=config.rival_wait_s())
        app.vision.start_watchdog()
    if app.coder and app.vision and config.one_on_demand():
        make_rivals(app.coder, app.vision)
    return app


def serve(host: str, port: int, app: App, retries: int = 60, retry_delay: float = 5) -> None:
    """Binds and serves one address. The loopback alias may not exist yet (ai start sets it up in parallel)."""
    for attempt in range(retries):
        try:
            srv = GatewayServer((host, port), app)
            break
        except OSError as e:
            if attempt == 0:
                log.warning(tr("⏳ %s:%d not available yet (%s) — trying again"), host, port, e.strerror)
            time.sleep(retry_delay)
    else:
        log.error(tr("❌ %s:%d not available — the gateway cannot be reached there"), host, port)
        return
    log.info(tr("listening on http://%s:%d/v1"), host, port)
    srv.serve_forever()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="AI-Gateway")
    p.add_argument("--port", type=int, default=config.GATEWAY_PORT)
    p.add_argument("--host", action="append", help=tr("bind address (repeatable); default: {gateway_bind_hosts}", gateway_bind_hosts=', '.join(config.GATEWAY_BIND_HOSTS)))
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[ai-gateway %(asctime)s] %(message)s", datefmt="%H:%M:%S",
                        stream=sys.stdout)

    app = build_app()
    hosts = a.host or list(config.GATEWAY_BIND_HOSTS)

    def shutdown(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, shutdown)  # ai-qwen.sh stops the gateway with SIGTERM → take the coder down too

    for h in hosts[1:]:
        threading.Thread(target=serve, args=(h, a.port, app), name=f"serve-{h}", daemon=True).start()
    log.info(tr("Models: %s%s%s"), ", ".join(config.PUBLIC_MODELS),
             tr(" — coder on demand, unloaded after {idle_seconds:g} min idle", idle_seconds=app.coder.idle_seconds / 60) if app.coder else "",
             tr("; vision (images) on demand, unloaded after {idle_seconds:g} min",
                idle_seconds=app.vision.idle_seconds / 60) if app.vision else "")
    if app.memory:
        log.info(tr("Memory: %s (%s)"), config.MEMORY_URL, tr("reachable") if app.memory.healthy() else tr("not reachable yet"))
    try:
        serve(hosts[0], a.port, app)
    except KeyboardInterrupt:
        pass
    finally:
        if app.memory:
            app.memory.flush()
        if app.coder:
            app.coder.stop(tr("Gateway stopped"))
        if app.vision:
            app.vision.stop(tr("Gateway stopped"))
    return 0

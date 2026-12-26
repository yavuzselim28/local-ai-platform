"""AI gateway: OpenAI-compatible endpoint in front of the local models (orchestration only).

  GET  /v1/models            → qwen-auto, qwen-fast, qwen-coder (qwen-daily, qwen-vision hidden but usable)
  GET  /metrics              → numbers for Prometheus (metrics.py), needs a key of its own
  GET  /health               → reachability of Daily/Coder/Vision/memory, state of the on-demand models
  POST /v1/chat/completions  → choose_target → prepare_request → Daily (:8081) / Coder (:8082) / Vision (:8084)
  POST /layout-parsing       → text recognition for Open WebUI (scanned PDFs, images) via the vision model (ocr.py)

Flow of a request: pick target (routing) → start on-demand model if needed (coder) → fallback if target offline →
rewrite request (policies) → memory blocks (memory) → triage / forward (forward), streams with loop guard
and thinking budget (stream, guard) → file the exchange (memory, background) → statistics (stats).
Standard library only; deliberately no framework for a local single-user service.
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
import time
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from i18n import tr

from . import config
from .app import App, Hold, build_app
from .auth import KeyRing
from .forward import Forwarder
from .memory import WING, memory_wing
from .metrics import CONTENT_TYPE
from .ocr import layout_parsing
from .policies import prepare_request, thinking_for, triage_request
from .routing import choose_target
from .stats import activity_name
from .upstream import is_up, target_up

log = logging.getLogger("gateway.server")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close the connection after every response → streaming without Content-Length
    server: "GatewayServer"

    def log_message(self, *args) -> None:  # own logging instead of the access log
        pass

    @property
    def app(self) -> App:
        return self.server.app

    def send_json(self, code: int, obj: dict) -> None:
        self.send_body(code, "application/json", json.dumps(obj, ensure_ascii=False).encode())

    def send_body(self, code: int, kind: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        """True if no key is configured or the request carries it; otherwise answers 401 itself."""
        return not self.app.keys.required or self._shows_key(self.app.keys)

    def _shows_key(self, keys: KeyRing, refused=None) -> bool:
        scheme, _, given = (self.headers.get("Authorization") or "").strip().partition(" ")
        if scheme.lower() in ("bearer", "token") and given.strip() and keys.valid(given.strip()):
            return True
        if refused:
            refused()
        else:
            log.warning(tr("Request without a valid key refused: %s %s from %s"), self.command, self.path,
                        self.client_address[0])
        self.send_json(401, {"error": {"message": "invalid or missing API key", "type": "invalid_request_error",
                                       "code": "invalid_api_key"}})
        return False

    def _refused_metrics(self) -> None:
        """Prometheus asks twice a minute: once an hour is enough."""
        if time.monotonic() >= self.server.metrics_refused_until:
            self.server.metrics_refused_until = time.monotonic() + 3600
            log.warning(tr("/metrics refused: no valid key, see docs/monitoring.md (said once an hour)"))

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
        elif path == "/metrics":
            if self._shows_key(self.app.metrics_keys, self._refused_metrics):      # how busy the models are is not for every account of this Mac
                self.send_body(200, CONTENT_TYPE, self.app.metrics.render(self.app).encode())
        elif path in ("/health", ""):
            coder, vision, memory = self.app.coder, self.app.vision, self.app.memory
            # what somebody is doing right now is not for every account of this Mac
            dashboard = self.app.keys.proven(self.headers.get("X-Qwen-Dashboard") or "")
            self.send_json(200, {"daily": is_up(config.DAILY.port), "coder": is_up(config.CODER.port),
                                 "coder_state": coder.state() if coder else tr("not managed"),
                                 "vision": target_up("vision"),
                                 "vision_state": vision.state() if vision else tr("not managed"),
                                 "memory": memory.healthy() if memory else None,
                                 **({"activity": self.app.activity.snapshot()} if dashboard else {})})
        else:
            self.send_json(404, {"error": "not found"})

    # ── POST ──────────────────────────────────────────────────
    def do_POST(self) -> None:
        t0 = time.time()
        if not self._authorized():
            return
        path = self.path.rstrip("/")
        if path == "/layout-parsing":
            return self._ocr(t0)
        if path not in ("/v1/chat/completions", "/chat/completions"):
            return self.send_json(404, {"error": "not found"})
        body = self._read_json()
        if body is None:
            return
        wanted, how = choose_target(body)
        hold = Hold(self.app, wanted)
        try:                       # directly after Hold(): whatever fails below, release() follows
            target = self._ready_target(wanted, hold)
            if target:
                self._answer(body, target, how, t0)
            else:
                self._count_failure(wanted, how)
        finally:
            hold.release()

    def _count_failure(self, target: str, how: str) -> None:
        """Requests that never reach the statistics must not be missing among the errors."""
        self.app.metrics.observe("request", target=target, error="failed",
                                 activity=activity_name(self.headers.get("X-Qwen-Activity"), target, how))

    def _ready_target(self, wanted: str, hold: Hold) -> str | None:
        """The target that will answer: the wanted one, started if needed, or its substitute. None: 503 has been sent."""
        up = True
        if hold.model:
            try:
                up = hold.model.ensure_up()   # False: do not use it, even if it still answers (it may be on its way down)
            except Exception:  # e.g. the server program is missing: go on as if it were offline
                log.exception(tr("❌ %s: start failed"), wanted)
                up = False
        target = self._available_target(wanted, up)
        if target is None:
            problem = (tr("Image model (qwen-vision) not available: the start failed, or the coder is still working and "
                          "needs the memory — log: ~/Library/Logs/mlxvlm-vision.log")
                       if wanted == "vision" else tr("Neither Daily nor Coder is running — start ai models mlx"))
        elif target != wanted and not hold.switch(target):   # answered by the other model: hold that one instead
            problem = tr("The model is being switched right now — please send it again")
        else:
            return target
        self.send_json(503, {"error": {"message": problem}})
        return None

    def _answer(self, body: dict, target: str, how: str, t0: float) -> None:
        """Rewrite the request, forward it, then file the exchange and write the statistics."""
        requested = body.get("model", "qwen-auto")
        wing = memory_wing(self.headers, config.memory_owner(), config.memory_require_user())
        memory = self.app.memory if wing else None
        think = thinking_for(requested, how, body.get("messages") or [])
        if think.fast_safety:
            log.info(tr("🧭 %s: question about the current state → thinks first (safety net)"), requested)
        prepared = prepare_request(body, target, config.coder_tools_enabled(), thinking=think.allowed)
        new_hits = 0
        if memory:   # after prepare: blocks go to the user messages as the model sees them
            with self.app.activity.track("memory"):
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
                  and think.allowed and config.auto_triage() else None)
        prep_s = round(time.time() - t0, 2)   # memory recall + model start if needed, before the model computes
        task = activity_name(self.headers.get("X-Qwen-Activity"), target, how)
        with self._turn(how) as (waited, first_token), self.app.activity.track(task):
            try:
                result = Forwarder(self, self.app.watchdog).run(target, prepared.body, stream, "on" if memory else "off", t0,
                                                                first_token, triage, think.careful)
            except Exception:
                self._count_failure(target, how)
                raise
        answer = result.pop("answer")
        saved = bool(memory and result["status"] == 200 and not result["error"] and not result["loop_guard"]
                     and memory.remember(body.get("messages") or [], answer, target, wing))
        self.app.stats.write(event="request", model=requested, target=target, how=how, activity=task, stream=stream,
                             msgs=len(body.get("messages") or []), tools_stripped=bool(prepared.tools_stripped),
                             memory="on" if memory else "off", memory_hits=new_hits, memory_saved=saved,
                             seconds=round(time.time() - t0, 2), prep_s=prep_s,
                             **({"deferred_s": waited} if waited is not None else {}),
                             **({"fast_safety": True} if think.fast_safety else {}), **result)

    @contextmanager
    def _turn(self, how: str):
        """Chats take priority: (seconds a background task was held back, callback for the first token of a chat)."""
        gate = self.app.gate
        if how == "aufgabe":
            waited = round(gate.wait_turn(), 2)
            if waited > gate.grace_s + 0.5:
                log.info(tr("⏸  Background task held back for %.1f s (a chat had priority)"), waited)
            yield waited, None
            return
        gate.enter()
        gate_open = [True]

        def first_token() -> None:   # release waiting tasks at the first token (or at the end at the latest)
            if gate_open[0]:
                gate_open[0] = False
                gate.leave()
        try:
            yield None, first_token
        finally:
            first_token()

    def _ocr(self, t0: float) -> None:
        """Open WebUI sends scanned PDFs/images to be transcribed (engine "PaddleOCR-vl")."""
        payload = self._read_json(config.MAX_OCR_BODY_BYTES)
        if payload is None:
            return
        vision = self.app.vision
        if vision:
            vision.begin()
        try:
            with ExitStack() as phases:
                begun = []

                def ensure_vision() -> bool:
                    # Text-only PDFs never invoke the model, others may ask for it several times.
                    if not begun:
                        begun.append(phases.enter_context(self.app.activity.track("ocr")))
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


class GatewayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app: App):
        super().__init__(address, Handler)
        self.app = app
        self.metrics_refused_until = 0.0


# ── Start ─────────────────────────────────────────────────────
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

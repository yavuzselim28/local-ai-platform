"""Qwen-Router: OpenAI-kompatibler Endpunkt vor den lokalen Modellen (nur Orchestrierung).

  GET  /v1/models            → qwen-auto, qwen-daily, qwen-coder, qwen-vision
  GET  /health               → Erreichbarkeit Daily/Coder/Vision/Gedächtnis, Zustand der Bedarfs-Modelle
  POST /v1/chat/completions  → choose_target → prepare_request → an Daily (:8081) / Coder (:8082) / Vision (:8084)
  POST /layout-parsing       → Texterkennung für Open WebUI (gescannte PDFs, Bilder) über das Bild-Modell (ocr.py)

Ablauf einer Anfrage: Ziel wählen (routing) → Coder ggf. starten (coder) → Fallback, falls Ziel offline →
Erinnerungen suchen (memory) → Anfrage umbauen (policies) → weiterleiten, Streams mit Schleifenschutz (guard) →
Austausch ablegen (memory, im Hintergrund) → Statistik (stats).
Nur Standardbibliothek; für einen lokalen Einzelnutzer-Dienst bewusst ohne Framework.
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

from . import config
from .coder import OnDemandModel
from .guard import (CHECK_EVERY, LOOP_NOTE, closing_events, content_delta, detect_loop, first_token_kind,
                    reasoning_delta)
from .memory import MemoryClient, memory_wanted, with_memories
from .ocr import layout_parsing
from .policies import (TRIAGE_MARKER, TRIAGE_PEEK_CHARS, after_think_cut, needs_care, prepare_request,
                       triage_request)
from .priority import PrefillGate
from .routing import choose_target, text_of
from .stats import StatsWriter
from .upstream import is_up, target_up
from .watchdog import FRIENDLY, DailyWatchdog, is_dead_reply

log = logging.getLogger("qwen.router")


@dataclass
class App:
    stats: StatsWriter
    coder: OnDemandModel | None = None
    vision: OnDemandModel | None = None

    def manager(self, target: str) -> OnDemandModel | None:
        return {"coder": self.coder, "vision": self.vision}.get(target)
    memory: MemoryClient | None = None
    started: float = field(default_factory=time.time)
    gate: PrefillGate = field(default_factory=PrefillGate)   # Vorrang für Chats vor Hintergrundaufgaben
    watchdog: DailyWatchdog | None = None                   # startet einen hängenden Daily neu (nur im Betrieb)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # Verbindung nach jeder Antwort schließen → Streaming ohne Content-Length
    server: "RouterServer"

    def log_message(self, *args) -> None:  # eigenes Logging statt Access-Log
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

    # ── GET ───────────────────────────────────────────────────
    def do_GET(self) -> None:
        path = self.path.rstrip("/")
        if path in ("/v1/models", "/models"):
            now = int(time.time())
            self.send_json(200, {"object": "list", "data": [
                {"id": mid, "object": "model", "created": now, "owned_by": "local", "meta": {"description": desc}}
                for mid, (_, desc) in config.PUBLIC_MODELS.items() if mid not in config.HIDDEN_MODELS]})
        elif path in ("/health", ""):
            coder, vision, memory = self.app.coder, self.app.vision, self.app.memory
            self.send_json(200, {"daily": is_up(config.DAILY.port), "coder": is_up(config.CODER.port),
                                 "coder_state": coder.state() if coder else "nicht verwaltet",
                                 "vision": target_up("vision"),
                                 "vision_state": vision.state() if vision else "nicht verwaltet",
                                 "memory": memory.healthy() if memory else None})
        else:
            self.send_json(404, {"error": "not found"})

    # ── POST ──────────────────────────────────────────────────
    def do_POST(self) -> None:
        t0 = time.time()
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
        held = self.app.manager(target)   # Bedarfs-Modell (Coder/Vision): hält es während der Anfrage geladen
        if held:
            held.begin()           # VOR ensure_up: sonst kann der Watchdog das Modell dazwischen entladen
            held.ensure_up()
        try:
            target = self._available_target(target)
            if target is None:
                msg = ("Bild-Modell (qwen-vision) startet nicht — Log: ~/Library/Logs/mlxvlm-vision.log"
                       if wanted == "vision" else "Weder Daily noch Coder laufen — ai-qwen-mlx starten")
                return self.send_json(503, {"error": {"message": msg}})
            if held and target != wanted:
                held.end()
                held = None
            memory = self.app.memory if memory_wanted(self.headers) else None
            memories = memory.recall(body.get("messages") or []) if memory else []
            thinking = how != "aufgabe" and requested not in config.NO_THINKING_MODELS
            prepared = prepare_request(body, target, config.coder_tools_enabled(), thinking=thinking)
            if memories:
                prepared.body["messages"] = with_memories(prepared.body.get("messages") or [], memories)
            stream = bool(prepared.body.get("stream"))
            log.info("%s → %s (%s, stream=%s, msgs=%d, tools=%d%s%s)", requested, target, how, stream,
                     len(prepared.body.get("messages") or []), len(prepared.body.get("tools") or []),
                     f", {prepared.tools_stripped} tools entfernt" if prepared.tools_stripped else "",
                     f", {len(memories)} Erinnerungen" if memories else "")
            # Selbsteinschätzung (nur qwen-auto → Daily, gestreamt): erst ohne Denken fragen, ob Denken nötig ist
            triage = (triage_request(prepared.body) if how == "auto" and target == "daily" and stream and thinking
                      and config.auto_triage() else None)
            msgs = body.get("messages") or []
            last_user_i = max((i for i, m in enumerate(msgs) if m.get("role") == "user"), default=-1)
            # Liegen nach der Frage schon Werkzeug-Ergebnisse vor (Websuche), hat das Modell frische Daten → kein Netz
            fresh_data = any(m.get("role") == "tool" for m in msgs[last_user_i + 1:])
            careful = (last_user_i >= 0 and not fresh_data
                       and needs_care(text_of(msgs[last_user_i].get("content"))))
            prep_s = round(time.time() - t0, 2)   # Gedächtnis-Suche + ggf. Modellstart, bevor das Modell rechnet
            waited = None
            if how == "aufgabe":
                waited = round(self.app.gate.wait_turn(), 2)
                if waited > self.app.gate.grace_s + 0.5:
                    log.info("⏸  Hintergrundaufgabe %.1f s zurückgestellt (Chat hatte Vorrang)", waited)
                result = self._forward(target, prepared.body, stream, "on" if memory else "off", t0)
            else:
                self.app.gate.enter()
                gate_open = [True]
                def first_token() -> None:   # beim ersten Token (oder spätestens am Ende) Aufgaben freigeben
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
                         and memory.remember(body.get("messages") or [], answer, target))
            self.app.stats.write(event="request", model=requested, target=target, how=how, stream=stream,
                                 msgs=len(body.get("messages") or []), tools_stripped=bool(prepared.tools_stripped),
                                 memory="on" if memory else "off", memory_hits=len(memories), memory_saved=saved,
                                 seconds=round(time.time() - t0, 2), prep_s=prep_s,
                                 **({"deferred_s": waited} if waited is not None else {}), **result)
        finally:
            if held:
                held.end()

    def _ocr(self, t0: float) -> None:
        """Open WebUI schickt gescannte PDFs/Bilder zum Abschreiben (Engine "PaddleOCR-vl")."""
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
            log.info("📄 Texterkennung: %d Seite(n), davon %d per Bild-Modell (%.0f s)", info["pages"],
                     info["ocr_pages"], time.time() - t0)
            self.send_json(200, answer)
            self.app.stats.write(event="ocr", seconds=round(time.time() - t0, 2), **info)
        except Exception as e:  # Open WebUI zeigt die Meldung als Dokumentinhalt
            log.error("❌ Texterkennung fehlgeschlagen: %s", e)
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
    def _available_target(target: str) -> str | None:
        if target_up(target):
            return target
        if target == "vision":   # kein Ausweichen: Daily/Coder lehnen Bilder ab
            return None
        other = "coder" if target == "daily" else "daily"
        if target_up(other):
            log.warning("%s offline → %s", target, other)
            return other
        return None

    def _forward(self, target: str, body: dict, stream: bool, memory_state: str = "off",
                 t0: float | None = None, on_first_token=None, triage_body: dict | None = None,
                 careful: bool = False) -> dict:
        """Leitet weiter und gibt Statistikfelder plus den Antworttext ("answer") zurück. Ablauf:
        Triage (optional) → Anfrage ans Modell → Wächter bei hängendem Daily → Kopfzeilen → Stream mit Denk-Budget.
        Fehler nach Beginn der Antwort beenden den Stream sauber (statt eine zweite HTTP-Antwort zu schreiben)."""
        # ttft_s: erstes sichtbares Token (auch Denktext), answer_s: erstes Antwort-Token — beide ab Eingang im Router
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
            log.info("Client hat die Verbindung geschlossen")
            result["error"] = "client_closed"
        except OSError as e:
            self._fail(target, e, result, headers_sent, stream, content, body["model"])
        finally:
            if conn:
                conn.close()  # bei Client-Abbruch/Schleife auch die Verbindung zum Modell schließen → Generierung stoppt
        return result

    def _triage(self, target: str, triage_body: dict, careful: bool, result: dict):
        """Erst ohne Denken fragen. Antwortet das Modell direkt oder ruft ein Werkzeug → (conn, resp, content_type)
        zum Weiterreichen; braucht es Denken (oder greift das Sicherheitsnetz) → None."""
        tconn, tresp = _post(target, triage_body)
        decision, buffered = self._triage_peek(tresp) if tresp.status == 200 else ("denken", [])
        if decision == "direkt" and careful:   # Sicherheitsnetz: aktueller Stand / Zahlen → gründlich
            decision = "netz"
        result["triage"] = decision
        log.info("🧭 Triage: %s", TRIAGE_LOG[decision])
        if decision in ("direkt", "werkzeug"):
            result["status"] = 200
            return tconn, itertools.chain(buffered, tresp), tresp.getheader("Content-Type")
        tconn.close()   # Generierung stoppen; gleiche Frage mit Denken
        return None

    def _daily_dead(self, target: str, status: int, raw: bytes, result: dict) -> bool:
        """Hängt Daily (generation thread died)? Dann Wächter auslösen und verständliche 503 senden."""
        if target != "daily" or not is_dead_reply(status, raw):
            return False
        result["error"] = "daily_dead"
        if self.app.watchdog:
            self.app.watchdog.report_dead()
        self.send_json(503, {"error": {"message": FRIENDLY, "type": "daily_restarting"}})
        return True

    def _send_headers(self, status: int, content_type: str | None, target: str, memory_state: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type or "text/event-stream")
        self.send_header("X-Qwen-Route", target)
        self.send_header("X-Qwen-Memory", memory_state)   # zeigt, ob Gedächtnis für diese Anfrage aktiv war
        self.end_headers()

    def _stream_with_budget(self, conn, resp, target: str, body: dict, result: dict, t0: float, on_first_token):
        """Stream durchreichen; ist das Denk-Budget erschöpft, ohne Denken direkt antworten lassen.
        Gibt die (ggf. neue) Verbindung und den Antworttext zurück."""
        content, result["loop_guard"] = self._relay_stream(resp, target, body["model"], result, t0,
                                                           on_first_token, config.think_budget_s())
        if result.pop("think_cut", False):
            reasoning = result.pop("reasoning", "")
            log.warning("⏱  Denk-Budget (%.0f s) erschöpft bei %s → antwortet jetzt direkt (%d Zeichen Überlegungen)",
                        config.think_budget_s(), target, len(reasoning))
            result["think_capped"] = True
            conn.close()   # erste Generierung stoppen
            conn, resp = _post(target, after_think_cut(body, reasoning))
            more, result["loop_guard"] = self._relay_stream(resp, target, body["model"], result, t0)
            content += more
        result.pop("reasoning", None)
        return conn, content

    def _fail(self, target: str, e: OSError, result: dict, headers_sent: bool, stream: bool, content: str,
              model: str) -> None:
        log.error("Fehler bei %s: %s", target, e)
        result["error"] = str(e)[:120]
        try:
            if not headers_sent:
                self.send_json(502, {"error": {"message": f"{target}: {e}"}})
            elif stream:
                note = f"\n\n> ⚠️ *Verbindung zu {target} abgebrochen: {e}*"
                self.wfile.write(closing_events(content, model, note))
                self.wfile.flush()
        except OSError:
            pass

    def _relay_stream(self, resp, target: str, model: str, timing: dict | None = None,
                      t0: float = 0.0, on_first_token=None, think_budget_s: float = 0.0) -> tuple[str, bool]:
        """Reicht den Stream durch. Mit think_budget_s: Denkt das Modell länger, wird VOR dem Weiterreichen abgebrochen
        (timing["think_cut"], timing["reasoning"]) — der Aufrufer lässt es dann ohne Denken antworten."""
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
            if raw in (b"\n", b"\r\n"):  # Ende eines SSE-Events → flushen und prüfen
                self.wfile.flush()
                if len(content) - checked_at >= CHECK_EVERY:
                    checked_at = len(content)
                    reason = detect_loop(content)
                    if reason:
                        log.warning("⚠️ Schleife bei %s erkannt (%s, %d Zeichen) → abgebrochen", target, reason, len(content))
                        self.wfile.write(closing_events(content, model, LOOP_NOTE))
                        self.wfile.flush()
                        return content, True
        self.wfile.flush()
        return content, False

    @staticmethod
    def _triage_peek(resp) -> tuple[str, list[bytes]]:
        """Liest den Anfang der Antwort ohne Denken, bis feststeht: direkte Antwort (auch Tool-Aufruf) oder "[DENKEN]".
        Gibt die Entscheidung und die schon gelesenen Zeilen zurück (werden bei "direkt" unverändert weitergereicht)."""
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


TRIAGE_LOG = {"direkt": "direkt (ohne Denken)", "werkzeug": "sucht/nutzt Werkzeug (ohne Denken)",
              "netz": "Sicherheitsnetz → denkt nach", "denken": "denkt nach"}


def _post(target: str, body: dict) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    """Chat-Anfrage an ein Modell; gibt Verbindung (zum späteren Schließen = Generierung stoppen) und Antwort zurück."""
    conn = http.client.HTTPConnection(config.MODEL_HOST, config.TARGETS[target].port, timeout=config.UPSTREAM_TIMEOUT_S)
    conn.request("POST", "/v1/chat/completions", body=json.dumps(body),
                 headers={"Content-Type": "application/json", "Authorization": "Bearer local"})
    return conn, conn.getresponse()


class _Replay:
    """Bereits gelesene Fehlerantwort erneut durchreichen (für _relay_body)."""
    def __init__(self, raw: bytes):
        import io
        self._buf = io.BytesIO(raw)

    def read1(self, n: int) -> bytes:
        return self._buf.read(n)


class RouterServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, app: App):
        super().__init__(address, Handler)
        self.app = app


# ── Start ─────────────────────────────────────────────────────
def build_app() -> App:
    stats = StatsWriter(config.STATS_FILE, config.STATS_MAX_BYTES)
    app = App(stats=stats, memory=MemoryClient(config.MEMORY_URL) if config.memory_enabled() else None,
              watchdog=DailyWatchdog(config.DAILY.port))
    if config.coder_on_demand():
        def start_coder():
            return subprocess.Popen(config.server_cmd(config.CODER), stdout=open(config.CODER_LOG, "a"),
                                    stderr=subprocess.STDOUT, start_new_session=True)
        app.coder = OnDemandModel(start_process=start_coder, is_up=lambda: is_up(config.CODER.port),
                                 idle_seconds=config.coder_idle_minutes() * 60, on_event=stats.write)
        app.coder.start_watchdog()
    if config.vision_on_demand():
        def start_vision():
            env = {**os.environ, "HF_HUB_OFFLINE": "1"}   # Modell liegt im HF-Cache; nie still nachladen
            return subprocess.Popen(config.server_cmd(config.VISION), stdout=open(config.VISION_LOG, "a"),
                                    stderr=subprocess.STDOUT, start_new_session=True, env=env)
        app.vision = OnDemandModel(start_process=start_vision, is_up=lambda: target_up("vision"),
                                   idle_seconds=config.vision_idle_minutes() * 60, on_event=stats.write,
                                   start_timeout=180, label="Vision", event="vision")
        app.vision.start_watchdog()
    return app


def serve(host: str, port: int, app: App, retries: int = 60, retry_delay: float = 5) -> None:
    """Bindet und bedient eine Adresse. Der Loopback-Alias fehlt evtl. noch (ai-start setzt ihn parallel)."""
    for attempt in range(retries):
        try:
            srv = RouterServer((host, port), app)
            break
        except OSError as e:
            if attempt == 0:
                log.warning("⏳ %s:%d noch nicht verfügbar (%s) — versuche erneut", host, port, e.strerror)
            time.sleep(retry_delay)
    else:
        log.error("❌ %s:%d nicht verfügbar — Router dort nicht erreichbar", host, port)
        return
    log.info("lauscht auf http://%s:%d/v1", host, port)
    srv.serve_forever()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Qwen-Router")
    p.add_argument("--port", type=int, default=config.ROUTER_PORT)
    p.add_argument("--host", action="append", help=f"Bind-Adresse (mehrfach); Default: {', '.join(config.ROUTER_BIND_HOSTS)}")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="[qwen-router %(asctime)s] %(message)s", datefmt="%H:%M:%S",
                        stream=sys.stdout)

    app = build_app()
    hosts = a.host or list(config.ROUTER_BIND_HOSTS)

    def shutdown(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, shutdown)  # ai-qwen.sh beendet den Router mit SIGTERM → Coder mitnehmen

    for h in hosts[1:]:
        threading.Thread(target=serve, args=(h, a.port, app), name=f"serve-{h}", daemon=True).start()
    log.info("Modelle: %s%s%s", ", ".join(config.PUBLIC_MODELS),
             f" — Coder bei Bedarf, entladen nach {app.coder.idle_seconds / 60:g} min Leerlauf" if app.coder else "",
             f"; Vision (Bilder) bei Bedarf, entladen nach {app.vision.idle_seconds / 60:g} min" if app.vision else "")
    if app.memory:
        log.info("Gedächtnis: %s (%s)", config.MEMORY_URL, "erreichbar" if app.memory.healthy() else "noch nicht erreichbar")
    try:
        serve(hosts[0], a.port, app)
    except KeyboardInterrupt:
        pass
    finally:
        if app.memory:
            app.memory.flush()
        if app.coder:
            app.coder.stop("Router beendet")
        if app.vision:
            app.vision.stop("Router beendet")
    return 0

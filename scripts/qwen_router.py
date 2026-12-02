#!/usr/bin/env python3
"""Qwen-Router — ein OpenAI-kompatibler Endpunkt (:8083) vor den beiden lokalen Modellen.

  GET  /v1/models            → qwen-auto, qwen-daily, qwen-coder
  POST /v1/chat/completions  → leitet an Daily (:8081) oder Coder (:8082) weiter

  qwen-auto   wählt per Regeln aus qwen_routing.py (wie ai-chat) anhand der letzten User-Nachricht.
              Kurze Follow-ups folgen der Route der vorherigen User-Nachricht — Open WebUI schickt die
              ganze History mit, der Router braucht also keinen Zustand.
  qwen-daily  immer Qwen3.8-27B       qwen-coder  immer Qwen3-Coder-30B-A3B

Warum nur dieser Endpunkt in Open WebUI: mlx_lm.server listet alle Modelle im HF-Cache und lädt
ein angefragtes fremdes Modell zusätzlich (+16–17GB). Der Router setzt immer die richtige Modell-ID.
Ist ein Ziel offline, wird das andere genommen. Nur Standardbibliothek.

Coder bei Bedarf: Der Router startet den Coder (mlx_lm.server :8082) selbst bei der ersten Coding-Anfrage und
beendet ihn nach QWEN_CODER_IDLE_MIN Minuten ohne Anfrage (Default 15) → spart ~17–24GB RAM, solange nicht
programmiert wird. Läuft auf :8082 schon ein fremder Coder, wird er genutzt, aber nie beendet.

Start: python3 qwen_router.py [--port 8083]   (startet automatisch mit ai-qwen-mlx / ai-start)
"""
import argparse, json, os, signal, subprocess, sys, threading, time, http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from qwen_routing import route

TARGETS = {
    # sampling: Herstellerempfehlungen, nur gesetzt wenn der Client nichts mitschickt
    "daily": {"port": 8081, "model": "mlx-community/Qwen3.8-27B-4bit",
              "sampling": {"temperature": 0.6, "top_p": 0.95, "top_k": 20}},
    "coder": {"port": 8082, "model": "mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit",
              # presence_penalty über 512 Tokens: verhindert Endlos-YAML/Code (mlx_lm-Default-Fenster sind nur 20 Tokens).
              # Getestet 29.11.: repetition_penalty 1.05/1.1 → Schleifen; presence 0.5/512 → 5/5 sauber, Code gültig
              "sampling": {"temperature": 0.7, "top_p": 0.8, "top_k": 20,
                           "presence_penalty": 0.5, "presence_context_size": 512}},
}
# Open WebUI schickt ~39 eingebaute Tools mit. Der Coder nutzt sie übereifrig ("ich erstelle ein Modul …"
# in mehreren Tool-Runden) statt Code zu zeigen → standardmäßig entfernen. QWEN_CODER_TOOLS=1 schaltet sie an.
CODER_TOOLS = os.environ.get("QWEN_CODER_TOOLS") == "1"
MODELS = {
    "qwen-auto": (None, "Auto-Routing: Qwen3.8-27B (Daily) / Qwen3-Coder-30B (Coder)"),
    "qwen-daily": ("daily", "Qwen3.8-27B — Fragen, Reasoning, Texte"),
    "qwen-coder": ("coder", "Qwen3-Coder-30B-A3B — Code"),
}
# echte Modell-IDs ebenfalls akzeptieren
FORCED = {t["model"]: name for name, t in TARGETS.items()}
FORCED.update({mid: tgt for mid, (tgt, _) in MODELS.items() if tgt})


def log(msg):
    print(f"[qwen-router {time.strftime('%H:%M:%S')}] {msg}", flush=True)


STATS_FILE = os.path.expanduser(os.environ.get("QWEN_STATS_FILE", "~/Library/Logs/qwen-router-stats.jsonl"))
_stats_lock = threading.Lock()


def stat(**fields):
    """Eine Zeile pro Anfrage/Ereignis → ~/Library/Logs/qwen-router-stats.jsonl (Auswertung: ai-stats)."""
    try:
        with _stats_lock, open(STATS_FILE, "a") as f:
            f.write(json.dumps({"ts": round(time.time(), 1), **fields}, ensure_ascii=False) + "\n")
    except OSError:
        pass


def text_of(content):
    """OpenAI content kann String oder Liste von Parts sein (Text/Bild)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(p.get("text", "") for p in content if isinstance(p, dict))
    return ""


def pick_target(messages):
    users = [text_of(m.get("content")) for m in messages if m.get("role") == "user"]
    if not users:
        return "daily"
    last = None
    for u in users[:-1]:  # Route der früheren Nachrichten (älteste zuerst) als "last" weiterreichen
        last = route(u, last)
    return route(users[-1], last)


LANG_HINT = "Antworte immer in der Sprache der letzten Nachricht des Nutzers (Code-Kommentare ebenso)."


def add_language_hint(body):
    """Qwen3-Coder antwortet sonst oft auf Englisch, auch wenn auf Deutsch gefragt wird."""
    msgs = body.get("messages") or []
    if msgs and msgs[0].get("role") == "system" and isinstance(msgs[0].get("content"), str):
        if LANG_HINT not in msgs[0]["content"]:
            msgs[0] = {**msgs[0], "content": msgs[0]["content"] + "\n\n" + LANG_HINT}
    else:
        msgs.insert(0, {"role": "system", "content": LANG_HINT})
    body["messages"] = msgs


class CoderManager:
    """Startet/stoppt den Coder-Server nach Bedarf."""
    CMD = [os.path.expanduser("~/.local/bin/mlx_lm.server"), "--model", "mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit",
           "--host", "127.0.0.1", "--port", "8082", "--temp", "0.7", "--top-p", "0.8", "--top-k", "20",
           "--max-tokens", "8192", "--prompt-cache-bytes", "2GB"]
    LOG = os.path.expanduser("~/Library/Logs/mlxlm-coder.log")

    def __init__(self, idle_minutes):
        self.idle = idle_minutes * 60
        self.proc = None
        self.lock = threading.Lock()
        self.active = 0
        self.last_used = time.time()
        threading.Thread(target=self._watchdog, daemon=True).start()

    def state(self):
        if self.proc and self.proc.poll() is None:
            return "geladen (vom Router gestartet)"
        return "läuft extern" if is_up(8082) else "nicht geladen (startet bei Bedarf)"

    def ensure_up(self):
        if is_up(8082):
            return True
        with self.lock:
            if is_up(8082):
                return True
            if not (self.proc and self.proc.poll() is None):
                log("▶️  Coder wird gestartet (erste Coding-Anfrage) …")
                stat(event="coder_start")
                self.proc = subprocess.Popen(self.CMD, stdout=open(self.LOG, "a"), stderr=subprocess.STDOUT,
                                             start_new_session=True)
            for _ in range(90):  # Server-Start dauert Sekunden; Modell lädt danach beim ersten Request
                if is_up(8082):
                    self.last_used = time.time()
                    return True
                if self.proc.poll() is not None:
                    break
                time.sleep(1)
        log("❌ Coder konnte nicht gestartet werden (siehe ~/Library/Logs/mlxlm-coder.log)")
        return False

    def begin(self):
        with self.lock:
            self.active += 1
            self.last_used = time.time()

    def end(self):
        with self.lock:
            self.active = max(0, self.active - 1)
            self.last_used = time.time()

    def stop(self, reason):
        if self.proc and self.proc.poll() is None:
            log(f"⏹  Coder wird beendet ({reason}) → Speicher frei")
            stat(event="coder_stop", reason=reason)
            self.proc.terminate()
            try:
                self.proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def _watchdog(self):
        while True:
            time.sleep(30)
            with self.lock:
                idle_for = time.time() - self.last_used
                if self.proc and self.proc.poll() is None and self.active == 0 and idle_for > self.idle:
                    self.stop(f"{int(idle_for // 60)} min Leerlauf")


CODER = None  # wird in main() gesetzt


def is_up(port):
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        c.request("GET", "/v1/models")
        ok = c.getresponse().status == 200
        c.close()
        return ok
    except OSError:
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # Verbindung nach jeder Antwort schließen → Streaming ohne Content-Length

    def log_message(self, *args):  # Standard-Access-Log unterdrücken
        pass

    def send_json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.rstrip("/")
        if path in ("/v1/models", "/models"):
            now = int(time.time())
            self.send_json(200, {"object": "list", "data": [
                {"id": mid, "object": "model", "created": now, "owned_by": "local", "meta": {"description": desc}}
                for mid, (_, desc) in MODELS.items()]})
        elif path in ("/health", ""):
            self.send_json(200, {"daily": is_up(8081), "coder": is_up(8082),
                                 "coder_state": CODER.state() if CODER else "unbekannt"})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        t_received = time.time()
        if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
            return self.send_json(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.send_json(400, {"error": "invalid json"})

        requested = body.get("model", "qwen-auto")
        target = FORCED.get(requested) or pick_target(body.get("messages", []))
        how = "fest" if requested in FORCED else "auto"
        if target == "coder" and CODER:
            CODER.ensure_up()
        if not is_up(TARGETS[target]["port"]):
            other = "coder" if target == "daily" else "daily"
            if not is_up(TARGETS[other]["port"]):
                return self.send_json(503, {"error": {"message": "Weder Daily (:8081) noch Coder (:8082) laufen — ai-qwen-mlx starten"}})
            log(f"{target} offline → {other}")
            target = other
        t = TARGETS[target]
        body["model"] = t["model"]
        for k, v in t["sampling"].items():
            body.setdefault(k, v)
        stripped = ""
        if target == "coder":
            add_language_hint(body)
            if body.get("tools") and not CODER_TOOLS:
                stripped = f", {len(body['tools'])} tools entfernt"
                for k in ("tools", "tool_choice", "parallel_tool_calls"):
                    body.pop(k, None)
        log(f"{requested} → {target} ({how}, stream={bool(body.get('stream'))}, "
            f"msgs={len(body.get('messages', []))}, tools={len(body.get('tools') or [])}{stripped})")

        up = None
        t_start = t_received  # inkl. evtl. Coder-Start
        result = {"chars": 0, "loop_guard": False, "status": None, "error": None}
        busy = target == "coder" and CODER is not None
        if busy:
            CODER.begin()  # verhindert Entladen während einer laufenden Anfrage
        try:
            up = http.client.HTTPConnection("127.0.0.1", t["port"], timeout=600)
            up.request("POST", "/v1/chat/completions", body=json.dumps(body),
                       headers={"Content-Type": "application/json", "Authorization": "Bearer dummy"})
            resp = up.getresponse()
            result["status"] = resp.status
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.getheader("Content-Type", "application/json"))
            self.send_header("X-Qwen-Route", target)
            self.end_headers()
            if body.get("stream") and resp.status == 200:
                result["chars"], result["loop_guard"] = self.relay_with_loop_guard(resp, target, body["model"])
            else:
                data = b""
                while True:
                    chunk = resp.read1(8192)
                    if not chunk:
                        break
                    data += chunk
                    self.wfile.write(chunk)
                    self.wfile.flush()
                try:
                    result["chars"] = len(json.loads(data)["choices"][0]["message"].get("content") or "")
                except (ValueError, KeyError, IndexError):
                    pass
        except (BrokenPipeError, ConnectionResetError):
            log("Client hat die Verbindung geschlossen")
            result["error"] = "client_closed"
        except OSError as e:
            log(f"Fehler bei {target}: {e}")
            result["error"] = str(e)[:120]
            try:
                self.send_json(502, {"error": {"message": f"{target}: {e}"}})
            except OSError:
                pass
        finally:
            stat(event="request", model=requested, target=target, how=how, stream=bool(body.get("stream")),
                 msgs=len(body.get("messages") or []), tools_stripped=bool(stripped),
                 seconds=round(time.time() - t_start, 2), **result)
            if busy:
                CODER.end()
            if up is not None:
                up.close()  # bei Client-Abbruch/Schleife auch die Verbindung zum Modell schließen → Generierung stoppt

    def relay_with_loop_guard(self, resp, target, model):
        """Reicht den SSE-Stream unverändert durch und bricht ab, wenn die Antwort in eine Schleife gerät
        (Qwen3-Coder 4-bit schreibt bei langen Kubernetes-Gesprächen teils endlos YAML weiter)."""
        content, checked_at = "", 0
        for raw in resp:
            self.wfile.write(raw)
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("data:") and line[5:].strip() not in ("", "[DONE]"):
                try:
                    choices = json.loads(line[5:]).get("choices") or [{}]
                    content += choices[0].get("delta", {}).get("content") or ""
                except ValueError:
                    pass
            if raw in (b"\n", b"\r\n"):  # Ende eines SSE-Events → guter Moment zum Flushen/Prüfen
                self.wfile.flush()
                if len(content) - checked_at >= 400:
                    checked_at = len(content)
                    reason = detect_loop(content)
                    if reason:
                        log(f"⚠️ Schleife bei {target} erkannt ({reason}, {len(content)} Zeichen) → abgebrochen")
                        self.finish_stream(content, model)
                        return len(content), True
        self.wfile.flush()
        return len(content), False

    def finish_stream(self, content, model):
        note = ("\n```" if content.count("```") % 2 else "") + \
               "\n\n> ⚠️ *Antwort automatisch beendet: Das Modell hat sich wiederholt. Frag gezielter nach einem Teil weiter.*"
        base = {"id": "loop-guard", "object": "chat.completion.chunk", "created": int(time.time()), "model": model}
        for choice in ({"index": 0, "delta": {"content": note}, "finish_reason": None},
                       {"index": 0, "delta": {}, "finish_reason": "stop"}):
            self.wfile.write(f"data: {json.dumps({**base, 'choices': [choice]})}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def detect_loop(text):
    """Grund-String bei Schleife, sonst None. Zwei Signale (eines reicht):
    - der letzte 300-Zeichen-Block steht in den letzten 10000 Zeichen ≥4× (wörtliche Wiederholung)
    - von den letzten 150 nicht-leeren Zeilen sind <30% verschieden (Varianten derselben Blöcke, z.B. YAML)
    Saubere Antworten lagen in Tests bei 42–100% verschiedenen Zeilen, Schleifen bei 9–26%."""
    if len(text) < 3000:
        return None
    tail = text[-10000:]
    block = text[-300:]
    if block.strip() and tail.count(block) >= 4:
        return "Block wiederholt sich"
    lines = [l.strip() for l in text.splitlines() if l.strip()][-150:]
    if len(lines) >= 150:
        ratio = len(set(lines)) / len(lines)
        if ratio < 0.30:
            return f"nur {ratio:.0%} verschiedene Zeilen"
    return None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8083)
    p.add_argument("--host", default="0.0.0.0")
    a = p.parse_args()
    global CODER
    if os.environ.get("QWEN_CODER_ON_DEMAND", "1") == "1":
        CODER = CoderManager(float(os.environ.get("QWEN_CODER_IDLE_MIN", "15")))

    def shutdown(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, shutdown)  # ai-qwen.sh beendet den Router mit SIGTERM → Coder mitnehmen

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    log(f"lauscht auf http://{a.host}:{a.port}/v1 — Modelle: {', '.join(MODELS)}"
        + (f" — Coder bei Bedarf, entladen nach {CODER.idle / 60:g} min Leerlauf" if CODER else ""))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if CODER:
            CODER.stop("Router beendet")


if __name__ == "__main__":
    sys.exit(main())

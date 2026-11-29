#!/usr/bin/env python3
"""qwen-auto — OpenAI-kompatibler Router vor den beiden lokalen Qwen-Modellen.

  GET  /v1/models            → ein Modell: "qwen-auto"
  POST /v1/chat/completions  → leitet an Daily (:8081) oder Coder (:8082) weiter

Entscheidung mit denselben Regeln wie ai-chat (qwen_routing.py) anhand der letzten User-Nachricht.
Kurze Follow-ups ("mach es kürzer") folgen der Route der vorherigen User-Nachricht — so bleibt ein
Coding-Gespräch beim Coder, ohne dass der Router Zustand speichern muss (Open WebUI schickt die
ganze History mit). Ist ein Ziel offline, wird das andere genommen. Nur Standardbibliothek.

Start: python3 qwen_router.py [--port 8083]   (startet automatisch mit ai-qwen-mlx / ai-start)
"""
import argparse, json, sys, time, http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from qwen_routing import route

TARGETS = {
    "daily": {"port": 8081, "model": "mlx-community/Qwen3.8-27B-4bit"},
    "coder": {"port": 8082, "model": "mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit"},
}
MODEL_ID = "qwen-auto"


def log(msg):
    print(f"[qwen-auto {time.strftime('%H:%M:%S')}] {msg}", flush=True)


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
    # Route der früheren Nachrichten (älteste zuerst) als "last" weiterreichen
    last = None
    for u in users[:-1]:
        last = route(u, last)
    return route(users[-1], last)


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
        if self.path.rstrip("/") in ("/v1/models", "/models"):
            self.send_json(200, {"object": "list", "data": [
                {"id": MODEL_ID, "object": "model", "created": int(time.time()), "owned_by": "local",
                 "meta": {"description": "Auto-Routing: Qwen3.8-27B (Daily) / Qwen3-Coder-30B (Coder)"}}]})
        elif self.path.rstrip("/") in ("/health", ""):
            self.send_json(200, {"daily": is_up(8081), "coder": is_up(8082)})
        else:
            self.send_json(404, {"error": "not found"})

    def do_POST(self):
        if self.path.rstrip("/") not in ("/v1/chat/completions", "/chat/completions"):
            return self.send_json(404, {"error": "not found"})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        except ValueError:
            return self.send_json(400, {"error": "invalid json"})

        target = pick_target(body.get("messages", []))
        if not is_up(TARGETS[target]["port"]):
            other = "coder" if target == "daily" else "daily"
            if not is_up(TARGETS[other]["port"]):
                return self.send_json(503, {"error": {"message": "Weder Daily (:8081) noch Coder (:8082) laufen — ai-qwen-mlx starten"}})
            log(f"{target} offline → {other}")
            target = other
        t = TARGETS[target]
        body["model"] = t["model"]
        log(f"→ {target:5} (stream={bool(body.get('stream'))}, msgs={len(body.get('messages', []))})")

        try:
            up = http.client.HTTPConnection("127.0.0.1", t["port"], timeout=600)
            up.request("POST", "/v1/chat/completions", body=json.dumps(body),
                       headers={"Content-Type": "application/json", "Authorization": "Bearer dummy"})
            resp = up.getresponse()
            self.send_response(resp.status)
            self.send_header("Content-Type", resp.getheader("Content-Type", "application/json"))
            self.send_header("X-Qwen-Route", target)
            self.end_headers()
            while True:
                chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
            up.close()
        except (BrokenPipeError, ConnectionResetError):
            log("Client hat die Verbindung geschlossen")
        except OSError as e:
            log(f"Fehler bei {target}: {e}")
            try:
                self.send_json(502, {"error": {"message": f"{target}: {e}"}})
            except OSError:
                pass


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8083)
    p.add_argument("--host", default="0.0.0.0")
    a = p.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    log(f"lauscht auf http://{a.host}:{a.port}/v1 — Modell '{MODEL_ID}'")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())

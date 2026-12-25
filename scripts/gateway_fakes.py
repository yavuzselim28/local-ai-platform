"""Simulated services and small helpers for the gateway tests."""
import json
import os
import socket
import sys
import threading
import time

os.environ["AI_LANG"] = "de"   # imported first by the gateway tests: this way the translations are checked as well
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

socket.getfqdn = lambda name="": name or "localhost"     # every test server asks; on GitHub each lookup takes seconds


# ── On-demand coder (simulated process) ────────────────────────
class FakeProc:
    def __init__(self):
        self.alive = True
        self.terminated = 0

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.terminated += 1
        self.alive = False

    def kill(self):
        self.alive = False

    def wait(self, timeout=None):
        return 0


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ── Thinking budget and qwen-fast ──────────────────────────────
class FakeThinker:
    """Simulated Daily: thinks forever (reasoning every 20 ms), unless enable_thinking=false → answers at once."""
    def __init__(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        fake = self
        self.bodies = []
        self.fail_direct = None      # (status, body): answer to requests without thinking
        self.break_off = None        # "reset" before the answer, "early" in the middle of it (requests without thinking)

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(b'{"data": []}')

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                fake.bodies.append(body)
                if fake.fail_direct and (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
                    self.send_response(fake.fail_direct[0]); self.end_headers(); self.wfile.write(fake.fail_direct[1])
                    return
                if fake.break_off and (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
                    if fake.break_off == "early":
                        self.send_response(200); self.end_headers()
                        self.wfile.write(b'data: {"choices": [{"delta": {"content": "Halbe Ant"}}]}\n\n'); self.wfile.flush()
                    return          # "reset": no answer at all, http.client reports that as a ConnectionResetError
                self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
                ev = lambda d: ("data: " + json.dumps({"choices": [{"delta": d}]}) + "\n\n").encode()
                try:
                    if (body.get("chat_template_kwargs") or {}).get("enable_thinking") is False:
                        system = body["messages"][0]["content"] if body["messages"][0]["role"] == "system" else ""
                        hard = "schwer" in body["messages"][-1]["content"]
                        if "[DENKEN]" in system and hard:            # triage: needs thinking
                            self.wfile.write(ev({"content": "[DEN"})); self.wfile.flush()
                            self.wfile.write(ev({"content": "KEN]"}) + b"data: [DONE]\n\n")
                            return
                        self.wfile.write(ev({"content": "Antwort"}) + b"data: [DONE]\n\n")
                        return
                    for i in range(200):
                        self.wfile.write(ev({"reasoning": f"Gedanke {i}. "})); self.wfile.flush()
                        time.sleep(0.02)
                except OSError:
                    pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.srv.shutdown(); self.srv.server_close()


# ── Memory (MemPalace) ─────────────────────────────────────────
class FakePalace:
    """Minimal MemPalace stand-in: POST /mcp (tools/call) and GET /healthz, records all calls."""
    def __init__(self, results=None):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        palace = self
        self.calls, self.results = [], results or []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                self.send_response(200 if self.path == "/healthz" else 404)
                self.end_headers()

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name, args = req["params"]["name"], req["params"]["arguments"]
                palace.calls.append((name, args))
                payload = {"results": palace.results} if name == "mempalace_search" else {"success": True}
                body = json.dumps({"jsonrpc": "2.0", "id": req["id"],
                                   "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def hit(text, distance=0.3):
    return {"text": text, "distance": distance, "filed_at": "2026-12-01T10:00:00+00:00"}


# ── Images → vision ───────────────────────────────────────────
def img_msg(text="Was steht hier?"):
    return {"role": "user", "content": [{"type": "text", "text": text},
                                        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}

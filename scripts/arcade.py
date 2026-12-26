"""Local dashboard: shows what runs, and the meeting room where the user can write. Run ai dashboard or open arcade.html for a simulation."""
import argparse
import contextlib
import errno
import hmac
import http.client
import json
import os
import re
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from arcade_sessions import observe
from gateway import config
from gateway.stats import ACTIVITIES
from i18n import catalog, lang, tr
from meeting import AGENTS as PEOPLE
from meeting import Room, database
from meeting_answers import Answers

ROOT = Path(__file__).resolve().parents[1]
QUALITY = Path.home() / "Library/Application Support/local-ai-platform/quality"
MODELS = ("daily", "coder", "vision", "memory")
OPS = {"health", "patch", "rotate", "scan", "recovery"}
STEPS = {"release", "brew", "docker", "webui", "kubernetes", "mlx", "mempalace"}      # of a patch run, besides the agents
AGENTS = {"health", "rotate", "scan", "recovery", "eval"}
HEALTH_S = 3
REQUEST_S = 30        # whatever the browser asks for
PORT = 8787
HTML = Path(__file__).with_suffix(".html")


def tail(path):
    try:
        with path.open("rb") as f:
            f.seek(max(0, os.fstat(f.fileno()).st_size - 32768))
            return f.read().decode(errors="replace").splitlines()
    except OSError:
        return []


def recent(lines):
    events = []
    for line in reversed(lines):
        with contextlib.suppress(ValueError, TypeError, KeyError, AttributeError):
            data = json.loads(line)
            name = "ocr" if data.get("event") == "ocr" else data.get("target")
            if data.get("event") not in ("ocr", "request") or name not in (*MODELS, "ocr"):
                continue
            ts, duration = float(data["ts"]), float(data["seconds"])
            if 0 < ts < 1e11 and 0 <= duration < 86400:
                events.append([ts, name, round(duration, 2), bool(data.get("error"))])
                if len(events) == 6:
                    break
    return events


def review(path):
    # The progress log is shared across checkouts. Never return free-form log text.
    with contextlib.suppress(OSError):
        if 0 <= time.time() - path.stat().st_mtime < 1200:
            for line in reversed(tail(path)):
                if not re.match(r"^\d\d:\d\d:\d\d ", line):
                    continue
                m = re.match(r"^.{9}(Codex|Claude|Qwen|Offline-[Tt]ests) (?:reviews|prüft|running|laufen) .*…$", line)
                if m:
                    part = re.search(r"(?:part|Teil) (\d{1,5}) (?:of|von) (\d{1,5})", line)
                    return {m[1].lower().split("-")[0]: "/".join(part.groups()) if part else ""}
                break
    return {}


def python_args(lines):
    """The arguments of every Python process: script first."""
    for line in lines:
        match = re.match(r"^\s*(?:\S*/)?[Pp]ython[\d.]*\s+(?:-[IBu] +)?(.+)$", line)
        if not match or not match[1].strip():
            continue
        known = re.match(r"(/.*?/ops/(?:ops|agents/evaluation|agents/quality)\.py)(?: +(.*))?$", match[1])
        if known and " " in known[1] and Path(known[1]).is_file():       # the path itself may contain spaces
            yield [known[1], *(known[2] or "").split()]
        else:
            yield match[1].split()


@lru_cache(maxsize=64)
def checkout(script, entry):
    """The checkout that this script is the entry point of: dev, prod or a worktree."""
    root = Path(script[:-len(entry)]) if script.startswith("/") and script.endswith("/" + entry) else None
    return root if root and (root / "ops/agents/patch.py").is_file() else None


def current_step(root):
    with contextlib.suppress(OSError, ValueError, AttributeError):
        name = json.loads((root / "ops/state/step.json").read_text()).get("step")
        return name if isinstance(name, str) and name in STEPS | AGENTS else ""
    return ""


def jobs(lines):
    # Match the Python interpreter and exact entry point. Never send process arguments to the browser.
    active = {}
    for args in python_args(lines):
        if args[0].endswith("evaluation.py") and checkout(args[0], "ops/agents/evaluation.py") and "--last" not in args:
            active["eval"] = ""
        root = checkout(args[0], "ops/ops.py") if len(args) > 1 and args[1] in OPS else None
        if not root:
            continue
        active[args[1]] = "dry" if "--dry-run" in args else ""
        now = current_step(root) if args[1] == "patch" else ""
        if now in AGENTS:
            active.setdefault(now, "")
        elif now and not active["patch"]:
            active["patch"] = now
    return active


def reviewing(lines):
    """Is a review at work? Its log alone does not say so: an aborted one leaves its last line there."""
    return any(re.search(r"(^|/)ops/agents/quality\.py$", args[0])
               and not {"--watch", "--status", "--risks", "--decide", "--accept", "--fixed"} & set(args) for args in python_args(lines))


def hang_up(sock):
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


@contextlib.contextmanager
def at_most(seconds, sock):
    """The timeout of a socket starts again with every byte, this one does not."""
    end = threading.Timer(seconds, hang_up, [sock])
    end.daemon = True
    end.start()
    try:
        yield
    finally:
        end.cancel()


def health():
    with contextlib.suppress(OSError, http.client.HTTPException, ValueError, AttributeError):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", config.GATEWAY_PORT, timeout=1.5)) as conn:
            conn.connect()
            with at_most(HEALTH_S, conn.sock):
                conn.request("GET", "/health", headers=config.dashboard_headers())      # a proof, never the key itself
                response = conn.getresponse()
                data = json.loads(response.read(8192)) if response.status == 200 else None
            return data if isinstance(data, dict) else None
    return None


def activity(raw):
    if not isinstance(raw, dict):
        return None
    active, finished = raw.get("active"), raw.get("recent")
    if not isinstance(active, dict) or not isinstance(finished, list):
        return None
    return {"active": {k: v for k, v in active.items() if k in ACTIVITIES and type(v) is int and v > 0},
            "recent": [k for k in finished if k in ACTIVITIES][:len(ACTIVITIES)]}


room_file = lru_cache(maxsize=1)(database)
answers = Answers(lambda: Room(room_file()))


def token_file():
    """New with every start. Other accounts of this Mac reach the port, but not this file. It lies next to the meeting room: the
    dashboard of another clone of the repository has another one, so nobody ends up in the wrong room."""
    return room_file().with_name("arcade-token")


def meeting():
    """The latest messages of the meeting room: what was written there on purpose, for everybody who takes part."""
    with contextlib.suppress(OSError, sqlite3.Error, subprocess.SubprocessError):
        view = Room(room_file()).read(last=30)
        return {**answers.state(view["id"]), "id": view["id"], "open": bool(view["open"]), "topics": len(view["topics"]),
                "messages": [[m["ts"], m["author"], m["kind"], m["text"] if len(m["text"]) <= 1500 else m["text"][:1500] + " … [" + tr("more: ai meeting history {n}", n=view["id"]) + "]"] for m in view["messages"]]}
    return None


def snapshot():
    sessions, commands = observe()
    status = health()
    models = {k: status[k] for k in MODELS if isinstance(status.get(k), bool)} if status is not None else None
    current = activity(status.get("activity")) if status else None
    return {"sessions": sessions, "models": models, "activity": current,
            "jobs": jobs(commands) if commands is not None else None,
            "review": review(QUALITY / "progress.log") if commands and reviewing(commands) else {},
            "meeting": meeting(),
            "events": recent(tail(Path(config.STATS_FILE)))}


def page_texts(html):
    """Every text of the page that is shown: data-t elements and T('…') in the script."""
    return re.findall(r"data-t>([^<]+)<", html) + re.findall(r"\bT\('([^']+)'", html)


def page():
    html, code = HTML.read_text(), lang()
    known = catalog(code)
    texts = json.dumps({t: known[t] for t in page_texts(html) if t in known}, ensure_ascii=False).replace("<", "\\u003c")
    return html.replace("const texts={}", f"const texts={texts}", 1).replace('<html lang="en">', f'<html lang="{code}">', 1).encode()


def new_token():
    token = secrets.token_urlsafe(24)
    path = token_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        out.write(token)
    return token


def open_page(url):
    """Through standard input: the arguments of a process can be seen by every account."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["/usr/bin/osascript", "-"], input=f'open location "{url}"', text=True, capture_output=True, timeout=20)


def write_meeting(data):
    """What the user writes on the page. Decisions stay with ai meeting decide."""
    room, action, topic, agents = Room(room_file()), data.get("action"), data.get("topic"), data.get("agents", [])
    if not isinstance(agents, list) or any(a not in PEOPLE for a in agents):
        raise ValueError(tr("Invalid meeting message."))
    if action == "start":
        topic = room.start(data.get("text"))
        answers.ask(topic, room.first, agents)
    elif action == "send":
        answers.ask(topic, room.post(topic, data.get("text")), agents)
    elif action == "stop" and type(topic) is int and 0 <= topic < 2**63:
        room.stop(topic)
        answers.cancel(topic)
    else:
        raise ValueError(tr("Invalid meeting message."))


class Handler(BaseHTTPRequestHandler):
    token = ""
    timeout = 10        # a connection that says nothing must not stay

    def handle(self):
        with at_most(REQUEST_S, self.connection), contextlib.suppress(ConnectionError):
            super().handle()

    def host_ok(self):
        return self.headers.get("Host") in (f"127.0.0.1:{PORT}", f"localhost:{PORT}")

    def token_ok(self):
        return bool(self.token) and secrets.compare_digest(self.headers.get("X-Arcade-Token", "").encode(), self.token.encode())

    def do_POST(self):
        length = self.headers.get("Content-Length", "")
        length = int(length) if length.isdecimal() and len(length) < 8 else 0
        body = self.rfile.read(min(length, 65536))          # also of a refused request, otherwise the answer may not arrive
        if not self.host_ok() or not self.token_ok() or self.headers.get("Origin") != f"http://{self.headers['Host']}":
            return self.send_error(403)
        if self.path != "/meeting" or not 0 < length <= 32768:
            return self.send_error(400)
        try:
            data = json.loads(body)
            write_meeting(data if isinstance(data, dict) else {})
            code, reply = 200, {"meeting": meeting()}
        except (json.JSONDecodeError, UnicodeDecodeError):
            return self.send_error(400)
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
            code, reply = 409, {"error": str(error)}
        self.respond("application/json", json.dumps(reply).encode(), code)

    def do_GET(self):
        if not self.host_ok():
            return self.send_error(403)
        if self.path == "/":
            kind, body = "text/html", page()
        elif re.fullmatch("/alive/[0-9a-f]{32}", self.path) and self.token:
            kind, body = "text/plain", answer(self.token, self.path[7:])
        elif self.path == "/state":
            if not self.token_ok():
                return self.send_error(403)
            kind, body = "application/json", json.dumps(snapshot()).encode()
        else:
            return self.send_error(404)
        self.respond(kind, body)

    def respond(self, kind, body, code=200):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(body)))
        with contextlib.suppress(ConnectionError):      # the page was closed meanwhile
            self.end_headers()
            self.wfile.write(body)

    def log_message(self, *args):
        pass


def build_parser():
    parser = argparse.ArgumentParser(prog="ai dashboard", allow_abbrev=False)
    parser.add_argument("--no-open", action="store_true", help=tr("skip opening the browser"))
    return parser


def answer(token, nonce):
    return hmac.new(token.encode(), nonce.encode(), "sha256").hexdigest().encode()


def already_running(token):
    """Is it ours? It has to prove that it knows the token, which is not sent: anybody could be listening there."""
    nonce = secrets.token_hex(16)
    with contextlib.suppress(OSError, http.client.HTTPException):
        with contextlib.closing(http.client.HTTPConnection("127.0.0.1", PORT, timeout=3)) as conn:
            conn.connect()
            with at_most(HEALTH_S, conn.sock):
                conn.request("GET", "/alive/" + nonce)
                return bool(token) and hmac.compare_digest(conn.getresponse().read(100), answer(token, nonce))
    return False


def greet(url, token, message, quiet):
    url += f"/#{token}"         # the part after # stays in the browser
    print(f"{url} · {message}", flush=True)
    if not quiet:
        open_page(url)


def main(argv=None):
    args = build_parser().parse_args(argv)
    url, token = f"http://127.0.0.1:{PORT}", ""
    try:
        server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        with contextlib.suppress(OSError):
            token = token_file().read_text()
        if not already_running(token):
            print(tr("Port {port} is already in use", port=PORT), file=sys.stderr)
            return 1
        server = None
    if not server:
        greet(url, token, tr("Dashboard already running"), args.no_open)
        return 0
    ends = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    ends = {s: before for s, before in ends.items() if before != signal.SIG_IGN}        # nohup
    for sig in ends:            # also when the terminal window is closed: the answers have their own session
        signal.signal(sig, signal.default_int_handler)
    with server:
        try:
            with contextlib.suppress(KeyboardInterrupt):
                token = Handler.token = new_token()
                greet(url, token, tr("Ctrl-C stops the dashboard server"), args.no_open)
                server.serve_forever()
        finally:
            for sig in ends:        # a second Ctrl-C must not interrupt the tidying up
                signal.signal(sig, signal.SIG_IGN)
            # whoever gets the port next must not pass for this dashboard
            with contextlib.suppress(OSError):
                if token_file().read_text() == token:
                    token_file().unlink()
            answers.close()
            for sig, before in ends.items():
                signal.signal(sig, before)
    return 0


if __name__ == "__main__":
    sys.exit(main())

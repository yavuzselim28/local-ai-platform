"""One private meeting room per Git repository, shared by its linked worktrees."""
import argparse
import contextlib
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

from i18n import tr

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ("claude", "codex")


def common(root):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return Path(subprocess.check_output(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                        text=True, timeout=3, env=env).strip()).resolve()


def database():
    key = hashlib.sha256(os.fsencode(common(ROOT))).hexdigest()[:24]
    return Path.home() / "Library/Application Support/local-ai-platform/meetings" / key / "room.sqlite"


def clean(text):
    # control characters could steer the terminal, and direction marks (but not the joiners of emoji) hide what it says
    if not isinstance(text, str) or not 1 <= len(text.strip()) <= 4000 or any(
            unicodedata.category(ch) in ("Cc", "Cs") and ch not in "\r\n\t" or ch in "\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069" for ch in text):
        raise ValueError(tr("Enter 1 to 4000 printable characters."))
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


class Room:
    def __init__(self, path):
        self.path = path
        self.first = 0          # ID of the message that opened the last topic

    @contextlib.contextmanager
    def connect(self, write=False):
        if write:
            self.path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.path.touch(mode=0o600, exist_ok=True)
        mode = "rw" if write else "ro"
        with contextlib.closing(sqlite3.connect(self.path.as_uri() + "?mode=" + mode, uri=True, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            if write:
                db.execute("CREATE TABLE IF NOT EXISTS topics(id INTEGER PRIMARY KEY, open INTEGER)")
                db.execute("CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY, topic INTEGER, author TEXT, "
                           "kind TEXT, text TEXT, ts INTEGER)")
                db.execute("CREATE INDEX IF NOT EXISTS by_topic ON messages(topic, id)")
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db

    @staticmethod
    def current(db, topic=None):
        if topic is not None and not 0 <= topic < 2**63:
            raise ValueError(tr("No meeting found."))
        row = db.execute("SELECT id, open FROM topics WHERE ? IS NULL OR id=? "
                         "ORDER BY open DESC, id DESC LIMIT 1", (topic, topic)).fetchone()
        return dict(row) if row else {"id": 0, "open": 0}

    def read(self, topic=None, after=0, last=-1):
        """last: only so many of the newest messages."""
        if not self.path.exists():
            return {"id": 0, "open": 0, "topics": [], "messages": []}
        with self.connect() as db:
            result = self.current(db, topic)
            rows = db.execute("SELECT * FROM messages WHERE topic=? AND id>? ORDER BY id DESC LIMIT ?", (result["id"], after, last)).fetchall()[::-1]
            topics = db.execute("SELECT id FROM topics WHERE open=1 ORDER BY id")
            return {**result, "topics": [row[0] for row in topics], "messages": [dict(row) for row in rows]}

    def start(self, text):
        text = clean(text)
        with self.connect(True) as db:
            topic = db.execute("INSERT INTO topics(open) VALUES(1)").lastrowid
            self.first = db.execute("INSERT INTO messages(topic, author, kind, text, ts) VALUES(?, 'user', 'topic', ?, ?)",
                                    (topic, text, int(time.time()))).lastrowid
            return topic

    def stop(self, topic):
        with self.connect(True) as db:
            if not db.execute("UPDATE topics SET open=0 WHERE id=? AND open=1", (topic,)).rowcount:
                raise ValueError(tr("This meeting is closed."))

    def post(self, topic, text, author="user", kind="message"):
        if author not in (*AGENTS, "user") or kind not in ("message", "proposal", "review", "decision"):
            raise ValueError(tr("Invalid meeting message."))
        if author != "user" and kind == "decision":
            raise ValueError(tr("Only the user can record a decision."))
        if type(topic) is not int or not 0 <= topic < 2**63:
            raise ValueError(tr("Invalid meeting message."))
        with self.connect(True) as db:
            if not db.execute("SELECT 1 FROM topics WHERE id=? AND open=1", (topic,)).fetchone():
                raise ValueError(tr("This meeting is closed."))
            return db.execute("INSERT INTO messages(topic,author,kind,text,ts) VALUES(?,?,?,?,?)",
                              (topic, author, kind, clean(text), int(time.time()))).lastrowid


def launch(agent):
    # Scope the MCP configuration to this invocation, without editing global client settings.
    if common(Path.cwd()) != common(ROOT):
        raise ValueError(tr("Start the client in a worktree of this repository."))
    args = [str(ROOT / "scripts/meeting_mcp.py"), agent]
    if agent == "claude":
        settings = {"mcpServers": {"mac_setup_room": {"command": sys.executable, "args": args}}}
        os.execlp(agent, agent, "--mcp-config", json.dumps(settings))
    prefix = "mcp_servers.mac_setup_room."
    os.execlp(agent, agent, "-c", prefix + "command=" + json.dumps(sys.executable), "-c", prefix + "args=" + json.dumps(args))


def build_parser():
    parser = argparse.ArgumentParser(prog="ai meeting")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("start").add_argument("text", nargs="?")
    for action in ("send", "decide", "stop"):
        sub = commands.add_parser(action)
        sub.add_argument("--topic", type=int, help=tr("topic number (required if several are open)"))
        if action != "stop":
            sub.add_argument("text", nargs="?")
    for action in ("status", *AGENTS):
        commands.add_parser(action)
    commands.add_parser("history").add_argument("topic", type=int, nargs="?")
    return parser


def text_of(given):
    """Without a text on the command line it comes from standard input: every account of this Mac can see the arguments of a process."""
    if given is not None:
        return given
    if sys.stdin.isatty():
        print(tr("Message, end with Ctrl-D:"), file=sys.stderr)
    text = sys.stdin.read(100_001)
    if len(text) > 100_000:             # far more than a message may have, the rest is not even read
        raise ValueError(tr("Enter 1 to 4000 printable characters."))
    return text


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.command in AGENTS:
        return launch(a.command)
    room = Room(database())
    if a.command == "start":
        print(tr("Meeting #{topic} opened.", topic=room.start(text_of(a.text))))
        return
    writes = a.command in ("stop", "send", "decide")
    view = room.read(getattr(a, "topic", None), last=0 if writes else -1)
    if writes and a.topic is None and len(view["topics"]) > 1:
        raise ValueError(tr("Several topics are open. Choose one with --topic NUMBER."))
    topic = view["id"]
    if a.command == "stop":
        room.stop(topic)
        print(tr("Meeting closed."))
    elif a.command in ("send", "decide"):
        print("#" + str(room.post(topic, text_of(a.text), kind="decision" if a.command == "decide" else "message")))
    elif not topic:
        print(tr("No meeting found."))
    else:
        if len(view["topics"]) > 1:
            print(tr("Open topics") + " · " + ", ".join(map(str, view["topics"])))
        print(f"#{topic} · " + (tr("open") if view["open"] else tr("closed")))
        for m in view["messages"]:
            text = m["text"].replace("\n", "\n    | ")        # a line of the text must not look like a message of its own
            print(f"#{m['id']} {m['author']} [{m['kind']}] {text}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(str(error))
    except KeyboardInterrupt:
        sys.exit(130)

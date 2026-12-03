"""Gemeinsame Bausteine für die Ops-Agenten: Befehle ausführen, Ergebnisse, Versionen, Benachrichtigung, Zustand."""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

OPS_DIR = Path(__file__).resolve().parent
REPO_DIR = OPS_DIR.parent
STATE_DIR = OPS_DIR / "state"       # gitignored
REPORT_DIR = OPS_DIR / "reports"    # gitignored
ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:"
       + os.path.expanduser("~/.local/bin") + ":" + os.environ.get("PATH", "")}  # launchd hat ein minimales PATH

# Gedächtnis der lokalen AI (memory/install.sh)
MEMPALACE_PY = Path.home() / ".local/pipx/venvs/mempalace/bin/python"
MEMPALACE_PYTHON = "/opt/homebrew/opt/python@3.13/bin/python3.13"   # 3.15 hat noch nicht alle Wheels
MEMPALACE_URL = "http://127.0.0.1:8765"
MEMPALACE_LABEL = "com.yavuz.mempalace"
MEMPALACE_HOME = Path.home() / ".mempalace"
NO_MEMORY = {"X-Qwen-Memory": "off"}   # Router-Anfragen der Agenten nicht ins Gedächtnis der AI

OK, INFO, WARN, FAIL = "ok", "info", "warn", "fail"
LEVEL_ORDER = {OK: 0, INFO: 1, WARN: 2, FAIL: 3}
ICON = {OK: "✅", INFO: "ℹ️", WARN: "⚠️", FAIL: "❌"}


@dataclass
class Check:
    area: str          # z.B. "Kubernetes", "Speicher"
    name: str
    level: str         # ok | info | warn | fail
    message: str


@dataclass
class Update:
    component: str
    current: str
    latest: str
    kind: str          # patch | minor | major | unknown
    note: str = ""


@dataclass
class Result:
    agent: str
    started: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    checks: list[Check] = field(default_factory=list)
    updates: list[Update] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)   # was ein Agent tatsächlich getan hat

    def add(self, area: str, name: str, level: str, message: str) -> None:
        self.checks.append(Check(area, name, level, message))

    @property
    def level(self) -> str:
        return max((c.level for c in self.checks), key=LEVEL_ORDER.get, default=OK)

    def to_dict(self) -> dict:
        return asdict(self)


def run(cmd: list[str] | str, timeout: float = 60, cwd: str | Path | None = None,
        stderr: bool = True) -> tuple[int, str]:
    """Führt einen Befehl aus; gibt (Exit-Code, stdout+stderr) zurück, nie eine Exception.

    stderr=False: nur stdout — für JSON-Ausgaben, sonst landen Warnungen (z.B. von brew) hinter dem JSON.
    Bei Exit-Code ≠ 0 wird stderr trotzdem angehängt, damit Fehlermeldungen sichtbar bleiben."""
    try:
        p = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, timeout=timeout,
                           cwd=cwd, env=ENV)
        out = p.stdout + p.stderr if stderr or p.returncode != 0 else p.stdout
        return p.returncode, out.strip()
    except subprocess.TimeoutExpired:
        return 124, f"Timeout nach {timeout:g}s"
    except OSError as e:
        return 127, str(e)


def http_json(url: str, timeout: float = 15, data: dict | None = None,
              headers: dict | None = None) -> dict | list | None:
    req = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None,
                                 headers={"Content-Type": "application/json", "User-Agent": "mac-setup-ops",
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def http_status(url: str, timeout: float = 5) -> int | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "mac-setup-ops"}),
                                    timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return None


# ── Versionen ─────────────────────────────────────────────────
def parse_version(v: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", v or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def version_kind(current: str, latest: str) -> str | None:
    """None = aktuell; sonst patch/minor/major (unknown, wenn nicht vergleichbar)."""
    a, b = parse_version(current), parse_version(latest)
    if not a or not b:
        return "unknown" if current != latest else None
    if b <= a:
        return None
    if b[0] != a[0]:
        return "major"
    return "minor" if b[1] != a[1] else "patch"


# ── Zustand, Sperre, Benachrichtigung ─────────────────────────
def load_state(name: str) -> dict:
    try:
        return json.loads((STATE_DIR / f"{name}.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(name: str, data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / f"{name}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))


# ── Änderungsprotokoll (Audit-Trail) und Freigaben ────────────
def log_change(component: str, current: str, target: str, trigger: str, result: str, detail: str = "",
               assessment: dict | None = None) -> None:
    """Jede Änderung, die ein Agent einspielt (oder versucht), als eine JSON-Zeile in ops/state/changes.jsonl.

    trigger: "auto" | "freigegeben";  result: "ok" | "zurückgerollt" | "fehlgeschlagen"."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"time": datetime.now().isoformat(timespec="seconds"), "component": component, "from": current,
             "to": target, "trigger": trigger, "result": result, "detail": detail[:300]}
    if assessment:
        entry["assessment"] = {k: assessment.get(k) for k in ("security", "breaking", "affects_setup", "summary",
                                                              "source")}
    with open(STATE_DIR / "changes.jsonl", "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_changes(since: str = "") -> list[dict]:
    """Einträge aus changes.jsonl, optional nur ab ISO-Zeitpunkt `since`."""
    try:
        lines = (STATE_DIR / "changes.jsonl").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if e.get("time", "") >= since:
            out.append(e)
    return out


def pending_approvals() -> dict:
    """Updates, die auf "ops approve" warten: {Komponente: {current, target, kind, reason, summary, since}}."""
    return load_state("pending")


class Lock:
    """Verhindert, dass zwei Ops-Läufe gleichzeitig arbeiten."""

    def __init__(self, name: str = "ops"):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.path = STATE_DIR / f"{name}.lock"
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "w")
        try:
            fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Ein anderer Ops-Lauf ist noch aktiv — abgebrochen.")
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def notify(title: str, message: str, subtitle: str = "") -> None:
    def esc(s: str) -> str:
        return s.replace("\\", "\\\\").replace('"', '\\"')[:240]
    script = f'display notification "{esc(message)}" with title "{esc(title)}"'
    if subtitle:
        script += f' subtitle "{esc(subtitle)}"'
    run(["osascript", "-e", script], timeout=10)

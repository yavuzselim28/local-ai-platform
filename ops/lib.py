"""Shared building blocks for the ops agents: run commands, results, versions, notifications, state."""
from __future__ import annotations

import fcntl
import json
import os
import re
import subprocess
import sys
import time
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
       + os.path.expanduser("~/.local/bin") + ":" + os.environ.get("PATH", "")}  # launchd has a minimal PATH

sys.path.insert(0, str(REPO_DIR / "scripts"))
from settings import ENVIRONMENT  # noqa: E402

WEBUI_URL = f"http://localhost:{ENVIRONMENT.webui_port}"
BACKUP_DIR = Path.home() / "Backups" / ("" if ENVIRONMENT.name == "dev" else ENVIRONMENT.name)   # each keeps its last 5

# memory of the local AI (memory/install.sh)
MEMPALACE_PY = Path.home() / ".local/pipx/venvs/mempalace/bin/python"
MEMPALACE_PYTHON = "/opt/homebrew/opt/python@3.13/bin/python3.13"   # 3.15 doesn't have all wheels yet
MEMPALACE_URL = "http://127.0.0.1:8765"
MEMPALACE_LABEL = "local-ai-platform.mempalace"
MEMPALACE_HOME = Path.home() / ".mempalace"
NO_MEMORY = {"X-Qwen-Memory": "off"}   # keep the agents' gateway requests out of the AI's memory


def gateway_headers() -> dict:
    """Headers for the agents' chat requests to the gateway: not into memory + API key if one is configured."""
    sys.path.insert(0, str(REPO_DIR / "scripts"))
    from gateway import config
    return {**NO_MEMORY, **config.auth_headers()}

OK, INFO, WARN, FAIL = "ok", "info", "warn", "fail"
LEVEL_ORDER = {OK: 0, INFO: 1, WARN: 2, FAIL: 3}
ICON = {OK: "✅", INFO: "ℹ️", WARN: "⚠️", FAIL: "❌"}


@dataclass
class Check:
    area: str          # e.g. "Kubernetes", "Speicher"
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
    actions: list[str] = field(default_factory=list)   # what an agent actually did

    def add(self, area: str, name: str, level: str, message: str) -> None:
        self.checks.append(Check(area, name, level, message))

    @property
    def level(self) -> str:
        return max((c.level for c in self.checks), key=LEVEL_ORDER.get, default=OK)

    def to_dict(self) -> dict:
        return asdict(self)


def run(cmd: list[str] | str, timeout: float = 60, cwd: str | Path | None = None,
        stderr: bool = True) -> tuple[int, str]:
    """Runs a command; returns (exit code, stdout+stderr), never raises.

    stderr=False: stdout only — for JSON output, otherwise warnings (e.g. from brew) end up after the JSON.
    On a non-zero exit code stderr is appended anyway so error messages stay visible.
    kubectl always gets the cluster of this environment (settings.py), whatever context is active."""
    if isinstance(cmd, list) and cmd[0] == "kubectl":
        cmd = ["kubectl", *ENVIRONMENT.kubectl, *cmd[1:]]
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


# ── Versions ─────────────────────────────────────────────────
def parse_version(v: str) -> tuple[int, ...] | None:
    m = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", v or "")
    return tuple(int(x or 0) for x in m.groups()) if m else None


def version_kind(current: str, latest: str) -> str | None:
    """None = up to date; otherwise patch/minor/major (unknown if not comparable)."""
    a, b = parse_version(current), parse_version(latest)
    if not a or not b:
        return "unknown" if current != latest else None
    if b <= a:
        return None
    if b[0] != a[0]:
        return "major"
    return "minor" if b[1] != a[1] else "patch"


# ── State, lock, notification ─────────────────────────────────
def load_state(name: str) -> dict:
    try:
        return json.loads((STATE_DIR / f"{name}.json").read_text())
    except (OSError, ValueError):
        return {}


def save_state(name: str, data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    (STATE_DIR / f"{name}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))


# ── GitOps: GitHub → ArgoCD → Cluster ────────────────────────
WEBUI_VALUES = REPO_DIR / "charts/open-webui/values.yaml"
WEBUI_NS = "ai"                 # namespace, ArgoCD app, deployment and pod label of Open WebUI
WEBUI_APP = "open-webui"
ARGO_APPS = ("root", WEBUI_APP, "platform")


def git(*args: str, timeout: float = 120) -> tuple[int, str]:
    return run(["git", *args], cwd=REPO_DIR, timeout=timeout)


def argo_app(name: str) -> dict:
    """{"sync": "Synced", "health": "Healthy", "revision": "<commit>"} of an ArgoCD application (empty if it doesn't exist)."""
    rc, out = run(["kubectl", "get", "application", "-n", "argocd", name, "-o", "json"], timeout=15, stderr=False)
    try:
        st = json.loads(out).get("status", {}) if rc == 0 else {}
    except ValueError:
        return {}
    return {"sync": st.get("sync", {}).get("status", ""), "health": st.get("health", {}).get("status", ""),
            "revision": st.get("sync", {}).get("revision", "")}


def argo_refresh(name: str) -> None:
    """Make ArgoCD look for new commits right away (otherwise up to 3 min polling interval)."""
    run(["kubectl", "annotate", "application", "-n", "argocd", name, "argocd.argoproj.io/refresh=normal",
         "--overwrite"], timeout=20)


def _git_failure(what: str, out: str) -> str:
    """Print the full git output (incl. pre-push hook output) to stderr and return a short reason.

    Under launchd stderr goes to ~/Library/Logs/ops-daily.log, so the cause of a failed push stays readable
    there; the report only gets the short reason (failed hook steps, otherwise the end of the output)."""
    print(f"── {what} — vollständige Ausgabe ──\n{out.rstrip()}\n── Ende ──", file=sys.stderr, flush=True)
    failed = [ln.strip("▸ ✗").strip() for ln in out.splitlines() if ln.rstrip().endswith("✗")]
    detail = f"Hook-Prüfung fehlgeschlagen: {', '.join(failed)}" if failed else out[-150:]
    return f"{what}: {detail} (Details: ~/Library/Logs/{ENVIRONMENT.daily_job}.log)"


def gitops_push(path: Path, edit, message: str) -> tuple[bool, str]:
    """Change a repo file via edit(text) -> text, commit and push only that file.

    Returns (True, commit hash); on failure (False, reason) and the repo is back to its previous state."""
    rel = str(path.relative_to(REPO_DIR))
    if git("branch", "--show-current") != (0, "main"):
        return False, "Automatischer Push nur aus main"
    rc, out = git("pull", "--ff-only", "-q", "origin", "main")
    if rc != 0:
        return False, _git_failure("git pull fehlgeschlagen", out)
    # Scheduled updates must never publish unrelated work awaiting review.
    if git("rev-parse", "HEAD") != git("rev-parse", "refs/remotes/origin/main"):
        return False, "Lokale Commits warten auf manuellen Push — nichts veröffentlicht"
    if git("diff", "--quiet", "HEAD", "--", rel)[0] or git("diff", "--cached", "--quiet", "--", rel)[0]:
        return False, f"{rel} hat uncommittete Änderungen — nichts angefasst"
    old = path.read_text()
    new = edit(old)
    if new == old:
        return False, f"{rel}: nichts zu ändern"
    path.write_text(new)
    rc, out = git("commit", "-q", "-m", message, "--", rel)
    if rc != 0:
        path.write_text(old)
        return False, _git_failure("git commit fehlgeschlagen", out)
    rc, out = git("push", "-q", "origin", "main", timeout=480)
    if rc != 0:
        git("reset", "-q", "--soft", "HEAD~1")        # only undo our own commit, touch nothing else
        git("restore", "--staged", "--", rel)
        path.write_text(old)
        return False, _git_failure("git push fehlgeschlagen", out)
    return True, git("rev-parse", "HEAD")[1]


def gitops_revert(commit: str, message: str) -> tuple[bool, str]:
    """Undo a commit via git revert and push → ArgoCD rolls the old state back out."""
    git("pull", "--ff-only", "-q")
    rc, out = git("revert", "--no-edit", commit)
    if rc != 0:
        git("revert", "--abort")
        return False, _git_failure("git revert fehlgeschlagen", out)
    git("commit", "-q", "--amend", "-m", message)
    rc, out = git("push", "-q", "origin", "main", timeout=480)
    if rc != 0:
        return False, _git_failure("git push (Revert) fehlgeschlagen", out)
    return True, git("rev-parse", "HEAD")[1]


# ── Change log (audit trail) and approvals ────────────
def log_change(component: str, current: str, target: str, trigger: str, result: str, detail: str = "",
               assessment: dict | None = None) -> None:
    """Every change an agent applies (or attempts) as one JSON line in ops/state/changes.jsonl.

    trigger: "auto" | "freigegeben" | "manuell";  result: "ok" | "zurückgerollt" | "fehlgeschlagen"."""
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"time": datetime.now().isoformat(timespec="seconds"), "component": component, "from": current,
             "to": target, "trigger": trigger, "result": result, "detail": detail[:300]}
    if assessment:
        entry["assessment"] = {k: assessment.get(k) for k in ("security", "breaking", "affects_setup", "summary",
                                                              "source")}
    with open(STATE_DIR / "changes.jsonl", "a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def load_changes(since: str = "") -> list[dict]:
    """Entries from changes.jsonl, optionally only from ISO timestamp `since`."""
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
    """Updates waiting for "ops approve": {component: {current, target, kind, reason, summary, since}}."""
    return load_state("pending")


HOST_LOCK = Path.home() / "Library/Caches/local-ai-platform/host.lock"


class Lock:
    """Prevents two ops runs from working at the same time: per checkout, or with HOST_LOCK for the whole Mac (an update
    of Docker Desktop restarts every cluster). wait: seconds to wait for the other run instead of giving up."""

    def __init__(self, path: Path | None = None, wait: float = 0):
        self.path, self.wait = path or STATE_DIR / "ops.lock", wait
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = None

    def __enter__(self):
        self.fh = open(self.path, "w")
        end = time.monotonic() + self.wait
        while True:
            try:
                fcntl.flock(self.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.monotonic() >= end:
                    self.fh.close()
                    raise SystemExit("Ein anderer Ops-Lauf ist noch aktiv — abgebrochen.") from None
                time.sleep(min(2, self.wait))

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


def docker_desktop_update() -> tuple[str, str]:
    """(installed, available) Docker Desktop version via its own CLI; available is "" if up to date/unknown.

    Not via brew: the cask needs sudo (privileged helper), the built-in updater does not."""
    rc, out = run(["docker", "version", "--format", "{{.Server.Platform.Name}}"], timeout=20)
    m = re.search(r"Docker Desktop ([\d.]+)", out) if rc == 0 else None
    installed = m.group(1) if m else ""
    rc, out = run(["docker", "desktop", "update", "--check-only"], timeout=60)
    m = re.search(r"Docker Desktop ([\d.]+) is available", out) if rc == 0 else None
    return installed, (m.group(1) if m and installed and m.group(1) != installed else "")

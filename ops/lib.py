"""Shared building blocks for the ops agents: run commands, results, versions, notifications, state."""
from __future__ import annotations

import fcntl
import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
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
from i18n import tr  # noqa: E402
from settings import ENVIRONMENT  # noqa: E402

WEBUI_URL = f"http://localhost:{ENVIRONMENT.webui_port}"
BACKUP_DIR = Path.home() / "Backups" / ("" if ENVIRONMENT.name == "dev" else ENVIRONMENT.name)   # each keeps its last 5

# memory of the local AI (memory/install.sh)
PIPX_VENVS = Path.home() / ".local/pipx/venvs"
MEMPALACE_PY = PIPX_VENVS / "mempalace/bin/python"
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
        return 124, f"Timeout after {timeout:g}s"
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
def read_state(name: str) -> dict | None:
    """{} if there is none yet, None if there is one that cannot be read."""
    try:
        state = json.loads((STATE_DIR / f"{name}.json").read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) else None


def load_state(name: str) -> dict:
    return read_state(name) or {}


def set_step(state: dict) -> None:
    with contextlib.suppress(OSError):
        save_state("step", state)


@contextlib.contextmanager
def step(name: str):
    """What a run is busy with right now, for ai dashboard. Only a display: never a reason to stop."""
    before = load_state("step")
    set_step({"step": name})
    try:
        yield
    finally:
        set_step(before)


def save_state(name: str, data: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    path = STATE_DIR / f"{name}.json"
    # a full disk must not leave an empty file that reads as "no state"
    out = tempfile.NamedTemporaryFile("w", dir=STATE_DIR, prefix=f".{name}.", delete=False)
    try:
        with out:
            json.dump(data, out, indent=2, ensure_ascii=False)
        os.replace(out.name, path)
    finally:
        Path(out.name).unlink(missing_ok=True)


# ── Backup files ─────────────────────────────────────────────
def new_backup(folder: Path, prefix: str, suffix: str) -> Path:
    """Unused name <prefix>-YYYY-MM-DD_HHMMSS<suffix>; a second one within the same second gets -2, -3, …"""
    base = f"{prefix}-{datetime.now():%Y-%m-%d_%H%M%S}"
    path, n = folder / f"{base}{suffix}", 1
    while path.exists():
        n += 1
        path = folder / f"{base}-{n}{suffix}"
    return path


BACKUPS = {"webui": ".db", "mempalace": ".tar.gz"}      # kind → suffix


def automatic_name(name: str, prefix: str, suffix: str) -> re.Match | None:
    """Only names new_backup() gives (until 2026-12-24 without seconds) count, not those with a name added by hand
    (webui-…-before-x.db)."""
    return re.fullmatch(rf"{re.escape(prefix)}-(\d{{4}}-\d\d-\d\d_\d{{4}})(?:(\d\d)(?:-(\d+))?)?{re.escape(suffix)}", name)


def automatic_backups(folder: Path, prefix: str, suffix: str) -> list[Path]:
    """Oldest first."""
    found = [(m[1], m[2] or "00", int(m[3] or 1), p) for p in folder.glob("*") if (m := automatic_name(p.name, prefix, suffix))]
    return [p for *_, p in sorted(found)]


def proven_backups() -> dict[str, str] | None:
    """The last backup per kind that passed a trial (agents/recovery.py), None if the notes about it are damaged."""
    state = read_state("recovery")
    good = (state or {}).get("good", {})
    if state is None or not isinstance(good, dict) or not all(k in BACKUPS and automatic_name(str(v), k, BACKUPS[k]) for k, v in good.items()):
        return None
    return good


def prune_backups(folder: Path, prefix: str, suffix: str, keep: int) -> None:
    """Keep the last `keep` automatic backups, and the last one that was proven to work (agents/recovery.py). If nobody can
    tell which one that is, or it is gone, all stay."""
    if (good := proven_backups()) is None:
        return
    proven = good.get(prefix)
    if proven and not (folder / proven).is_file():      # until the next one is proven
        return
    for old in automatic_backups(folder, prefix, suffix)[:-keep]:
        if old.name != proven:
            old.unlink()


@contextlib.contextmanager
def private_file(dest: Path):
    """A new file for the block, only for the owner. It gets its name only once the block is through: an interrupted backup
    must not look like one."""
    part = dest.with_name(f".{dest.name}.part")
    for kind, suffix in BACKUPS.items():
        if automatic_name(dest.name, kind, suffix):
            for old in dest.parent.glob(".*.part"):       # of a run that was killed; runs never overlap
                if automatic_name(old.name[1:].removesuffix(".part"), kind, suffix):
                    old.unlink(missing_ok=True)
    try:
        part.unlink(missing_ok=True)
        part.touch(0o600)
        yield part
        os.replace(part, dest)
    finally:
        part.unlink(missing_ok=True)


# ── GitOps: GitHub → ArgoCD → Cluster ────────────────────────
PUSH_TIMEOUT_S = 480            # the pre-push hook runs all tests first
WEBUI_VALUES = REPO_DIR / "charts/open-webui/values.yaml"
WEBUI_NS = "ai"                 # namespace, ArgoCD app, deployment and pod label of Open WebUI
WEBUI_APP = "open-webui"
ARGO_APPS = ("root", WEBUI_APP, "platform", "gateway")


def git(*args: str, timeout: float = 120) -> tuple[int, str]:
    return run(["git", *args], cwd=REPO_DIR, timeout=timeout)


def argo_app(name: str) -> dict:
    """{"sync": "Synced", "health": "Healthy", "revision": "<commit>", "settled": True} of an ArgoCD application
    (empty if it doesn't exist). settled: no sync is running or requested and the status belongs to the current target."""
    rc, out = run(["kubectl", "get", "application", "-n", "argocd", name, "-o", "json"], timeout=15, stderr=False)
    try:
        app = json.loads(out) if rc == 0 else {}
    except ValueError:
        return {}
    if not app:
        return {}
    st, target = app.get("status", {}), app.get("spec", {}).get("source", {}).get("targetRevision")
    compared = st.get("sync", {}).get("comparedTo", {}).get("source", {}).get("targetRevision")
    settled = "operation" not in app and st.get("operationState", {}).get("phase") != "Running" and compared == target
    return {"sync": st.get("sync", {}).get("status", ""), "health": st.get("health", {}).get("status", ""),
            "revision": st.get("sync", {}).get("revision", ""), "settled": settled}


def argo_refresh(name: str) -> None:
    """Make ArgoCD look for new commits right away (otherwise up to 3 min polling interval)."""
    run(["kubectl", "annotate", "application", "-n", "argocd", name, "argocd.argoproj.io/refresh=normal",
         "--overwrite"], timeout=20)


def _git_failure(what: str, out: str) -> str:
    """Print the full git output (incl. pre-push hook output) to stderr and return a short reason.

    Under launchd stderr goes to ~/Library/Logs/ops-daily.log, so the cause of a failed push stays readable
    there; the report only gets the short reason (failed hook steps, otherwise the end of the output)."""
    print(tr("── {what} — full output ──\n{out}\n── End ──", what=what, out=out.rstrip()), file=sys.stderr, flush=True)
    failed = [ln.strip("▸ ✗").strip() for ln in out.splitlines() if ln.rstrip().endswith("✗")]
    detail = tr("hook check failed: {failed}", failed=', '.join(failed)) if failed else out[-150:]
    return f"{what}: {detail} (Details: ~/Library/Logs/{ENVIRONMENT.daily_job}.log)"


GITOPS_BRANCH = "main"          # what ArgoCD follows; agents publish nothing else


def gitops_blocked(*paths: str) -> str:
    """Reason why nothing may be committed and pushed from this checkout right now, "" if everything is clean.

    Checked before anything changes, so work in progress is neither published nor lost: the checkout must be on main, with
    nothing staged (git revert, the way back, refuses to work otherwise), no changes in `paths` and no unpushed commits.
    Changes to other files that are not staged are fine. Brings main up to date (fast-forward only)."""
    branch = git("symbolic-ref", "--quiet", "--short", "HEAD")[1]
    if branch != GITOPS_BRANCH:
        return tr("checkout is on {branch} instead of {gitops_branch} — nothing touched",
                  branch=branch or tr("no branch (detached HEAD)"), gitops_branch=GITOPS_BRANCH)
    if git("diff", "--cached", "--quiet")[0] != 0:
        return tr("staged changes that are not committed yet — nothing touched")
    for path in paths:
        if git("diff", "--quiet", "--", path)[0] != 0:
            return tr("{path} has uncommitted changes — nothing touched", path=path)
    rc, out = git("fetch", "-q", "origin", f"+refs/heads/{GITOPS_BRANCH}:refs/remotes/origin/{GITOPS_BRANCH}")
    if rc != 0:
        return _git_failure(tr("git fetch failed"), out)
    rc, ahead = git("rev-list", "--count", f"origin/{GITOPS_BRANCH}..HEAD")
    if rc != 0 or ahead != "0":
        return tr("{ahead} local commit(s) not pushed yet — nothing touched (push them yourself first)", ahead=ahead)
    rc, out = git("merge", "--ff-only", "-q", f"origin/{GITOPS_BRANCH}")
    return _git_failure(tr("git merge --ff-only failed"), out) if rc != 0 else ""


class Unverified(str):
    """Reason of a push whose result is unknown: the commit may be public, so nothing that belongs to it may be undone."""


def _published(commit: str) -> bool | None:
    """Is this commit part of main on the remote? None if that cannot be found out."""
    if git("fetch", "-q", "origin", f"+refs/heads/{GITOPS_BRANCH}:refs/remotes/origin/{GITOPS_BRANCH}")[0] != 0:
        return None
    # 0 = yes, 1 = no; anything else is an error of git and says nothing about the commit
    return {0: True, 1: False}.get(git("merge-base", "--is-ancestor", commit, f"origin/{GITOPS_BRANCH}")[0])


def _untouched(commit: str, files: list[str]) -> bool:
    """Is the checkout exactly as our commit left it (branch, HEAD, index and these files)?"""
    return (git("symbolic-ref", "--quiet", "--short", "HEAD") == (0, GITOPS_BRANCH) and git("rev-parse", "HEAD") == (0, commit)
            and git("diff", "--cached", "--quiet", commit)[0] == 0 and git("diff", "--quiet", "--", *files)[0] == 0)


def _publish(what: str, parent: str, ours) -> tuple[bool, str]:
    """Push our own commit (HEAD, on top of `parent`) and verify that exactly this commit is on the remote.

    ours(commit): does it contain what we committed? Somebody may have amended it meanwhile.

    Not published: the commit is undone locally, unless somebody worked in the checkout meanwhile. The remote decides, not
    the exit code: a push can arrive although the connection broke afterwards. Result unknown: Unverified."""
    commit = git("rev-parse", "HEAD")[1]
    # somebody switched the branch or committed meanwhile: HEAD is not ours to publish
    if (git("symbolic-ref", "--quiet", "--short", "HEAD") != (0, GITOPS_BRANCH) or git("rev-parse", f"{commit}~1") != (0, parent)
            or not ours(commit)):
        return False, tr("{what} stopped: the checkout was changed meanwhile — nothing pushed, please check", what=what)
    rc, out = git("push", "-q", "origin", f"{commit}:refs/heads/{GITOPS_BRANCH}", timeout=PUSH_TIMEOUT_S)
    published = _published(commit)
    if published:
        return True, commit
    if published is None:   # undoing it here could contradict what is already public
        return False, Unverified(_git_failure(tr("{what}: state on GitHub cannot be checked, local commit {commit} stays",
                                                 what=what, commit=commit[:7]), out))
    out = out or tr("commit {commit} is not on {gitops_branch}", commit=commit[:7], gitops_branch=GITOPS_BRANCH)
    rc, names = git("diff", "--name-only", parent, commit)
    files = names.splitlines()
    if rc != 0 or not files or not _untouched(commit, files):
        return False, _git_failure(tr("{what} failed, local commit {commit} stays (the checkout was changed meanwhile)",
                                      what=what, commit=commit[:7]), out)
    git("reset", "-q", "--soft", parent)                  # only undo our own commit, touch nothing else
    git("restore", "--staged", "--worktree", "--", *files)
    return False, _git_failure(tr("{what} failed", what=what), out)


def gitops_push(path: Path, edit, message: str) -> tuple[bool, str]:
    """Change a repo file via edit(text) -> text, commit and push only that file (agents and update-openwebui.sh).

    Returns (True, commit hash); on failure (False, reason) and the repo is back to its previous state."""
    rel = str(path.relative_to(REPO_DIR))
    if why := gitops_blocked(rel):
        return False, why
    old = path.read_text()
    new = edit(old)
    if new == old:
        return False, tr("{rel}: nothing to change", rel=rel)
    parent = git("rev-parse", f"origin/{GITOPS_BRANCH}")[1]    # not HEAD: a commit made since the check must not be published
    path.write_text(new)
    rc, out = git("commit", "-q", "-m", message, "--", rel)
    if rc != 0:
        path.write_text(old)
        return False, _git_failure(tr("git commit failed"), out)
    return _publish("git push", parent, lambda c: git("diff", "--name-only", parent, c) == (0, rel)
                    and git("show", f"{c}:{rel}") == (0, new.strip()))


def gitops_revert(commit: str, message: str) -> tuple[bool, str]:
    """Undo a commit via git revert and push → ArgoCD rolls the old state back out."""
    files = git("diff", "--name-only", f"{commit}~1", commit)[1].splitlines()
    if why := gitops_blocked(*files):
        return False, tr("revert of {commit} not possible: {why}", commit=commit[:7], why=why)
    parent = git("rev-parse", f"origin/{GITOPS_BRANCH}")[1]
    rc, tree = git("merge-tree", "--write-tree", f"--merge-base={commit}", parent, f"{commit}~1")   # what the revert has to give
    expected = tree if rc == 0 else ""      # git before 2.40 cannot tell: then what "git revert" made of it counts
    rc, out = git("revert", "--no-edit", commit)
    if rc != 0:
        git("revert", "--abort")
        return False, _git_failure(tr("git revert failed"), out)
    expected = expected or git("rev-parse", "HEAD^{tree}")[1]
    rc, out = git("commit", "-q", "--amend", "--only", "-m", message)      # --only: nothing somebody staged meanwhile
    if rc != 0:   # git's own message then: a rollback must not fail because of its wording
        _git_failure(tr("git commit --amend failed, the revert keeps the default message"), out)
    return _publish("git push (Revert)", parent, lambda c: git("rev-parse", f"{c}^{{tree}}") == (0, expected))


# ── Change log (audit trail) and approvals ────────────
def log_change(component: str, current: str, target: str, trigger: str, result: str, detail: str = "",
               assessment: dict | None = None) -> None:
    """Every change an agent applies (or attempts) as one JSON line in ops/state/changes.jsonl.

    trigger: "auto" | "approved" | "manual";  result: "ok" | "rolled back" | "failed" | "incomplete" | "unconfirmed".
    Always in English: these are values, status.py shows them in the language of the user."""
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
    """Updates waiting for "ai ops approve": {component: {current, target, kind, reason, summary, since}}."""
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
                    raise SystemExit(tr("Another ops run is still active — stopped.")) from None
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

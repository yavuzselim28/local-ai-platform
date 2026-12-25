"""Recovery agent: a daily backup of Open WebUI, and once a week the proof that the newest backups can be used.

The trial starts the real programs with a copy: Open WebUI in a container without network, MemPalace read-only on a free
port. Nothing of the running system is touched, and the copies are deleted afterwards. A backup is never deleted here
because a trial failed: a person decides.
"""
from __future__ import annotations

import contextlib
import gzip
import json
import secrets
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zlib
from pathlib import Path

from agents import webui_db
from agents.patch_base import Component, end_group, wait_until
from agents.versions import _image_tag
from i18n import tr
from lib import BACKUP_DIR, ENV, ENVIRONMENT, FAIL, INFO, MEMPALACE_PY, OK, WARN, WEBUI_APP, WEBUI_NS, automatic_backups, http_json, http_status, load_state, proven_backups, run, save_state

DAY = 86400
BACKUP_EVERY, TRIAL_EVERY = 0.8 * DAY, 6.5 * DAY       # a bit less than a day and a week: the run does not start to the second
IMAGE = "ghcr.io/open-webui/open-webui"
START_S, PULL_S = 180, 1200
# In the container: does it answer, and are the accounts and chats there?
COUNT_PY = """import json, sqlite3, urllib.request
assert json.load(urllib.request.urlopen('http://127.0.0.1:8080/health', timeout=5))['status']
db = sqlite3.connect('file:/app/backend/data/webui.db?mode=ro', uri=True)
print(json.dumps({t: db.execute('select count(*) from "%s"' % t).fetchone()[0] for t in ('user', 'chat')}))"""


class CannotTry(RuntimeError):
    """The trial could not take place. That says nothing about the backup."""


def newest(kind: str, suffix: str) -> Path | None:
    return next(reversed(automatic_backups(BACKUP_DIR, kind, suffix)), None)


def deleted(folder: str) -> bool:
    shutil.rmtree(folder, ignore_errors=True)
    return not Path(folder).exists()


def age(path: Path | None) -> float:
    return time.time() - path.stat().st_mtime if path else float("inf")


def counts(path: Path) -> dict[str, int]:
    import sqlite3
    with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as db:
        return {t: db.execute(f'select count(*) from "{t}"').fetchone()[0] for t in ("user", "chat")}


@contextlib.contextmanager
def cleaned_up(clean):
    """clean() → "" or what is left. That is always said, also if the trial itself went wrong."""
    try:
        yield
    except BaseException as e:
        if left := clean():
            raise (ValueError if isinstance(e, ValueError) else CannotTry)(f"{e}; {left}") from e
        raise
    if left := clean():
        raise CannotTry(left)


# ── Trials: "" with details if it works, ValueError if the backup is bad, CannotTry if it could not be tried ──
def try_webui(backup: Path, folder: Path) -> str:
    if why := webui_db.problem(backup):
        raise ValueError(why)
    before, data = counts(backup), folder / "data"
    data.mkdir()
    shutil.copyfile(backup, data / "webui.db")
    version = _image_tag(WEBUI_NS, WEBUI_APP)
    image = f"{IMAGE}:{version}"
    if not version:
        raise CannotTry(tr("the running version of Open WebUI is not known"))
    loaded = run(["docker", "image", "inspect", image], timeout=20)[0] != 0
    if loaded:                                                              # Kubernetes keeps its images under another name
        rc, out = run(["docker", "pull", "-q", image], timeout=PULL_S)
        if rc != 0:
            raise CannotTry(tr("the image of Open WebUI {version} cannot be loaded: {error}", version=version, error=out[-200:]))
    name = f"ai-recovery-{uuid.uuid4().hex[:8]}"
    seen: list[str] = []

    def answers() -> bool:
        code, text = run(["docker", "exec", name, "python3", "-c", COUNT_PY], timeout=20, stderr=False)
        seen[:] = [text.strip()] if code == 0 else []
        return bool(seen) or ended() == "false false"

    def ended() -> str:
        """"false false": it ended by itself. "… true": it needed more memory than it may have."""
        return run(["docker", "inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}}", name], timeout=20)[1]

    def removed() -> str:
        """Also after a failed start: the container can exist although docker did not answer in time."""
        def gone() -> bool:
            run(["docker", "rm", "-f", name], timeout=60)
            return run(["docker", "ps", "-aq", "--filter", f"name={name}"], timeout=20) == (0, "")
        if not wait_until(gone, 30, 3):
            return tr("the container {name} could not be removed", name=name)
        if loaded:
            run(["docker", "image", "rm", image], timeout=120)
        return ""
    with cleaned_up(removed):
        rc, out = run(["docker", "run", "-d", "--name", name, "--network", "none", "--memory", "3g", "-e", "OFFLINE_MODE=true",
                       "-e", "HF_HUB_OFFLINE=1", "-v", f"{data}:/app/backend/data", image], timeout=60)
        if rc != 0:
            raise CannotTry(tr("the container did not start: {error}", error=out[-200:]))
        if not wait_until(answers, START_S, 3) or not seen:
            log = run(["docker", "logs", "--tail", "5", name], timeout=20)[1]
            # still running but no answer, out of memory, docker gone: none of that is proven to be the fault of the backup
            raise (ValueError if ended() == "false false" else CannotTry)(tr("Open WebUI {version} does not start with it: {log}", version=version, log=" ".join(log.split())[-300:]))
        after = json.loads(seen[0])
    if after != before or not after["user"]:
        raise ValueError(tr("accounts or chats are missing after the start: {before} → {after}", before=before, after=after))
    return tr("Open WebUI {version} starts with it, {users} accounts, {chats} chats", version=version, users=after["user"], chats=after["chat"])


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post_status(url: str, data: dict) -> int | None:
    request = urllib.request.Request(url, data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return None


def try_mempalace(backup: Path, folder: Path) -> str:
    try:
        with gzip.open(backup) as raw:
            with tarfile.open(fileobj=raw) as tar:
                tar.extractall(folder, filter="data")
            while raw.read(1 << 20):        # to the end: only there is the checksum, and tar does not read that far
                pass
    except (EOFError, gzip.BadGzipFile, tarfile.TarError, zlib.error) as e:
        raise ValueError(tr("cannot be unpacked: {error}", error=f"{type(e).__name__}: {e}"[:200])) from e
    palace = folder / ".mempalace/palace"
    if not (palace / "chroma.sqlite3").is_file():
        raise ValueError(tr("the archive contains no palace"))
    program = MEMPALACE_PY.with_name("mempalace")
    if not program.is_file():
        raise CannotTry(tr("not installed (memory/install.sh)"))
    port, token = free_port(), secrets.token_urlsafe(32)        # nobody else on this Mac may read the copy
    url, auth = f"http://127.0.0.1:{port}", {"Authorization": f"Bearer {token}"}
    with open(folder / "log", "w") as log:
        proc = subprocess.Popen([str(program), "serve", "--host", "127.0.0.1", "--port", str(port), "--palace", str(palace), "--read-only"],
                                stdout=log, stderr=log, stdin=subprocess.DEVNULL, start_new_session=True, cwd=folder,
                                env={**ENV, "MEMPALACE_MCP_HTTP_TOKEN": token})
    with cleaned_up(lambda: "" if end_group(proc, 15) else tr(
            "the MemPalace started for the trial could not be ended (process {pid})", pid=proc.pid)):
        if not wait_until(lambda: proc.poll() is not None or http_status(f"{url}/healthz") == 200, START_S, 1) or proc.poll() is not None:
            raise ValueError(tr("MemPalace does not start with it: {log}", log=" ".join((folder / "log").read_text(errors="replace").split())[-300:]))
        state = http_json(f"{url}/statusz", headers=auth) or {}
        if not state.get("palace", {}).get("sqlite_integrity", {}).get("ok"):
            raise ValueError(tr("integrity check failed"))
        search = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mempalace_search", "arguments": {"query": "ops test", "limit": 1}}}
        if (status := post_status(f"{url}/mcp", search)) not in (401, 403):
            raise CannotTry(tr("MemPalace does not refuse a request without a password (HTTP {status})", status=status))
        reply = http_json(f"{url}/mcp", timeout=60, data=search, headers=auth)
        if not reply or "result" not in reply or reply["result"].get("isError"):
            raise ValueError(tr("search failed: {reply}", reply=str(reply)[:150]))
    return tr("MemPalace starts with it, and the search answers")


TRIALS = (("webui", ".db", "Open WebUI", try_webui), ("mempalace", ".tar.gz", "MemPalace", try_mempalace))


class Recovery(Component):
    def update(self) -> None:
        """The part of the daily run."""
        damaged = proven_backups() is None
        if damaged:
            self.r.add(tr("Backups"), tr("Backup trial"), WARN, tr("the notes about proven backups cannot be read. No old backup is deleted "
                                                                  "until all newest ones have passed a trial"))
        self.backup()
        if damaged or time.time() - load_state("recovery").get("trial", 0) > TRIAL_EVERY:
            self.act(tr("try out the newest backups with a copy"))
            if not self.dry_run and self.trials():
                save_state("recovery", {**load_state("recovery"), "trial": time.time()})

    def backup(self) -> None:
        """Without an update there would be no backup of the chats for weeks."""
        last = newest("webui", ".db")
        if age(last) < BACKUP_EVERY:
            return
        self.act(tr("back up the database of Open WebUI"))
        if self.dry_run:
            return
        if not self.job.k8s_ready():
            return self.r.add("Open WebUI", "Backup", WARN if age(last) > 3 * DAY else INFO,
                              tr("not possible, Kubernetes is not ready. Newest one: {name}", name=last.name if last else "–"))
        new = webui_db.backup()
        self.r.add("Open WebUI", "Backup", OK if new else FAIL, new.name if new else tr("backup failed. Newest one: {name}", name=last.name if last else "–"))

    def trials(self) -> bool:
        """True if all backups work. Otherwise the next daily run tries again. The last one that works is never pruned."""
        complete, known = True, proven_backups()
        good = dict(known or {})
        for kind, suffix, label, trial in TRIALS:
            if kind == "mempalace" and not (ENVIRONMENT.host and MEMPALACE_PY.exists()):
                if known is None and newest(kind, suffix):       # nobody knows which of them is the proven one
                    complete = False
                continue
            source = newest(kind, suffix)
            if not source:
                complete = False
                self.r.add(label, tr("Backup trial"), FAIL, tr("there is no backup"))
                continue
            d = ""
            try:
                d = tempfile.mkdtemp(prefix="ai-recovery-")
                self.r.add(label, tr("Backup trial"), OK, f"{source.name}: {trial(source, Path(d))}")
                good[kind] = source.name
            except ValueError as e:
                complete = False
                self.r.add(label, tr("Backup trial"), FAIL, f"{source.name}: {e}")
            except (CannotTry, OSError, subprocess.SubprocessError) as e:
                complete = False
                self.r.add(label, tr("Backup trial"), WARN, tr("{name} could not be tried: {error}", name=source.name, error=e))
            finally:
                if d and not wait_until(lambda d=d: deleted(d), 10, 2):
                    self.r.add(label, tr("Backup trial"), WARN, tr("the copy could not be deleted, please remove it: {folder}", folder=d))
        if known is not None or complete:       # damaged notes are only replaced by complete ones
            save_state("recovery", {**load_state("recovery"), "good": good})
        return complete

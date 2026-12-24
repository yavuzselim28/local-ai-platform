"""Backup and restore of the Open WebUI database (SQLite on the volume open-webui-data).

backup():  consistent copy through SQLite itself. The database runs in WAL mode: the newest writes can sit in
           webui.db-wal, so copying webui.db alone (until 2026-12-24) could miss them.
restore(): after a failed update, when the new version may already have migrated the database. Open WebUI is stopped,
           a helper pod swaps the file, Open WebUI starts again. The replaced file stays as webui.db.failed.
           It leaves the cluster as it found it: only its own changes (pause, scaling, helper pod) are taken back.
Everything written between backup and restore is lost, so callers restore only if the Open WebUI version changed and only
once the old version is confirmed to be back (PatchAgent.webui_db_back) — a newer one would migrate the file again."""
from __future__ import annotations

import contextlib
import hashlib
import json
import sqlite3
import time
import uuid
from collections.abc import Callable
from pathlib import Path

from lib import BACKUP_DIR, WEBUI_APP, WEBUI_NS, argo_refresh, new_backup, prune_backups, run

KEEP = 5
DATA = "/app/backend/data"
HELPER = "webui-db-restore"                     # + a random suffix: a pod of another run is never touched
SKIP = "argocd.argoproj.io/skip-reconcile"      # pauses ArgoCD for one application, otherwise it undoes the scaling
OWNER = "local-ai-platform/paused-by"           # set together with SKIP: tells our pause from somebody else's
ROLLOUT = "deployment.kubernetes.io/revision"   # Kubernetes counts it up with every change of the pod template
CLEANUP_TRIES = 3
PAUSED = "ArgoCD weiterhin pausiert"
STOPPED = "Open WebUI weiterhin gestoppt"
# Tables every supported Open WebUI version has (checked with the backups of 0.13 to 0.14). Deliberately few: a table
# renamed upstream must not turn every backup into a "broken" one.
TABLES = ("user", "auth", "chat")
INCOMPLETE = "live database incomplete"          # its log is missing: Open WebUI must not start on it
BACKUP_PY = f"""import sqlite3
src, dst = sqlite3.connect('{DATA}/webui.db'), sqlite3.connect('/tmp/webui-backup.db')
src.backup(dst)
dst.execute('pragma journal_mode=delete')
"""
# argv[1] = sha256 of the backup on the Mac: the copy on the volume must be exactly the file that was checked there
RESTORE_PY = f"""import hashlib, os, shutil, sqlite3, sys
new, live = '{DATA}/webui.db.restore', '{DATA}/webui.db'
with open(new, 'rb') as f:
    if hashlib.sha256(f.read()).hexdigest() != sys.argv[1]:
        sys.exit('copy on the volume differs from the backup')
db = sqlite3.connect('file:' + new + '?mode=ro&immutable=1', uri=True)
ok = db.execute('pragma integrity_check').fetchone()[0] == 'ok'
tables = {{r[0] for r in db.execute("select name from sqlite_master where type = 'table'")}}
db.close()
if not ok or not tables.issuperset({TABLES!r}):
    sys.exit('copy on the volume is not an intact Open WebUI database')
# kubectl cp brings the owner from the Mac along: the new file gets owner and rights of the one it replaces
like = os.stat(live if os.path.exists(live) else os.path.dirname(live))
os.chown(new, like.st_uid, like.st_gid)
os.chmod(new, like.st_mode & 0o666 if os.path.exists(live) else 0o644)
def drop(name):
    for suffix in ('-shm', '-wal', ''):
        if os.path.exists(name + suffix):
            os.remove(name + suffix)
if os.path.exists(live):
    old = sqlite3.connect(live, timeout=5)
    try:
        if old.execute('pragma wal_checkpoint(truncate)').fetchone()[0]:
            sys.exit('database is still in use, nothing exchanged')
    except sqlite3.OperationalError as e:       # locked, I/O error, disk full: not the moment to exchange files
        sys.exit('checkpoint failed, nothing exchanged: ' + str(e))
    except sqlite3.DatabaseError:               # damaged: exactly what a restore is for; the copies below keep it all
        pass
    finally:
        old.close()
    # Copies, not a move: until the last step the live file stays where it is, whatever fails before
    # .failed of an earlier restore goes only once the new copy is complete
    drop(live + '.saving')
    for suffix in ('', '-wal'):
        if os.path.exists(live + suffix):
            shutil.copy2(live + suffix, live + '.saving' + suffix)
    os.sync()
    drop(live + '.failed')
    for suffix in ('-wal', ''):
        if os.path.exists(live + '.saving' + suffix):
            os.replace(live + '.saving' + suffix, live + '.failed' + suffix)
try:
    for suffix in ('-shm', '-wal'):             # a leftover log must never be applied to the restored file
        if os.path.exists(live + suffix):
            os.remove(live + suffix)
    os.replace(new, live)
except OSError as e:
    try:
        if os.path.exists(live + '.failed-wal') and not os.path.exists(live + '-wal'):
            shutil.copy2(live + '.failed-wal', live + '-wal')
    except OSError:
        sys.exit('{INCOMPLETE}: ' + str(e))
    raise
print('restored')
"""


def _wait(check, timeout: float, interval: float = 2) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if check():
            return True
        time.sleep(interval)
    return False


def _pods() -> list[str]:
    rc, out = run(["kubectl", "get", "pod", "-n", WEBUI_NS, "-l", f"app={WEBUI_APP}", "-o", "name"], timeout=20,
                  stderr=False)
    return [p.split("/")[-1] for p in out.split()] if rc == 0 else ["?"]


def problem(path: Path) -> str:
    """Why this file is not a usable Open WebUI backup, "" if it is one. Never creates or changes anything.

    immutable: checks exactly the bytes that get copied. Without it SQLite puts -wal/-shm files next to the backup (also
    with mode=ro) and would read a -wal that restore() does not copy."""
    try:
        if not path.is_file():
            return "fehlt"
        if path.stat().st_size == 0:
            return "ist leer"
        with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("pragma integrity_check").fetchone()[0] != "ok":
                return "ist beschädigt"
            tables = {r[0] for r in db.execute("select name from sqlite_master where type = 'table'")}
    except (sqlite3.Error, OSError) as e:
        return f"ist beschädigt oder nicht lesbar ({e})"
    missing = [t for t in TABLES if t not in tables]
    return f"ist keine Open-WebUI-Datenbank (Tabellen fehlen: {', '.join(missing)})" if missing else ""


def intact(path: Path) -> bool:
    return not problem(path)


def prune(folder: Path) -> None:
    prune_backups(folder, "webui", ".db", KEEP)


def backup() -> Path | None:
    pod = next((p for p in _pods() if p != "?"), "")
    if not pod:
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = new_backup(BACKUP_DIR, "webui", ".db")
    rc, _ = run(["kubectl", "exec", "-n", WEBUI_NS, pod, "--", "python3", "-c", BACKUP_PY], timeout=120)
    if rc == 0:
        rc, _ = run(["kubectl", "cp", f"{WEBUI_NS}/{pod}:/tmp/webui-backup.db", str(dest)], timeout=120)
        run(["kubectl", "exec", "-n", WEBUI_NS, pod, "--", "rm", "-f", "/tmp/webui-backup.db"], timeout=20)
    if rc != 0 or not intact(dest):
        dest.unlink(missing_ok=True)    # a partial file would count as one of the KEEP backups and push out a good one
        return None
    prune(BACKUP_DIR)
    return dest


def _helper_spec(name: str, image: str) -> str:
    return json.dumps({"apiVersion": "v1", "spec": {
        "restartPolicy": "Never", "terminationGracePeriodSeconds": 0,
        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": f"{WEBUI_APP}-data"}}],
        "containers": [{"name": name, "image": image, "command": ["sleep", "900"],
                        "volumeMounts": [{"name": "data", "mountPath": DATA}]}]}})


def _pause_state() -> tuple[str, str]:
    """(pause annotation, who set it), "" if not set. Raises RuntimeError if it cannot be read."""
    rc, out = run(["kubectl", "-n", "argocd", "get", "application", WEBUI_APP, "-o", "json"], timeout=20, stderr=False)
    try:
        if rc == 0:
            notes = json.loads(out)["metadata"].get("annotations") or {}
            return notes.get(SKIP, ""), notes.get(OWNER, "")
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    raise RuntimeError(f"ArgoCD-Application nicht lesbar: {out[-150:]}")


def _deployment() -> tuple[int, str]:
    """(replicas, image) of Open WebUI. Raises RuntimeError if it cannot be read."""
    rc, out = run(["kubectl", "-n", WEBUI_NS, "get", "deployment", WEBUI_APP, "-o", "json"], timeout=20, stderr=False)
    try:
        if rc == 0:
            spec = json.loads(out)["spec"]
            return int(spec.get("replicas", 1)), spec["template"]["spec"]["containers"][0]["image"]
    except (ValueError, KeyError, IndexError, TypeError):
        pass
    raise RuntimeError(f"Deployment nicht lesbar: {out[-150:]}")


def rollout() -> str:
    """Number of the current rollout of Open WebUI, "" if unknown. Unchanged = no other version was started in between."""
    rc, out = run(["kubectl", "-n", WEBUI_NS, "get", "deployment", WEBUI_APP, "-o", "json"], timeout=20, stderr=False)
    try:
        return str((json.loads(out)["metadata"].get("annotations") or {}).get(ROLLOUT, "")) if rc == 0 else ""
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""


def started(version: str) -> bool | None:
    """Did a container of this Open WebUI version ever start? None if no pod of it is there (any more) to tell."""
    rc, out = run(["kubectl", "get", "pod", "-n", WEBUI_NS, "-l", f"app={WEBUI_APP}", "-o", "json"], timeout=20, stderr=False)
    try:
        if rc != 0:
            return None
        found = None
        for pod in json.loads(out)["items"]:
            if _tag(pod["spec"]["containers"][0]["image"]) != version:
                continue
            states = pod.get("status", {}).get("containerStatuses") or []
            if any(c.get("containerID") or c.get("restartCount") for c in states):
                return True
            found = False
        return found
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None


class _Undo:
    """Steps that take back our own changes, run in reverse order of the changes; failures are kept, not swallowed.

    others(): somebody else changed the same thing meanwhile, so it is no longer ours to take back."""

    def __init__(self) -> None:
        self.steps: list[tuple[str, list[str], Callable[[], bool]]] = []

    def add(self, what: str, cmd: list[str], others: Callable[[], bool] = lambda: False) -> None:
        self.steps.append((what, cmd, others))

    def run(self) -> list[str]:
        failed = []
        for what, cmd, others in reversed(self.steps):
            for attempt in range(CLEANUP_TRIES):
                if attempt:
                    time.sleep(5)
                try:
                    if others():
                        break
                except RuntimeError as e:     # not readable: do not guess
                    out = str(e)
                    continue
                rc, out = run(cmd, timeout=60)
                if rc == 0:
                    break
            else:
                failed.append(f"{what}: {out[-150:]}")
        return failed


def _swap(path: Path, image: str, undo: _Undo) -> tuple[bool, str]:
    """Open WebUI is stopped: exchange the file on the volume through a helper pod."""
    helper = f"{HELPER}-{uuid.uuid4().hex[:8]}"
    delete = (f"Hilfs-Pod {helper} nicht gelöscht", ["kubectl", "-n", WEBUI_NS, "delete", "pod", helper, "--ignore-not-found"])
    rc, out = run(["kubectl", "-n", WEBUI_NS, "run", helper, f"--image={image}", "--restart=Never",
                   f"--overrides={_helper_spec(helper, image)}"], timeout=30)
    if rc != 0:
        # An error can hide that the pod was created after all. AlreadyExists means it is not ours.
        if "AlreadyExists" not in out:
            found, name = run(["kubectl", "-n", WEBUI_NS, "get", "pod", helper, "--ignore-not-found", "-o", "name"], timeout=20,
                              stderr=False)
            if found != 0 or name.strip():
                undo.add(*delete)
        return False, out[-200:]
    undo.add(*delete)
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    for cmd, timeout in (
            (["kubectl", "-n", WEBUI_NS, "wait", "--for=condition=Ready", f"pod/{helper}", "--timeout=180s"], 200),
            (["kubectl", "cp", str(path), f"{WEBUI_NS}/{helper}:{DATA}/webui.db.restore"], 120),
            (["kubectl", "-n", WEBUI_NS, "exec", helper, "--", "python3", "-c", RESTORE_PY, sha], 120)):
        rc, out = run(cmd, timeout=timeout)
        if rc != 0:
            # Partial copies would fill the volume Open WebUI goes on with. kubectl cp may also hang when it is full.
            if rc != 124 or RESTORE_PY not in cmd:   # the exchange may still be running after a timeout
                run(["kubectl", "-n", WEBUI_NS, "exec", helper, "--", "sh", "-c", f"rm -f {DATA}/webui.db.restore {DATA}/webui.db.saving*"],
                    timeout=20)
            return False, out[-200:]
    return out.strip().endswith("restored"), out[-200:]


def _exchange(path: Path, paused: str, replicas: int, image: str, undo: _Undo, version: str) -> tuple[bool, str]:
    """Pause ArgoCD, stop Open WebUI, swap the file. Every own change is noted in `undo` before the next step."""
    app = ["kubectl", "-n", "argocd", "annotate", "application", WEBUI_APP, "--overwrite"]
    scale = ["kubectl", "-n", WEBUI_NS, "scale", "deployment", WEBUI_APP]
    if paused != "true":
        me = uuid.uuid4().hex[:8]
        unpause = (PAUSED, [*app, f"{OWNER}-", f"{SKIP}={paused}" if paused else f"{SKIP}-"],
                   lambda: _pause_state() != ("true", me))
        rc, out = run([*app, f"{OWNER}={me}", f"{SKIP}=true"], timeout=20)
        if rc != 0:
            with contextlib.suppress(RuntimeError):      # a timeout can hide that it was applied after all
                if _pause_state() == ("true", me):
                    undo.add(*unpause)
            return False, f"ArgoCD nicht pausiert: {out[-150:]}"
        undo.add(*unpause)
        time.sleep(3)   # let a sync that is already running finish its apply
    try:                # it may have brought another version after the caller looked
        now = _deployment()[1]
    except RuntimeError as e:
        return False, str(e)
    if now != image or (version and _tag(now) != version):
        return False, f"Open WebUI steht inzwischen auf {_tag(now)}, erwartet war {version or _tag(image)}"
    if replicas:
        # A timeout can hide that it was applied after all. Whether there is something to take back is read then: not if
        # it was refused or somebody else scaled meanwhile (--current-replicas closes the gap between reading and writing)
        undo.add(STOPPED, [*scale, "--current-replicas=0", f"--replicas={replicas}"], lambda: _deployment()[0] != 0)
        rc, out = run([*scale, f"--current-replicas={replicas}", "--replicas=0"], timeout=30)
        if rc != 0:
            return False, f"Open WebUI ließ sich nicht stoppen: {out[-150:]}"
    if not _wait(lambda: not _pods(), 120):
        return False, "Open WebUI ließ sich nicht stoppen: nach 120 s laufen noch Pods"
    return _swap(path, image, undo)


def _tag(image: str) -> str:
    return image.split("@")[0].rsplit(":", 1)[-1].removeprefix("v")


def restore(path: Path, version: str = "") -> tuple[bool, str]:
    """Put the backup back; (True, file name) only if the file was swapped and all our own changes were taken back.

    version: only if Open WebUI is still set to this version once ArgoCD is paused.
    Open WebUI gets its previous number of replicas again in every case, also after an error."""
    if why := problem(path):
        return False, f"Backup {path.name} {why}"
    try:
        paused, _ = _pause_state()
        replicas, image = _deployment()
    except RuntimeError as e:
        return False, f"{e} — nichts geändert"
    undo, failed, swapped = _Undo(), [], False
    try:
        swapped, detail = _exchange(path, paused, replicas, image, undo, version)
        if INCOMPLETE in detail:   # ArgoCD would start it again, so that stays paused as well
            undo.steps = [s for s in undo.steps if s[0] not in (PAUSED, STOPPED)]
            detail += (" — Open WebUI bleibt gestoppt und ArgoCD pausiert, die vollständige Datenbank liegt auf dem Volume als "
                       "webui.db.failed (mit -wal)")
    finally:
        failed = undo.run()
        if any(step[0] == PAUSED for step in undo.steps):
            argo_refresh(WEBUI_APP)
    if failed:   # e.g. ArgoCD still paused: nobody would notice later, so this is not a clean rollback
        return False, (f"{path.name} {'ist eingespielt' if swapped else f'ist NICHT eingespielt ({detail})'}, "
                       f"aber Aufräumen fehlgeschlagen: {'; '.join(failed)}")
    return swapped, path.name if swapped else detail

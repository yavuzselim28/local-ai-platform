"""Backup and restore of the Open WebUI database (SQLite on the volume open-webui-data).

backup():  consistent copy through SQLite itself. The database runs in WAL mode: the newest writes can sit in
           webui.db-wal, so copying webui.db alone (until 2026-12-24) could miss them.
restore(): after a failed update, when the new version may already have migrated the database. Open WebUI is stopped,
           a helper pod swaps the file, Open WebUI starts again. The replaced file stays as webui.db.failed.
           It leaves the cluster as it found it: only its own changes (pause, scaling, helper pod) are taken back.
Everything written between backup and restore is lost, so callers restore only if the Open WebUI version changed and only
once the old version is confirmed to be back (OpenWebUI.db_back in patch_webui.py) — a newer one would migrate the file again."""
from __future__ import annotations

import contextlib
import hashlib
import json
import re
import sqlite3
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from lib import BACKUP_DIR, WEBUI_APP, WEBUI_NS, argo_refresh, new_backup, prune_backups, run
from i18n import tr  # noqa: E402

KEEP = 14           # one per day (agents/recovery.py) and those before updates
DATA = "/app/backend/data"
HELPER = "webui-db-restore"                     # + a random suffix: a pod of another run is never touched
SKIP = "argocd.argoproj.io/skip-reconcile"      # pauses ArgoCD for one application, otherwise it undoes the scaling
OWNER = "local-ai-platform/paused-by"           # set together with SKIP: whose pause it is, and the lock of a restore
ROLLOUT = "deployment.kubernetes.io/revision"   # Kubernetes counts it up with every change of the pod template
CLEANUP_TRIES = 3
PAUSE_TRIES = 5                                 # ArgoCD writes its status into the same object
EVENTS_REACH = timedelta(minutes=45)            # Kubernetes keeps events for an hour
PAUSED = tr("ArgoCD still paused")
STOPPED = tr("Open WebUI still stopped")
BUSY = (tr("another restore is running or an earlier one was not completed (it paused ArgoCD, stopped Open WebUI or its "
           "helper pod still exists) — nothing changed, please resolve that first: ops/README.md"))
# Tables every supported Open WebUI version has (checked with the backups of 0.13 to 0.14). Deliberately few: a table
# renamed upstream must not turn every backup into a "broken" one.
TABLES = ("user", "auth", "chat")
# What RESTORE_PY says about the live database. Anything else (timeout, broken connection) = not known
DONE, UNTOUCHED = "restored", "live database untouched"
INCOMPLETE = "live database incomplete"          # its log is missing: Open WebUI must not start on it
RESULT = "/tmp/webui-restore.result"             # in the helper pod
STOPPED_BY = "local-ai-platform/stopped-by"      # set in the same step as replicas 0: tells our stop from somebody else's
RUN_LABEL = "local-ai-platform/restore"          # on the helper pod, its value is unique per run
NO_IMAGE = ("ErrImagePull", "ImagePullBackOff", "InvalidImageName", "ErrImageNeverPull", "RegistryUnavailable")
BACKUP_PY = f"""import sqlite3
src, dst = sqlite3.connect('{DATA}/webui.db'), sqlite3.connect('/tmp/webui-backup.db')
src.backup(dst)
dst.execute('pragma journal_mode=delete')
"""
# Open WebUI writes every change of the structure of its database into this table …
SCHEMA = "select version_num from alembic_version order by 1"
# … at the end of the change. One that stopped halfway shows only in the structure itself
LAYOUT = "select type, name, sql from sqlite_master order by 1, 2"
SCHEMA_PY = f"""import json, sqlite3
db = sqlite3.connect('file:{DATA}/webui.db?mode=ro', uri=True)
print(json.dumps([db.execute('pragma quick_check').fetchone()[0], [r[0] for r in db.execute('{SCHEMA}')], list(db.execute('{LAYOUT}'))]))
"""
# argv[1] = sha256 of the backup on the Mac: the copy on the volume must be exactly the file that was checked there
RESTORE_PY = f"""import hashlib, os, shutil, sqlite3, sys
new, live = '{DATA}/webui.db.restore', '{DATA}/webui.db'


def exchange():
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
        for suffix in ('-shm', '-wal', '-journal', ''):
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
        for suffix in ('', '-wal', '-journal'):
            if os.path.exists(live + suffix):
                shutil.copy2(live + suffix, live + '.saving' + suffix)
        os.sync()
        drop(live + '.failed')
        for suffix in ('-wal', '-journal', ''):
            if os.path.exists(live + '.saving' + suffix):
                os.replace(live + '.saving' + suffix, live + '.failed' + suffix)
    try:
        for suffix in ('-shm', '-wal', '-journal'): # a leftover log must never be applied to the restored file
            if os.path.exists(live + suffix):
                os.remove(live + suffix)
        os.replace(new, live)
    except OSError as e:
        try:
            for suffix in ('-wal', '-journal'):
                if os.path.exists(live + '.failed' + suffix) and not os.path.exists(live + suffix):
                    shutil.copy2(live + '.failed' + suffix, live + suffix)
        except OSError:
            sys.exit('{INCOMPLETE}: ' + str(e))
        raise


# The outcome is always said, also in a file: the connection to the pod can break in the middle
try:
    exchange()
    result = '{DONE}'
except (Exception, SystemExit) as e:
    result = str(e) if str(e).startswith('{INCOMPLETE}') else '{UNTOUCHED}: ' + (str(e) or type(e).__name__)
try:
    with open('{RESULT}.new', 'w') as f:
        f.write(result)
    os.replace('{RESULT}.new', '{RESULT}')
except OSError:
    pass
print(result)
sys.exit(result != '{DONE}')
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
            return tr("is missing")
        if path.stat().st_size == 0:
            return tr("is empty")
        with contextlib.closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            if db.execute("pragma integrity_check").fetchone()[0] != "ok":
                return tr("is damaged")
            tables = {r[0] for r in db.execute("select name from sqlite_master where type = 'table'")}
    except (sqlite3.Error, OSError) as e:
        return tr("is damaged or not readable ({e})", e=e)
    missing = [t for t in TABLES if t not in tables]
    return tr("is not an Open WebUI database (missing tables: {missing})", missing=', '.join(missing)) if missing else ""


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
    dest.touch(0o600)                   # accounts and chats: only for the owner, also while it is written
    rc, _ = run(["kubectl", "exec", "-n", WEBUI_NS, pod, "--", "python3", "-c", BACKUP_PY], timeout=120)
    if rc == 0:
        rc, _ = run(["kubectl", "cp", f"{WEBUI_NS}/{pod}:/tmp/webui-backup.db", str(dest)], timeout=120)
        run(["kubectl", "exec", "-n", WEBUI_NS, pod, "--", "rm", "-f", "/tmp/webui-backup.db"], timeout=20)
    if rc != 0 or not intact(dest):
        dest.unlink(missing_ok=True)    # a partial file would count as one of the KEEP backups and push out a good one
        return None
    dest.chmod(0o600)
    prune(BACKUP_DIR)
    return dest


def _helper_spec(name: str, image: str) -> str:
    return json.dumps({"apiVersion": "v1", "spec": {
        "restartPolicy": "Never", "terminationGracePeriodSeconds": 0,
        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": f"{WEBUI_APP}-data"}}],
        "containers": [{"name": name, "image": image, "command": ["sleep", "900"],
                        "volumeMounts": [{"name": "data", "mountPath": DATA}]}]}})


def _application() -> tuple[str, str, str]:
    """(pause annotation, who set it, resourceVersion), "" if not set. Raises RuntimeError if it cannot be read."""
    rc, out = run(["kubectl", "-n", "argocd", "get", "application", WEBUI_APP, "-o", "json"], timeout=20, stderr=False)
    try:
        if rc == 0:
            meta = json.loads(out)["metadata"]
            notes = meta.get("annotations") or {}
            return notes.get(SKIP, ""), notes.get(OWNER, ""), meta["resourceVersion"]
    except (ValueError, KeyError, TypeError, AttributeError):
        pass
    raise RuntimeError(tr("ArgoCD application not readable: {out}", out=out[-150:]))


def _deployment() -> tuple[int, str, str]:
    """(replicas, image, who stopped it) of Open WebUI. Raises RuntimeError if it cannot be read."""
    rc, out = run(["kubectl", "-n", WEBUI_NS, "get", "deployment", WEBUI_APP, "-o", "json"], timeout=20, stderr=False)
    try:
        if rc == 0:
            found = json.loads(out)
            spec, notes = found["spec"], found.get("metadata", {}).get("annotations") or {}
            return int(spec.get("replicas", 1)), spec["template"]["spec"]["containers"][0]["image"], notes.get(STOPPED_BY, "")
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        pass
    raise RuntimeError(tr("deployment not readable: {out}", out=out[-150:]))


def _helpers() -> list[str]:
    """Helper pods of any restore. Raises RuntimeError if they cannot be read."""
    rc, out = run(["kubectl", "-n", WEBUI_NS, "get", "pod", "-l", RUN_LABEL, "-o", "name"], timeout=20, stderr=False)
    if rc != 0:
        raise RuntimeError(tr("helper pods not readable: {out}", out=out[-150:]))
    return out.split()


def rollout() -> str:
    """Number of the current rollout of Open WebUI, "" if unknown. Unchanged = no other version was started in between."""
    rc, out = run(["kubectl", "-n", WEBUI_NS, "get", "deployment", WEBUI_APP, "-o", "json"], timeout=20, stderr=False)
    try:
        return str((json.loads(out)["metadata"].get("annotations") or {}).get(ROLLOUT, "")) if rc == 0 else ""
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""


def pulled(version: str) -> bool | None:
    """Was the image of this version available to a pod of Open WebUI within the last hour (events live that long)?

    None = cannot be told, also if no event names the version at all: then they are missing, which proves nothing."""
    rc, out = run(["kubectl", "get", "events", "-n", WEBUI_NS, "--field-selector", "involvedObject.kind=Pod", "-o", "json"],
                  timeout=20, stderr=False)
    try:
        if rc != 0:
            return None
        reasons = {e.get("reason") for e in json.loads(out)["items"] if e["involvedObject"]["name"].startswith(f"{WEBUI_APP}-")
                   and re.search(rf':v?{re.escape(version)}["@]', e.get("message") or "")}
        return "Pulled" in reasons if reasons else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _within_events(version: str) -> bool:
    """Was this version rolled out so recently that the events of its first pod still exist? (The Mac may have slept.)"""
    rc, out = run(["kubectl", "get", "replicaset", "-n", WEBUI_NS, "-l", f"app={WEBUI_APP}", "-o", "json"], timeout=20, stderr=False)
    try:
        born = [datetime.fromisoformat(r["metadata"]["creationTimestamp"]) for r in json.loads(out)["items"]
                if any(_tag(c["image"]) == version for c in r["spec"]["template"]["spec"]["containers"] if c["name"] == WEBUI_APP)] \
            if rc == 0 else []
        return bool(born) and datetime.now(UTC) - min(born) < EVENTS_REACH
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def started(version: str) -> bool | None:
    """Did a container of this Open WebUI version ever start? None = cannot be told.

    False needs proof, because a pod may have been replaced: the image cannot be pulled and never was there, according to
    events that reach back to the first pod of this version."""
    rc, out = run(["kubectl", "get", "pod", "-n", WEBUI_NS, "-l", f"app={WEBUI_APP}", "-o", "json"], timeout=20, stderr=False)
    try:
        if rc != 0:
            return None
        waiting = []
        for pod in json.loads(out)["items"]:
            image = next((c["image"] for c in pod["spec"]["containers"] if c["name"] == WEBUI_APP), "")
            if _tag(image) != version:
                continue
            states = pod.get("status", {}).get("containerStatuses") or []
            state = next((s for s in states if s["name"] == WEBUI_APP), {})     # not one of a sidecar
            if state.get("containerID") or state.get("restartCount"):
                return True
            waiting.append(((state.get("state") or {}).get("waiting") or {}).get("reason"))
        return False if waiting and all(r in NO_IMAGE for r in waiting) and _within_events(version) and pulled(version) is False \
            else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def migrated(backup: Path) -> bool | None:
    """Has the live database another structure than the backup? False needs proof: both readable, equal, and the live one intact.

    Then the old version can go on with it, and restoring would only take away the chats since the backup."""
    try:
        with contextlib.closing(sqlite3.connect(f"{backup.resolve().as_uri()}?mode=ro&immutable=1", uri=True)) as db:
            before, layout = [r[0] for r in db.execute(SCHEMA)], [list(r) for r in db.execute(LAYOUT)]
    except (sqlite3.Error, OSError):
        return None
    pod = next((p for p in _pods() if p != "?"), "")
    rc, out = run(["kubectl", "exec", "-n", WEBUI_NS, pod, "--", "python3", "-c", SCHEMA_PY], timeout=60, stderr=False) if pod else (1, "")
    try:
        check, now, live = json.loads(out) if rc == 0 else ("", [], [])
    except (ValueError, TypeError):
        return None
    return (now, live) != (before, layout) if check == "ok" and before and now else None


class _Undo:
    """Steps that take back our own changes, run in reverse order of the changes; failures are kept, not swallowed.

    others(): somebody else changed the same thing meanwhile, so it is no longer ours to take back."""

    def __init__(self) -> None:
        self.steps: list[tuple[str, list[str], Callable[[], bool]]] = []
        self.undone: list[str] = []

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
                        if attempt:      # an earlier try may have worked although it reported an error
                            self.undone.append(what)
                        break
                except RuntimeError as e:     # not readable: do not guess
                    out = str(e)
                    continue
                rc, out = run(cmd, timeout=60)
                if rc == 0:
                    self.undone.append(what)
                    break
            else:
                failed.append(f"{what}: {out[-150:]}")
        return failed


def _patch(namespace: str, kind: str, *steps: tuple) -> list[str]:
    """kubectl patch that applies all steps (operation, path, value) or, if a "test" among them fails, none."""
    ops = [{"op": s[0], "path": s[1], **({"value": s[2]} if len(s) > 2 else {})} for s in steps]
    return ["kubectl", "-n", namespace, "patch", kind, WEBUI_APP, "--type=json", "-p", json.dumps(ops)]


def _note(annotation: str) -> str:
    return "/metadata/annotations/" + annotation.replace("/", "~1")


def _outcome(out: str) -> str:
    return next((s for s in (DONE, UNTOUCHED, INCOMPLETE) for line in out.splitlines() if line.startswith(s)), "")


def _swap(path: Path, image: str, undo: _Undo) -> tuple[bool, str]:
    """Open WebUI is stopped: exchange the file on the volume through a helper pod."""
    me = uuid.uuid4().hex
    helper = f"{HELPER}-{me[:8]}"
    # By label, so only the pod of this run can be meant. An error of "run" can hide that it was created after all.
    undo.add(tr("helper pod {helper} not deleted", helper=helper), ["kubectl", "-n", WEBUI_NS, "delete", "pod", "-l", f"{RUN_LABEL}={me}"])
    rc, out = run(["kubectl", "-n", WEBUI_NS, "run", helper, f"--image={image}", "--restart=Never", f"--labels={RUN_LABEL}={me}",
                   f"--overrides={_helper_spec(helper, image)}"], timeout=30)
    if rc != 0:
        return False, out[-200:]
    inside = ["kubectl", "-n", WEBUI_NS, "exec", helper, "--"]

    def tidy(why: str) -> tuple[bool, str]:
        """Partial copies would fill the volume Open WebUI goes on with. kubectl cp may also hang when it is full."""
        rc, _ = run([*inside, "sh", "-c", f"rm -f {DATA}/webui.db.restore {DATA}/webui.db.saving*"], timeout=20)
        return False, why + ("" if rc == 0 else tr(" — partial copies (webui.db.restore, webui.db.saving) may still be on "
                                                   "the volume"))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    for cmd, timeout in ((["kubectl", "-n", WEBUI_NS, "wait", "--for=condition=Ready", f"pod/{helper}", "--timeout=180s"], 200),
                         (["kubectl", "cp", str(path), f"{WEBUI_NS}/{helper}:{DATA}/webui.db.restore"], 120)):
        rc, out = run(cmd, timeout=timeout)
        if rc != 0:
            return tidy(out[-200:])
    # From here on Open WebUI may only start again if the outcome is known, also if this program is interrupted
    held, undo.steps = undo.steps, []
    _, out = run([*inside, "python3", "-c", RESTORE_PY, sha], timeout=120)
    if not _outcome(out):       # it may still be running, or its answer got lost
        answer = [out]

        def known() -> bool:
            answer[0] = run([*inside, "cat", RESULT], timeout=20)[1]
            return bool(_outcome(answer[0]))
        if not _wait(known, 120, 5):
            return False, (tr("unclear whether the database was exchanged ({out}). Open WebUI stays stopped, ArgoCD "
                              "paused and helper pod {helper} in place. First check the files webui.db* on the volume, "
                              "then start it",
                              out=out[-100:], helper=helper))
        out = answer[0]
    if _outcome(out) == INCOMPLETE:   # ArgoCD would start it again, so that stays paused as well
        undo.steps = [s for s in held if s[0] not in (PAUSED, STOPPED)]
        return False, (tr("{out} — Open WebUI stays stopped and ArgoCD paused, the complete database is on the volume as "
                          "webui.db.failed (with -wal)",
                          out=out[:200]))
    undo.steps = held
    return (True, DONE) if _outcome(out) == DONE else tidy(out[:200])


def _pause(me: str, undo: _Undo) -> str:
    """Pause ArgoCD under our mark, "" if done. This is also the lock against a second restore (another checkout or Mac):
    written only if the application is still as it was read, so of two only one gets it. Also if it was paused already."""
    out = ""
    for _ in range(PAUSE_TRIES):
        paused, owner, seen = _application()
        if (paused, owner) == ("true", me):     # "modified", but by our own first try, whose answer got lost
            return ""
        undo.steps = [s for s in undo.steps if s[0] != PAUSED]       # that attempt was refused
        if paused == "true" and owner:
            return BUSY
        # Noted before the attempt: a timeout can hide that it was applied. Without our mark there is nothing to take back
        undo.add(PAUSED, _patch("argocd", "application", ("test", _note(OWNER), me), ("remove", _note(OWNER)),
                                ("replace", _note(SKIP), paused) if paused else ("remove", _note(SKIP))),
                 lambda: _application()[:2] != ("true", me))
        rc, out = run(["kubectl", "-n", "argocd", "annotate", "application", WEBUI_APP, "--overwrite",
                       f"--resource-version={seen}", f"{OWNER}={me}", f"{SKIP}=true"], timeout=20)
        if rc == 0:
            return ""
        if "has been modified" not in out:
            time.sleep(5)      # it may still be on its way: looking too early would find nothing to take back
            break
    return tr("ArgoCD not paused: {out}", out=out[-150:])


def _exchange(path: Path, image: str, undo: _Undo, version: str) -> tuple[bool, str]:
    """Pause ArgoCD, stop Open WebUI, swap the file. Every own change is noted in `undo` before the next step.

    Our changes carry a mark (OWNER, STOPPED_BY); taking them back tests the mark in the same step."""
    me = uuid.uuid4().hex
    try:
        if why := _pause(me, undo):
            return False, why
    except RuntimeError as e:
        return False, tr("{e} — nothing changed", e=e)
    time.sleep(3)   # let a sync that is already running finish its apply
    try:            # again, now that nobody else can start: another restore may have run and left something since the first look
        replicas, _, stopped_by = _deployment()
        if stopped_by or _helpers():
            return False, BUSY
    except RuntimeError as e:
        return False, tr("{e} — nothing changed", e=e)

    def other_version() -> str:
        try:
            now = _deployment()[1]
        except RuntimeError as e:
            return str(e)
        return (tr("Open WebUI is on {tag} by now, expected was {version}", tag=_tag(now), version=version or _tag(image))
                if now != image or (version and _tag(now) != version) else "")
    if why := other_version():      # that sync may have brought another version after the caller looked
        return False, why
    if replicas:
        # A timeout can hide that it was applied after all, so whether there is something to take back is read then
        undo.add(STOPPED, _patch(WEBUI_NS, "deployment", ("test", _note(STOPPED_BY), me), ("test", "/spec/replicas", 0),
                                 ("replace", "/spec/replicas", replicas), ("remove", _note(STOPPED_BY))),
                 lambda: _deployment()[::2] != (0, me))
        rc, out = run(_patch(WEBUI_NS, "deployment", ("test", "/spec/replicas", replicas), ("replace", "/spec/replicas", 0),
                             ("add", _note(STOPPED_BY), me)), timeout=30)
        if rc != 0:
            return False, tr("Open WebUI could not be stopped: {out}", out=out[-150:])
    if not _wait(lambda: not _pods(), 120):
        return False, tr("Open WebUI could not be stopped: pods still running after 120 s")
    if why := other_version():      # changed during that wait: it would migrate the file that was just put back
        return False, why
    return _swap(path, image, undo)


def _tag(image: str) -> str:
    return image.split("@")[0].rsplit(":", 1)[-1].removeprefix("v")


def restore(path: Path, version: str = "") -> tuple[bool, str]:
    """Put the backup back; (True, file name) only if the file was swapped and all our own changes were taken back.

    version: only if Open WebUI is still set to this version once ArgoCD is paused.
    Open WebUI gets its previous number of replicas again, also after an error. Exception: it stays stopped if its database
    is incomplete or nobody knows whether the exchange took place (_swap). Such an open case is never restored over: its
    helper pod may still be writing, and the files on the volume may be the only complete database."""
    if why := problem(path):
        return False, tr("backup {name} {why}", name=path.name, why=why)
    try:
        paused, owner, _ = _application()
        _, image, stopped_by = _deployment()
        if stopped_by or (paused == "true" and owner) or _helpers():
            return False, BUSY
    except RuntimeError as e:
        return False, tr("{e} — nothing changed", e=e)
    undo, failed, swapped = _Undo(), [], False
    try:
        swapped, detail = _exchange(path, image, undo, version)
    finally:
        failed = undo.run()
        if PAUSED in undo.undone:
            argo_refresh(WEBUI_APP)
    if failed:   # e.g. ArgoCD still paused: nobody would notice later, so this is not a clean rollback
        return False, (tr("{name} {state}, but cleaning up failed: {failed}", name=path.name, state=tr("is restored") if swapped else tr("is NOT restored ({detail})", detail=detail), failed='; '.join(failed)))
    return swapped, path.name if swapped else detail

"""Backup and restore of the Open WebUI database (SQLite on the volume open-webui-data).

backup():  consistent copy through SQLite itself. The database runs in WAL mode: the newest writes can sit in
           webui.db-wal, so copying webui.db alone (until 2026-12-24) could miss them.
restore(): after a failed update, when the new version may already have migrated the database. Open WebUI is stopped,
           a helper pod swaps the file, Open WebUI starts again. The replaced file stays as webui.db.failed.
Everything written between backup and restore is lost, so callers restore only if the Open WebUI version changed."""
from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from lib import BACKUP_DIR, WEBUI_APP, WEBUI_NS, argo_refresh, run

KEEP = 5
DATA = "/app/backend/data"
HELPER = "webui-db-restore"
SKIP = "argocd.argoproj.io/skip-reconcile"      # pauses ArgoCD for one application, otherwise it undoes the scaling
BACKUP_PY = f"""import sqlite3
src, dst = sqlite3.connect('{DATA}/webui.db'), sqlite3.connect('/tmp/webui-backup.db')
src.backup(dst)
dst.execute('pragma journal_mode=delete')
"""
RESTORE_PY = f"""import os, shutil, sqlite3
new, live = '{DATA}/webui.db.restore', '{DATA}/webui.db'
assert sqlite3.connect(new).execute('pragma integrity_check').fetchone()[0] == 'ok'
if os.path.exists(live):
    old = sqlite3.connect(live)
    try:
        old.execute('pragma wal_checkpoint(truncate)')
    except sqlite3.Error:
        pass
    old.close()
    shutil.move(live, live + '.failed')
for suffix in ('-wal', '-shm'):
    if os.path.exists(live + suffix):
        os.remove(live + suffix)
os.replace(new, live)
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


def intact(path: Path) -> bool:
    try:
        with sqlite3.connect(path) as db:
            return db.execute("pragma integrity_check").fetchone()[0] == "ok"
    except sqlite3.Error:
        return False


def prune(folder: Path) -> None:
    """Keep the last KEEP automatic backups; files with a name added by hand (webui-…-before-x.db) are never deleted."""
    for old in sorted(folder.glob("webui-????-??-??_????.db"))[:-KEEP]:
        old.unlink()


def backup() -> Path | None:
    pod = next((p for p in _pods() if p != "?"), "")
    if not pod:
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    dest = BACKUP_DIR / f"webui-{datetime.now():%Y-%m-%d_%H%M}.db"
    rc, _ = run(["kubectl", "exec", "-n", WEBUI_NS, pod, "--", "python3", "-c", BACKUP_PY], timeout=120)
    if rc == 0:
        rc, _ = run(["kubectl", "cp", f"{WEBUI_NS}/{pod}:/tmp/webui-backup.db", str(dest)], timeout=120)
        run(["kubectl", "exec", "-n", WEBUI_NS, pod, "--", "rm", "-f", "/tmp/webui-backup.db"], timeout=20)
    if rc != 0 or not intact(dest):
        return None
    prune(BACKUP_DIR)
    return dest


def _helper_spec(image: str) -> str:
    return json.dumps({"apiVersion": "v1", "spec": {
        "restartPolicy": "Never", "terminationGracePeriodSeconds": 0,
        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": f"{WEBUI_APP}-data"}}],
        "containers": [{"name": HELPER, "image": image, "command": ["sleep", "900"],
                        "volumeMounts": [{"name": "data", "mountPath": DATA}]}]}})


def restore(path: Path) -> tuple[bool, str]:
    """Put the backup back. Open WebUI is started again in every case, also after an error."""
    if not intact(path):
        return False, f"Backup {path.name} ist beschädigt"
    app = ["kubectl", "-n", "argocd", "annotate", "application", WEBUI_APP, "--overwrite"]
    scale = ["kubectl", "-n", WEBUI_NS, "scale", "deployment", WEBUI_APP]
    try:
        rc, out = run([*app, f"{SKIP}=true"], timeout=20)
        if rc != 0:
            return False, f"ArgoCD nicht pausiert: {out[-150:]}"
        time.sleep(3)   # let a sync that is already running finish its apply
        rc, out = run([*scale, "--replicas=0"], timeout=30)
        if rc != 0 or not _wait(lambda: not _pods(), 120):
            return False, f"Open WebUI ließ sich nicht stoppen: {out[-150:]}"
        rc, image = run(["kubectl", "-n", WEBUI_NS, "get", "deployment", WEBUI_APP, "-o",
                         "jsonpath={.spec.template.spec.containers[0].image}"], timeout=20, stderr=False)
        run(["kubectl", "-n", WEBUI_NS, "delete", "pod", HELPER, "--ignore-not-found"], timeout=60)
        rc, out = run(["kubectl", "-n", WEBUI_NS, "run", HELPER, f"--image={image}", "--restart=Never",
                       f"--overrides={_helper_spec(image)}"], timeout=30)
        if rc == 0:
            rc, out = run(["kubectl", "-n", WEBUI_NS, "wait", "--for=condition=Ready", f"pod/{HELPER}",
                           "--timeout=180s"], timeout=200)
        if rc == 0:
            rc, out = run(["kubectl", "cp", str(path), f"{WEBUI_NS}/{HELPER}:{DATA}/webui.db.restore"], timeout=120)
        if rc == 0:
            rc, out = run(["kubectl", "-n", WEBUI_NS, "exec", HELPER, "--", "python3", "-c", RESTORE_PY], timeout=120)
        ok = rc == 0 and out.strip().endswith("restored")
        return ok, path.name if ok else out[-200:]
    finally:
        run(["kubectl", "-n", WEBUI_NS, "delete", "pod", HELPER, "--ignore-not-found"], timeout=60)
        run([*scale, "--replicas=1"], timeout=30)
        run([*app, f"{SKIP}-"], timeout=20)
        argo_refresh(WEBUI_APP)

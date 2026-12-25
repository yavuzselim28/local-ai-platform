#!/usr/bin/env python3
"""Restore of the Open WebUI database against a real Kubernetes: the kind cluster "test", with made-up data.

The offline tests fake kubectl. This one shows what a real API server, volume and pod do. Needs Docker, kind and kubectl.
The cluster is kept but only runs during the test. It has its own kubeconfig, so dev and prod cannot be reached from here.

  python3 ops/cluster_test.py             start (create if missing), test, stop
  python3 ops/cluster_test.py --keep      leave it running afterwards
  python3 ops/cluster_test.py --delete    delete the cluster and its kubeconfig"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import lib

NAME, NODE = "test", "test-control-plane"
MARK = "/etc/local-ai-platform-test-cluster"     # file in the node: only a cluster made here may be emptied, stopped, deleted
NODE_IMAGE, APP_IMAGE = "kindest/node:v1.34.3", "python:3.13-alpine"
KUBECONFIG = Path.home() / "Library/Application Support/local-ai-platform/test-cluster/kubeconfig"
lib.ENVIRONMENT = type(lib.ENVIRONMENT)(name=NAME, context=f"kind-{NAME}", kubeconfig=str(KUBECONFIG), host=False)

from agents import webui_db as db  # noqa: E402

OLD, NEW, MISSING = "0.14.0", "0.14.3", "9.9.9"
IMAGE = "localtest/open-webui"
APP = f"""import http.server, sqlite3
db = sqlite3.connect('{db.DATA}/webui.db')
db.execute('pragma journal_mode=wal')
for t in ('user', 'auth', 'chat'):
    db.execute(f'create table if not exists "{{t}}"(x)')
db.commit()
http.server.HTTPServer(('', 8080), http.server.SimpleHTTPRequestHandler).serve_forever()
"""
# os._exit: the write stays in the -wal file, as after a crash
WRITE = f"import os, sqlite3, sys; c = sqlite3.connect('{db.DATA}/webui.db'); c.execute('insert into chat values (?)', (sys.argv[1],)); c.commit(); os._exit(0)"
READ = f"import sqlite3; print(','.join(r[0] for r in sqlite3.connect('{db.DATA}/webui.db').execute('select x from chat')))"
MANIFESTS = [
    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "ai"}},
    {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "argocd"}},
    {"apiVersion": "apiextensions.k8s.io/v1", "kind": "CustomResourceDefinition", "metadata": {"name": "applications.argoproj.io"},
     "spec": {"group": "argoproj.io", "scope": "Namespaced", "names": {"kind": "Application", "plural": "applications", "singular": "application"},
              "versions": [{"name": "v1alpha1", "served": True, "storage": True, "schema": {"openAPIV3Schema": {
                  "type": "object", "x-kubernetes-preserve-unknown-fields": True}}}]}},
    {"apiVersion": "v1", "kind": "PersistentVolume", "metadata": {"name": "small"},
     "spec": {"capacity": {"storage": "8Mi"}, "accessModes": ["ReadWriteOnce"], "storageClassName": "small", "hostPath": {"path": "/small"}}},
    {"apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": "open-webui-data", "namespace": "ai"},
     "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": "small", "volumeName": "small", "resources": {"requests": {"storage": "8Mi"}}}},
    {"apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "open-webui", "namespace": "ai"},
     "spec": {"replicas": 1, "strategy": {"type": "Recreate"}, "selector": {"matchLabels": {"app": "open-webui"}}, "template": {
         "metadata": {"labels": {"app": "open-webui"}}, "spec": {
             "terminationGracePeriodSeconds": 1, "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "open-webui-data"}}],
             "containers": [{"name": "open-webui", "image": f"{IMAGE}:{OLD}", "imagePullPolicy": "IfNotPresent", "command": ["python3", "-c", APP],
                             "readinessProbe": {"httpGet": {"path": "/", "port": 8080}, "periodSeconds": 1},
                             "volumeMounts": [{"name": "data", "mountPath": db.DATA}]}]}}}},
]
APPLICATION = {"apiVersion": "argoproj.io/v1alpha1", "kind": "Application", "metadata": {"name": "open-webui", "namespace": "argocd"}, "spec": {}}


def sh(*cmd: str, stdin: str | None = None, timeout: float = 180) -> str:
    p = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise SystemExit(f"{' '.join(cmd)[:120]}: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout.strip()


def kubectl(*args: str, **kw) -> str:
    return sh("kubectl", *lib.ENVIRONMENT.kubectl, *args, **kw)


def exists() -> bool:
    """Is there our cluster? Ends the program if one of somebody else has the name. Also works while it is stopped."""
    if NAME not in sh("kind", "get", "clusters").split():
        return False
    if subprocess.run(["docker", "cp", f"{NODE}:{MARK}", "-"], capture_output=True, timeout=30).returncode:
        raise SystemExit(f'The kind cluster "{NAME}" was not made by this script ({MARK} is missing in {NODE}): nothing touched')
    return True


def up(there: bool) -> None:
    if not there:
        KUBECONFIG.parent.mkdir(parents=True, exist_ok=True)
        sh("kind", "create", "cluster", "--name", NAME, "--image", NODE_IMAGE, "--kubeconfig", str(KUBECONFIG), "--wait", "90s")
        sh("docker", "exec", NODE, "touch", MARK)
    else:
        sh("docker", "start", NODE)
        sh("kind", "export", "kubeconfig", "--name", NAME, "--kubeconfig", str(KUBECONFIG))     # the port may have changed
    for _ in range(60):
        if lib.run(["kubectl", "get", "--raw", "/readyz"], timeout=5)[0] == 0:
            break
        time.sleep(1)
    kubectl("wait", "--for=condition=Ready", f"node/{NODE}", "--timeout=90s")
    # a small volume in memory: can be filled up, and is empty again after every start
    sh("docker", "exec", NODE, "sh", "-c", "mkdir -p /small; mountpoint -q /small || mount -t tmpfs -o size=8m tmpfs /small")
    if IMAGE not in sh("docker", "exec", NODE, "crictl", "images"):
        if subprocess.run(["docker", "image", "inspect", APP_IMAGE], capture_output=True, timeout=30).returncode:
            sh("docker", "pull", APP_IMAGE)
        for tag in (OLD, NEW):
            sh("docker", "tag", APP_IMAGE, f"{IMAGE}:{tag}")
        arch = sh("docker", "version", "--format", "{{.Server.Os}}/{{.Server.Arch}}")
        with tempfile.NamedTemporaryFile(suffix=".tar") as tar:
            sh("docker", "save", "--platform", arch, "-o", tar.name, f"{IMAGE}:{OLD}", f"{IMAGE}:{NEW}")
            sh("docker", "cp", tar.name, f"{NODE}:/images.tar")
        sh("docker", "exec", NODE, "sh", "-c", "ctr -n k8s.io images import /images.tar && rm /images.tar")
        sh("docker", "rmi", f"{IMAGE}:{OLD}", f"{IMAGE}:{NEW}")


def fresh() -> None:
    """Everything as before the first test, also after an aborted run."""
    kubectl("delete", "namespace", "ai", "--ignore-not-found", "--timeout=60s")
    kubectl("delete", "pv", "small", "--ignore-not-found", "--timeout=30s")
    sh("docker", "exec", NODE, "sh", "-c", "rm -rf /small/*")
    kubectl("apply", "-f", "-", stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": MANIFESTS}))
    kubectl("wait", "--for=condition=Established", "crd/applications.argoproj.io", "--timeout=30s")
    kubectl("replace", "--force", "-f", "-", stdin=json.dumps(APPLICATION))
    ready()


def ready() -> None:
    kubectl("-n", "ai", "rollout", "status", "deployment/open-webui", "--timeout=60s")


def app(code: str, *args: str) -> str:
    return kubectl("-n", "ai", "exec", "deploy/open-webui", "--", "python3", "-c", code, *args)


def files() -> dict[str, str]:
    """name → "uid mode" of everything on the volume"""
    lines = sh("docker", "exec", NODE, "sh", "-c", "cd /small && stat -c '%n %u %a' * 2>/dev/null || true").splitlines()
    return {n: f"{u} {m}" for n, u, m in (line.split() for line in lines)}


def state() -> tuple:
    """(replicas, stopped by us?, pause, helper pods)"""
    d = json.loads(kubectl("-n", "ai", "get", "deployment", "open-webui", "-o", "json"))
    a = json.loads(kubectl("-n", "argocd", "get", "application", "open-webui", "-o", "json"))["metadata"].get("annotations") or {}
    pods = kubectl("-n", "ai", "get", "pod", "-l", db.RUN_LABEL, "-o", "name").split()
    return d["spec"]["replicas"], db.STOPPED_BY in d["metadata"]["annotations"], a.get(db.SKIP), len(pods)


CLEAN = (1, False, None, 0)
failed: list[str] = []


def check(what: str, ok: bool, seen: object = "") -> None:
    print(f"{'ok  ' if ok else 'FAIL'} {what}" + ("" if ok else f"  ←  {seen}"), flush=True)
    if not ok:
        failed.append(what)


def during(part: str, action=None, answer: tuple[int, str] | None = None, real: bool = True):
    """Replaces run() of webui_db: at the command containing `part` do something and/or give another answer."""
    def run(cmd, **kw):
        hit = part in " ".join(cmd)
        result = lib.run(cmd, **kw) if real or not hit else (0, "")
        if hit and action:
            action()
        return answer if hit and answer else result
    return run


def restore(backup: Path, version: str = OLD, run=lib.run) -> tuple[bool, str]:
    db.run = run
    try:
        return db.restore(backup, version)
    finally:
        db.run = lib.run


def tests() -> None:
    fresh()
    app(WRITE, "before")
    backup = db.backup()
    check("backup contains the write that was still in the log", bool(backup) and "before" in backup.read_bytes().decode("latin1"), backup)
    if not backup:
        return
    app(WRITE, "after")
    sql = lambda s: app(f"import sqlite3; c = sqlite3.connect('{db.DATA}/webui.db'); c.executescript(\"{s}\"); c.commit()")  # noqa: E731
    unknown = db.migrated(backup)
    sql("create table alembic_version(version_num); insert into alembic_version values ('a1')")
    newer = db.backup()
    same = newer and db.migrated(newer)
    sql("create table half(x)")
    half = newer and db.migrated(newer)
    sql("drop table half; update alembic_version set version_num = 'b2'")
    seen = (unknown, same, half, newer and db.migrated(newer))
    check("structure of the database: unknown, same, changed halfway, changed", seen == (None, False, True, True), seen)
    r = restore(backup)
    ready()
    check("restore", r[0] and state() == CLEAN, (r, state()))
    f = files()
    check("restored content, and Open WebUI can write to it", app(READ) == "before" and not app(WRITE, "more"), app(READ))
    check("owner and rights as before, replaced database kept, no partial copies", f.get("webui.db") == "0 644" and "webui.db.failed" in f
          and not {"webui.db.restore", "webui.db.saving"} & set(f), f)

    r = restore(backup, run=during("python3 -c", answer=(124, "Timeout")))
    ready()
    check("answer lost: the result is read from the helper pod", r[0] and app(READ) == "before" and state() == CLEAN, (r, state()))
    r = restore(backup, run=during(" run ", answer=(124, "Timeout")))
    ready()
    check("helper pod created despite an error: deleted by its label", not r[0] and state() == CLEAN, (r, state()))
    second: list = []
    for part in ("annotate application", "python3 -c"):      # right after the first one has its pause, and during the exchange
        def other() -> None:
            before = state()
            second.append((db.restore(backup, OLD)[0], state() == before))
        r = restore(backup, run=during(part, lambda: (setattr(db, "run", lib.run), other())))
        ready()
        check(f"second restore meanwhile ({part}): refused, changes nothing, the first one succeeds",
              r[0] and second[-1] == (False, True) and app(READ) == "before" and state() == CLEAN, (r, second, state()))
    r = restore(backup, version=NEW)
    check("another version than expected: nothing changed", not r[0] and state() == CLEAN, (r, state()))

    scale = lambda n: kubectl("-n", "ai", "scale", "deployment", "open-webui", f"--replicas={n}")  # noqa: E731
    r = restore(backup, run=during("annotate application", lambda: scale(0)))
    check("stopped by somebody else before our look under the lock: restored, stays stopped", r[0] and state() == (0, False, None, 0), (r, state()))
    scale(1)
    ready()
    looks: list = []
    r = restore(backup, run=during("get pod -l local-ai-platform/restore", lambda: (looks.append(1), len(looks) == 2 and scale(0))))
    check("stopped by somebody else after it: refused, stays stopped", not r[0] and state() == (0, False, None, 0), (r, state()))
    scale(1)
    ready()
    kubectl("-n", "argocd", "annotate", "application", "open-webui", f"{db.SKIP}=true")
    r = restore(backup)
    check("pause of somebody else stays", r[0] and state() == (1, False, "true", 0), (r, state()))
    kubectl("-n", "argocd", "annotate", "application", "open-webui", f"{db.SKIP}-")
    ready()

    app(WRITE, "keep")
    sh("docker", "exec", NODE, "sh", "-c", "rm -f /small/webui.db.failed*; dd if=/dev/zero of=/small/filler bs=4k 2>/dev/null; true")
    r = restore(backup)
    left = files()
    sh("docker", "exec", NODE, "rm", "/small/filler")
    ready()
    check("volume full: database untouched, no partial copies, runs again", not r[0] and state() == CLEAN and "keep" in app(READ)
          and not {"webui.db.restore", "webui.db.saving"} & set(left), (r, left, state()))

    wait, db._wait = db._wait, lambda f, timeout, interval=2: wait(f, min(timeout, 60 if interval == 2 else 3), 1)
    r = restore(backup, run=during("python3 -c", answer=(124, "Timeout"), real=False))
    db._wait = wait
    check("unknown outcome: everything stays stopped", not r[0] and "unclear" in r[1] and state() == (0, True, "true", 1), (r, state()))
    # the way out described in ops/README.md
    kubectl("-n", "ai", "delete", "pod", "-l", db.RUN_LABEL)
    kubectl("-n", "ai", "annotate", "deployment", "open-webui", f"{db.STOPPED_BY}-")
    scale(1)
    kubectl("-n", "argocd", "annotate", "application", "open-webui", f"{db.SKIP}-", f"{db.OWNER}-")
    ready()
    check("way out of it: nothing lost", state() == CLEAN and "keep" in app(READ), state())

    number, image = db.rollout(), lambda tag: kubectl("-n", "ai", "set", "image", "deployment/open-webui", f"open-webui={IMAGE}:{tag}")
    image(MISSING)
    check("image cannot be pulled: provably never started", db._wait(lambda: db.started(MISSING) is False, 40) and db.rollout() != number,
          (db.started(MISSING), db.pulled(MISSING)))
    image(NEW)
    ready()
    check("version that runs: started, image pulled", (db.started(NEW), db.pulled(NEW)) == (True, True), (db.started(NEW), db.pulled(NEW)))


def main() -> int:
    there = exists()            # outside of "try": a foreign cluster must not be stopped either
    if "--delete" in sys.argv:
        if there:
            sh("kind", "delete", "cluster", "--name", NAME, "--kubeconfig", str(KUBECONFIG))
        KUBECONFIG.unlink(missing_ok=True)
        return 0
    start = time.time()
    try:
        up(there)
        with tempfile.TemporaryDirectory() as folder:
            db.BACKUP_DIR = Path(folder)
            tests()
    finally:
        if "--keep" not in sys.argv and (there or NAME in sh("kind", "get", "clusters").split()):
            sh("docker", "stop", NODE)
    print(f"{f'{len(failed)} failed' if failed else 'all passed'} in {time.time() - start:.0f} s")
    return bool(failed)


if __name__ == "__main__":
    os.environ["AI_LANG"] = "en"      # the checks look for English texts; not on import, the unit tests load this file
    sys.exit(main())

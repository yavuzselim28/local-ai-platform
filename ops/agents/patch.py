"""Patch-Agent: spielt Updates ein — pro Komponente: prüfen → sichern → aktualisieren → verifizieren → ggf. Rollback.

Modi:
  daily   Brew-Formeln und -Apps (ohne Docker Desktop — dessen Update startet Docker/Kubernetes neu)
  weekly  zusätzlich Docker Desktop, Open WebUI, mlx-lm, ArgoCD- und ingress-nginx-PATCHES
          (Neben-/Hauptversionen von Kubernetes-Komponenten nur melden, nie automatisch)

dry_run=True zeigt nur, was passieren würde.
"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path

from lib import (ENV, FAIL, INFO, OK, WARN, REPO_DIR, STATE_DIR, Result, http_json, http_status, run, version_kind)
from agents.health import _gh_releases, _image_tag

BACKUP_DIR = Path.home() / "Backups"
KEEP_BACKUPS = 5
PIPX_PY = Path.home() / ".local/pipx/venvs/mlx-lm/bin/python"
ARGOCD_MANIFEST = "https://raw.githubusercontent.com/argoproj/argo-cd/{v}/manifests/install.yaml"
# ingress-nginx ist mit der "cloud"-Variante installiert (Service-Typ LoadBalancer)
INGRESS_MANIFEST = "https://raw.githubusercontent.com/kubernetes/ingress-nginx/controller-{v}/deploy/static/provider/cloud/deploy.yaml"


def wait_until(check, timeout: float, interval: float = 5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(interval)
    return False


def helm_revision(release: str, ns: str) -> str | None:
    rc, out = run(["helm", "status", release, "-n", ns, "-o", "json"], timeout=30)
    try:
        return str(json.loads(out)["version"]) if rc == 0 else None
    except (ValueError, KeyError):
        return None


def k8s_ready() -> bool:
    return run(["kubectl", "get", "--raw=/readyz"], timeout=10) == (0, "ok")


def rollout_ok(ns: str, kinds=("deployment", "statefulset"), timeout: int = 300) -> tuple[bool, str]:
    for kind in kinds:
        rc, names = run(["kubectl", "get", kind, "-n", ns, "-o", "name"], timeout=20)
        for name in names.split():
            rc, out = run(["kubectl", "rollout", "status", name, "-n", ns, f"--timeout={timeout}s"], timeout=timeout + 30)
            if rc != 0:
                return False, f"{name}: {out[-200:]}"
    return True, ""


class PatchAgent:
    def __init__(self, mode: str, dry_run: bool = False):
        self.mode, self.dry_run = mode, dry_run
        self.r = Result(agent=f"patch ({mode}{', Probelauf' if dry_run else ''})")
        self.changed_files: list[str] = []
        self.commit_notes: list[str] = []

    def act(self, text: str) -> None:
        self.r.actions.append(("[Probelauf] würde: " if self.dry_run else "") + text)

    # ── Brew ──────────────────────────────────────────────────
    def brew(self) -> None:
        if not self.dry_run:
            rc, out = run(["brew", "update", "--quiet"], timeout=600)
            if rc != 0:
                return self.r.add("Brew", "update", WARN, f"brew update fehlgeschlagen: {out[-150:]}")
        rc, out = run(["brew", "outdated", "--json=v2"], timeout=120)
        if rc != 0:
            return self.r.add("Brew", "outdated", WARN, out[-150:])
        d = json.loads(out)
        formulae = [f["name"] for f in d.get("formulae", []) if not f.get("pinned")]
        casks = [c["name"] for c in d.get("casks", [])]
        deferred = [c for c in casks if c == "docker-desktop" and self.mode != "weekly"]
        casks = [c for c in casks if c not in deferred]
        if deferred:
            self.r.add("Brew", "Docker Desktop", INFO, "Update verfügbar — wird sonntags eingespielt (startet Docker neu)")
        if not formulae and not casks:
            return self.r.add("Brew", "Pakete", OK, "alles aktuell")
        for label, names, flag in (("Formeln", formulae, "--formula"), ("Apps", casks, "--cask")):
            if not names:
                continue
            self.act(f"brew upgrade {flag} {' '.join(names)}")
            if self.dry_run:
                continue
            rc, out = run(["brew", "upgrade", flag, *names], timeout=1800)
            self.r.add("Brew", label, OK if rc == 0 else WARN,
                       f"aktualisiert: {', '.join(names)}" if rc == 0 else f"Fehler: {out[-200:]}")
        if "docker-desktop" in casks and not self.dry_run:
            run(["open", "-a", "Docker"], timeout=30)
            ok = wait_until(k8s_ready, 600, 10)
            self.r.add("Docker", "nach Update", OK if ok else FAIL,
                       "Docker + Kubernetes wieder bereit" if ok else "Kubernetes nach Docker-Update nicht bereit")

    # ── Open WebUI ────────────────────────────────────────────
    def backup_webui_db(self) -> Path | None:
        rc, pod = run(["kubectl", "get", "pod", "-n", "phoenix", "-l", "app=ollama-app-open-webui", "-o",
                       "jsonpath={.items[0].metadata.name}"], timeout=20)
        if rc != 0 or not pod:
            rc, out = run("kubectl get pods -n phoenix -o name | grep webui | head -1 | cut -d/ -f2", timeout=20)
            pod = out.strip()
        if not pod:
            return None
        BACKUP_DIR.mkdir(exist_ok=True)
        dest = BACKUP_DIR / f"webui-{datetime.now():%Y-%m-%d_%H%M}.db"
        rc, out = run(["kubectl", "cp", f"phoenix/{pod}:/app/backend/data/webui.db", str(dest)], timeout=120)
        try:
            ok = rc == 0 and sqlite3.connect(dest).execute("pragma integrity_check").fetchone()[0] == "ok"
        except sqlite3.Error:
            ok = False
        if not ok:
            return None
        for old in sorted(BACKUP_DIR.glob("webui-*.db"))[:-KEEP_BACKUPS]:
            old.unlink()
        return dest

    def openwebui(self) -> None:
        current = _image_tag("phoenix", "ollama-app-open-webui")
        tags = _gh_releases("open-webui/open-webui", 5)
        latest = tags[0].lstrip("v") if tags else ""
        if not current or not latest:
            return self.r.add("Open WebUI", "Version", WARN, "Version nicht ermittelbar")
        if not version_kind(current, latest):
            return self.r.add("Open WebUI", "Version", OK, f"aktuell ({current})")
        self.act(f"Open WebUI {current} → {latest} (mit DB-Backup, helm rollback bei Fehler)")
        if self.dry_run:
            return
        backup = self.backup_webui_db()
        if not backup:
            return self.r.add("Open WebUI", "Backup", FAIL, "DB-Backup fehlgeschlagen — Update NICHT eingespielt")
        rev_before = helm_revision("ollama-app", "phoenix")
        rc, out = run([str(REPO_DIR / "scripts/update-openwebui.sh")], timeout=1200, cwd=REPO_DIR)

        def healthy() -> bool:
            v = http_json("http://localhost:3000/api/version", timeout=5)
            return bool(v) and v.get("version") == latest
        if rc == 0 and wait_until(healthy, 240, 10):
            self.r.add("Open WebUI", "Update", OK, f"{current} → {latest} (Backup: {backup.name})")
            self.changed_files.append("charts/ollama/values.yaml")
            self.commit_notes.append(f"Open WebUI {current} → {latest}")
            return
        # nur zurückrollen, wenn das Update wirklich eine neue Helm-Revision erzeugt hat — und zwar gezielt
        # auf die Revision von vorher (sonst würde ein Fehler VOR helm upgrade eine fremde Revision zurückholen)
        if rev_before and helm_revision("ollama-app", "phoenix") != rev_before:
            run(["helm", "rollback", "ollama-app", rev_before, "-n", "phoenix", "--wait", "--timeout", "5m"], timeout=360)
        run(["git", "checkout", "--", "charts/ollama/values.yaml"], cwd=REPO_DIR)
        run(["kubectl", "scale", "deployment", "ollama-app-ollama", "-n", "phoenix", "--replicas=0"], timeout=60)
        self.r.add("Open WebUI", "Update", FAIL, f"{latest} nicht gesund → helm rollback auf {current}. "
                   f"DB-Backup: {backup}. Ausgabe: {out[-150:]}")

    # ── mlx-lm ────────────────────────────────────────────────
    def mlxlm(self) -> None:
        rc, current = run([str(PIPX_PY), "-c", "import mlx_lm; print(mlx_lm.__version__)"], timeout=60)
        pypi = http_json("https://pypi.org/pypi/mlx-lm/json")
        latest = pypi["info"]["version"] if pypi else ""
        if rc != 0 or not latest:
            return self.r.add("mlx-lm", "Version", WARN, "Version nicht ermittelbar")
        if not version_kind(current, latest):
            return self.r.add("mlx-lm", "Version", OK, f"aktuell ({current})")
        if http_status("http://localhost:8083/health") or http_status("http://127.0.0.1:8081/v1/models"):
            return self.r.add("mlx-lm", "Update", INFO, f"{current} → {latest} verfügbar, KI-Stack läuft gerade — "
                              "wird beim nächsten Lauf ohne laufende Modelle eingespielt")
        self.act(f"mlx-lm {current} → {latest} (Test mit ai-test --live, sonst zurück auf {current})")
        if self.dry_run:
            return
        rc, out = run(["pipx", "install", "--force", f"mlx-lm=={latest}"], timeout=900)
        ok, detail = rc == 0, out[-200:]
        if ok:
            ok, detail = self._test_ai_stack()
        if ok:
            return self.r.add("mlx-lm", "Update", OK, f"{current} → {latest}, ai-test --live grün")
        run(["pipx", "install", "--force", f"mlx-lm=={current}"], timeout=900)
        self.r.add("mlx-lm", "Update", FAIL, f"{latest} fehlerhaft → zurück auf {current}. {detail}")

    @staticmethod
    def _test_ai_stack() -> tuple[bool, str]:
        log = open(STATE_DIR / "ai-qwen-test.log", "w")
        proc = subprocess.Popen([str(REPO_DIR / "scripts/ai-qwen.sh")], stdout=log, stderr=log,
                                start_new_session=True, env=ENV)
        try:
            up = wait_until(lambda: bool((http_json("http://localhost:8083/health", 5) or {}).get("daily")), 180, 5)
            if not up:
                return False, "Stack startete nicht (Log: ops/state/ai-qwen-test.log)"
            rc, out = run(["python3", str(REPO_DIR / "scripts/test_router.py"), "--live"], timeout=900, cwd=REPO_DIR)
            return rc == 0, out[-300:]
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()

    # ── Kubernetes-Komponenten (nur Patches) ───────────────────
    def _k8s_patch(self, name: str, ns: str, deploy: str, current: str, tags: list[str], manifest: str,
                   prepare=None) -> None:
        minor = ".".join(current.split(".")[:2]) + "."
        same_minor = [t for t in tags if t.startswith(minor)]
        newer = [t for t in tags if version_kind(current, t) in ("minor", "major")]
        if newer:
            self.r.add(name, "Neuere Version", INFO, f"{newer[0]} verfügbar (Neben-/Hauptversion → nur manuell)")
        if not same_minor or not version_kind(current, same_minor[0]):
            return self.r.add(name, "Patch", OK, f"aktueller Patch-Stand ({current})")
        target = same_minor[0]
        self.act(f"{name} {current} → {target} (Patch; Rollback auf {current} bei Fehler)")
        if self.dry_run:
            return
        if prepare:
            prepare()
        rc, out = run(["kubectl", "apply", "-n", ns, "--server-side", "--force-conflicts", "-f",
                       manifest.format(v=target)], timeout=600)
        ok, detail = (rc == 0, out[-200:])
        if ok:
            ok, detail = rollout_ok(ns)
        if ok and _image_tag(ns, deploy) == target:
            return self.r.add(name, "Patch", OK, f"{current} → {target}, alle Pods bereit")
        if prepare:
            prepare()
        run(["kubectl", "apply", "-n", ns, "--server-side", "--force-conflicts", "-f", manifest.format(v=current)],
            timeout=600)
        rollout_ok(ns)
        self.r.add(name, "Patch", FAIL, f"{target} nicht gesund → zurück auf {current}. {detail}")

    def argocd(self) -> None:
        current = _image_tag("argocd", "argocd-server")
        if current:
            self._k8s_patch("ArgoCD", "argocd", "argocd-server", current, _gh_releases("argoproj/argo-cd"),
                            ARGOCD_MANIFEST)

    def ingress(self) -> None:
        current = _image_tag("ingress-nginx", "ingress-nginx-controller")
        tags = [t.removeprefix("controller-") for t in _gh_releases("kubernetes/ingress-nginx") if t.startswith("controller-v")]

        def delete_admission_jobs():  # Jobs sind unveränderlich → vor dem Apply löschen
            run(["kubectl", "delete", "job", "-n", "ingress-nginx", "ingress-nginx-admission-create",
                 "ingress-nginx-admission-patch", "--ignore-not-found"], timeout=60)
        if current:
            self._k8s_patch("ingress-nginx", "ingress-nginx", "ingress-nginx-controller", current, tags,
                            INGRESS_MANIFEST, prepare=delete_admission_jobs)

    # ── Git ───────────────────────────────────────────────────
    def commit(self) -> None:
        if not self.changed_files or self.dry_run:
            return
        if any(c.level == FAIL for c in self.r.checks):
            return self.r.add("Repo", "Commit", WARN, "nicht committet, weil ein Schritt fehlgeschlagen ist")
        rc, diff = run(["git", "status", "--porcelain", *self.changed_files], cwd=REPO_DIR)
        if not diff.strip():
            return
        msg = "chore: " + ", ".join(self.commit_notes) + " (Ops-Agent)\n\nAutomatisch nach erfolgreicher Verifikation."
        cmds = [["git", "add", *self.changed_files], ["git", "commit", "-q", "-m", msg],
                ["git", "push", "-q", "origin", "main"]]
        for cmd in cmds:
            rc, out = run(cmd, cwd=REPO_DIR, timeout=120)
            if rc != 0:
                return self.r.add("Repo", "Commit", WARN, f"{' '.join(cmd[:2])} fehlgeschlagen: {out[-150:]}")
        self.act(f"committet und gepusht: {msg.splitlines()[0]}")

    # ── Ablauf ────────────────────────────────────────────────
    def run(self) -> Result:
        self.brew()
        if self.mode == "weekly":
            if not k8s_ready():  # z.B. sonntags morgens: Docker Desktop noch nicht gestartet
                run(["open", "-a", "Docker"], timeout=30)
                wait_until(k8s_ready, 300, 10)
            if not k8s_ready():
                self.r.add("Kubernetes", "API", FAIL, "nicht bereit — Kubernetes-Updates übersprungen")
            else:
                self.openwebui()
                self.argocd()
                self.ingress()
            self.mlxlm()
        self.commit()
        return self.r

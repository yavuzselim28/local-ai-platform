"""Patch agent: applies updates — per component: check → back up → update → verify → roll back if needed.

One run (daily) updates everything:
  brew formulae and casks, Docker Desktop (its own updater, no sudo; then waits for Docker/Kubernetes),
  Open WebUI (GitOps: DB backup → commit → ArgoCD → verify, else git revert) if Kubernetes is up,
  mlx-lm, MemPalace (always with backup), ArgoCD and ingress-nginx:
  patches always; minor/major versions automatically if the scout (model) read the release notes
  and nothing affects this setup — otherwise queued for "ai ops approve" (a human decides with y/n).
  If the model isn't running, it is started briefly for the assessment.

Every applied (or rolled back) change ends up in ops/state/changes.jsonl (ai ops report --changes).
dry_run=True only shows what would happen.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
import zlib
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from lib import (BACKUP_DIR, ENVIRONMENT, WEBUI_URL, WEBUI_APP, WEBUI_NS, ENV, FAIL, INFO, MEMPALACE_HOME, MEMPALACE_LABEL, MEMPALACE_PY, MEMPALACE_PYTHON, MEMPALACE_URL, OK,
                 WARN, REPO_DIR, STATE_DIR, WEBUI_VALUES, Result, Unverified, Update, argo_app, argo_refresh, gitops_push,
                 gitops_revert, docker_desktop_update, http_json, http_status, load_state, log_change, new_backup, prune_backups, run,
                 save_state, version_kind)
from i18n import tr  # noqa: E402
from agents import webui_db
from agents.health import _gh_releases, _image_tag
from agents.scout import DAILY, assess, auto_ok, cached, model_ready, setup_context

KEEP_BACKUPS = 5
LAUNCHD_UNKNOWN = 113          # exit code of "launchctl print" for a service that is not loaded
PIPX_PY = Path.home() / ".local/pipx/venvs/mlx-lm/bin/python"
ARGOCD_MANIFEST = "https://raw.githubusercontent.com/argoproj/argo-cd/{v}/manifests/install.yaml"
# variant "cloud" (service type LoadBalancer) or "kind", see settings.py
INGRESS_MANIFEST = ("https://raw.githubusercontent.com/kubernetes/ingress-nginx/controller-{v}/deploy/static/provider/"
                    + ENVIRONMENT.ingress + "/deploy.yaml")


def _delete_ingress_admission_jobs() -> None:   # jobs are immutable → delete before applying
    run(["kubectl", "delete", "job", "-n", "ingress-nginx", "ingress-nginx-admission-create",
         "ingress-nginx-admission-patch", "--ignore-not-found"], timeout=60)


# Kubernetes components installed from upstream manifests (no Helm): update = new manifest
# apply, rollback = reapply the old manifest.
K8S = {
    "ArgoCD": {"ns": "argocd", "deploy": "argocd-server", "manifest": ARGOCD_MANIFEST,
               "repo": "argoproj/argo-cd", "tag_prefix": "", "prepare": None},
    "ingress-nginx": {"ns": "ingress-nginx", "deploy": "ingress-nginx-controller", "manifest": INGRESS_MANIFEST,
                      "repo": "kubernetes/ingress-nginx", "tag_prefix": "controller-",
                      "prepare": _delete_ingress_admission_jobs},
}


def k8s_versions(name: str) -> tuple[str, list[str]]:
    """(installierte Version, Release-Tags neueste zuerst) einer Komponente aus K8S."""
    cfg = K8S[name]
    current = _image_tag(cfg["ns"], cfg["deploy"])
    pre = cfg["tag_prefix"]
    tags = [t.removeprefix(pre) for t in _gh_releases(cfg["repo"]) if t.startswith(pre + "v")]
    return current, tags


def newer_version(current: str, tags: list[str]) -> tuple[str, str] | None:
    """Newest minor/major version above `current`: (version, "minor"|"major") or None."""
    newer = [t for t in tags if version_kind(current, t) in ("minor", "major")]
    return (newer[0], version_kind(current, newer[0])) if newer else None


@contextmanager
def ai_stack(log_name: str = "ai-qwen-test.log"):
    """Daily model + gateway for the duration of the block — only starts them if not already running."""
    if model_ready():
        yield True
        return
    log = open(STATE_DIR / log_name, "w")
    proc = subprocess.Popen([str(REPO_DIR / "scripts/ai-qwen.sh")], stdout=log, stderr=log,
                            start_new_session=True, env=ENV)
    try:
        yield wait_until(model_ready, 180, 5)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            proc.kill()


def wait_until(check, timeout: float, interval: float = 5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(interval)
    return False


def set_webui_image(text: str, version: str) -> str:
    return re.sub(r"(open-webui/open-webui:)v?[0-9][\w.\-]*", rf"\g<1>{version}", text)


def argo_deployed(app: str, commit: str) -> bool:
    a = argo_app(app)
    return a.get("revision") == commit and a.get("sync") == "Synced" and a.get("health") == "Healthy"


def k8s_ready() -> bool:
    return run(["kubectl", "get", "--raw=/readyz"], timeout=10) == (0, "ok")


def rollout_ok(ns: str, kinds=("deployment", "statefulset"), timeout: int = 300) -> tuple[bool, str]:
    for kind in kinds:
        rc, names = run(["kubectl", "get", kind, "-n", ns, "-o", "name"], timeout=20)
        if rc != 0:
            return False, tr("{kind} in {ns} cannot be queried: {names}", kind=kind, ns=ns, names=names[-150:])
        for name in names.split():
            rc, out = run(["kubectl", "rollout", "status", name, "-n", ns, f"--timeout={timeout}s"], timeout=timeout + 30)
            if rc != 0:
                return False, f"{name}: {out[-200:]}"
    return True, ""


class PatchAgent:
    def __init__(self, mode: str, dry_run: bool = False, channel: str = "latest", retry_failed: bool = True):
        self.mode, self.dry_run, self.channel, self.retry_failed = mode, dry_run, channel, retry_failed
        self.pins: dict[str, str] | None = None   # release channel: fixed versions from versions.json
        self.r = Result(agent=f"patch ({mode}{tr(", dry run") if dry_run else ''})")

    def act(self, text: str) -> None:
        self.r.actions.append((tr("[dry run] would: ") if self.dry_run else "") + text)

    # used by agents/release.py
    wait = staticmethod(lambda check, timeout, interval: wait_until(check, timeout, interval))
    k8s_ready = staticmethod(lambda: k8s_ready())

    def pinned_components(self, pins: dict[str, str]) -> None:
        """Release channel: exactly these versions, no scout and no queue — the release was tested as a whole."""
        self.pins = pins
        for name in K8S:
            current, target = _image_tag(K8S[name]["ns"], K8S[name]["deploy"]), pins.get(name.lower(), "")
            if not current or not target:
                self.r.add(name, "Version", WARN, tr("version cannot be determined"))
            elif current == target:
                self.r.add(name, "Version", OK, tr("as in the release ({current})", current=current))
            elif not version_kind(current, target):
                self.r.add(name, "Version", INFO, tr("{current} is newer than in the release ({target}) — no downgrade",
                                                     current=current, target=target))
            else:
                self.act(tr("{name} {current} → {target} (release; rollback to {current} on failure)",
                            name=name, current=current, target=target))
                if not self.dry_run:
                    self._k8s_apply(name, current, target, "auto")
        if ENVIRONMENT.host:
            self.mlxlm()
            self.mempalace()

    def _wanted(self, package: str) -> str:
        """Version to install for a PyPI package: from the release, otherwise the newest one."""
        if self.pins is not None:
            return self.pins.get(package, "")
        pypi = http_json(f"https://pypi.org/pypi/{package}/json")
        return pypi["info"]["version"] if pypi else ""

    # ── Brew ──────────────────────────────────────────────────
    def brew(self) -> None:
        if not self.dry_run:
            # Upgrades below run with HOMEBREW_NO_INSTALL_CLEANUP: otherwise brew deletes the old Cellar version
            # of python@3.x while this very process runs on it (crash of 2026-12-10: "unknown encoding: idna",
            # no report for 4 days). The old versions are removed here instead, one run later, when this
            # process already runs on the new interpreter.
            run(["brew", "cleanup"], timeout=600)
            rc, out = run(["brew", "update", "--quiet"], timeout=600)
            if rc != 0:
                return self.r.add("Brew", "update", WARN, tr("brew update failed: {out}", out=out[-150:]))
        rc, out = run(["brew", "outdated", "--json=v2"], timeout=120, stderr=False)
        if rc != 0:
            return self.r.add("Brew", "outdated", WARN, out[-150:])
        d = json.loads(out)
        formulae = [f["name"] for f in d.get("formulae", []) if not f.get("pinned")]
        casks = [c["name"] for c in d.get("casks", [])]
        # Docker Desktop: never via brew — the cask needs sudo, and without a password brew still quits Docker first,
        # so every pod restarted and the update failed anyway (2026-12-14). docker_desktop() uses its own updater.
        casks = [c for c in casks if c != "docker-desktop"]
        if not formulae and not casks:
            return self.r.add("Brew", tr("Packages"), OK, tr("everything up to date"))
        for label, names, flag in ((tr("formulae"), formulae, "--formula"), (tr("apps"), casks, "--cask")):
            if not names:
                continue
            self.act(f"brew upgrade {flag} {' '.join(names)}")
            if self.dry_run:
                continue
            rc, out = run(["env", "HOMEBREW_NO_INSTALL_CLEANUP=1", "brew", "upgrade", flag, *names], timeout=1800)
            log_change(f"Brew ({label})", "", ", ".join(names), "auto", "ok" if rc == 0 else "failed",
                       "" if rc == 0 else out[-200:])
            self.r.add("Brew", label, OK if rc == 0 else WARN,
                       f"aktualisiert: {', '.join(names)}" if rc == 0 else tr("error: {out}", out=out[-200:]))

    # ── Docker Desktop ────────────────────────────────────────
    def docker_desktop(self) -> None:
        """Built-in updater (no sudo); Docker restarts → wait for the new version and Kubernetes."""
        current, latest = docker_desktop_update()
        if not current:
            return self.r.add("Docker Desktop", "Version", INFO, tr("not running — update check skipped"))
        if not latest:
            return self.r.add("Docker Desktop", "Version", OK, tr("up to date ({current})", current=current))
        self.act(tr("Docker Desktop {current} → {latest} (its own updater, Docker restarts)",
                    current=current, latest=latest))
        if self.dry_run:
            return
        rc, out = run(["docker", "desktop", "update", "--quiet"], timeout=1800)
        ok = rc == 0 and wait_until(lambda: docker_desktop_update()[0] == latest and k8s_ready(), 900, 15)
        if not k8s_ready():   # e.g. the updater failed after quitting Docker
            run(["open", "-a", "Docker"], timeout=30)
            wait_until(k8s_ready, 600, 10)
        log_change("Docker Desktop", current, latest, "auto", "ok" if ok else "failed", "" if ok else out[-200:])
        self.r.add("Docker Desktop", "Update", OK if ok else WARN,
                   tr("{current} → {latest}, Docker + Kubernetes ready again", current=current, latest=latest) if ok else
                   tr("update to {latest} failed (Kubernetes {state}): {out}", latest=latest, state=tr("ready") if k8s_ready() else tr("NOT ready"), out=out[-150:]))

    # ── Open WebUI ────────────────────────────────────────────
    backup_webui_db = staticmethod(lambda: webui_db.backup())
    restore_webui_db = staticmethod(lambda path, version: webui_db.restore(path, version))
    webui_rollout = staticmethod(lambda: webui_db.rollout())
    webui_started = staticmethod(lambda version: webui_db.started(version))
    webui_pulled = staticmethod(lambda version: webui_db.pulled(version))

    def webui_db_back(self, switched_back, version: str, new: str, backup: Path, rollout: str,
                      started: bool | None) -> tuple[bool, str]:
        """Rollback of patch and release run: restore the database, but only once the old version is confirmed.
        Otherwise the new version could still start and migrate the restored file again.
        rollout: webui_rollout() before the update. Still the same → the new version was never rolled out,
        unless `started` proves the opposite.
        started: webui_started(new) before the switch back. Only a version that ran can have migrated the database;
        otherwise restoring would just lose the newest chats. Unknown → a human decides."""
        if not self.wait(switched_back, 300, 3):
            return False, tr("switch back to {version} not confirmed after 5 min, so the database was left alone",
                             version=version)
        now = self.webui_rollout()
        if not rollout or not now:
            return False, tr("cannot be told whether the new version ran, so the database was left alone")
        if now == rollout and started is not True:
            return True, tr("unchanged, the new version never started")
        if started is False and self.webui_pulled(new) is not False:   # its image arrived after we looked
            started = None
        if started is False:
            return True, tr("left alone, the container of the new version never started")
        if started is None:
            return False, (tr("cannot be told whether the new version ran, so the database was left alone (restoring "
                              "would delete chats since the backup)"))
        ok, detail = self.restore_webui_db(backup, version)
        return ok, tr("restored from {detail}", detail=detail) if ok else detail

    def openwebui(self) -> None:
        current = _image_tag(WEBUI_NS, WEBUI_APP)
        tags = _gh_releases("open-webui/open-webui", 5)
        latest = tags[0].lstrip("v") if tags else ""
        if not current or not latest:
            return self.r.add("Open WebUI", "Version", WARN, tr("version cannot be determined"))
        if not version_kind(current, latest):
            return self.r.add("Open WebUI", "Version", OK, tr("up to date ({current})", current=current))
        self.act(tr("Open WebUI {current} → {latest} (database backup → commit → ArgoCD → version check; git revert on "
                    "failure)",
                    current=current, latest=latest))
        if self.dry_run:
            return
        rollout = self.webui_rollout()
        if not rollout:   # a rollback could not tell later whether the new version ran
            return self.r.add("Open WebUI", "Update", WARN, tr("starting state not readable — update NOT installed"))
        backup = self.backup_webui_db()
        if not backup:
            return self.r.add("Open WebUI", "Backup", FAIL, tr("database backup failed — update NOT installed"))
        ok, commit = gitops_push(WEBUI_VALUES, lambda t: set_webui_image(t, latest),
                                 f"chore: Open WebUI {current} → {latest} (Ops-Agent)\n\nDatabase backup: {backup.name}")
        if not ok and isinstance(commit, Unverified):   # it may be public, then ArgoCD is already rolling it out
            detail = tr("{current} → {latest}: unclear whether it was installed ({commit}). Please check GitHub and "
                        "ArgoCD. Database backup: {backup}",
                        current=current, latest=latest, commit=commit, backup=backup)
            log_change("Open WebUI", current, latest, "auto", "failed", detail)
            return self.r.add("Open WebUI", "Update", FAIL, detail)
        if not ok:
            return self.r.add("Open WebUI", "Update", WARN, tr("{current} → {latest} not installed: {commit}", current=current, latest=latest, commit=commit))
        self.act(tr("committed and pushed: Open WebUI {current} → {latest} ({commit}) — ArgoCD rolls it out",
                    current=current, latest=latest, commit=commit[:7]))

        def healthy() -> bool:
            v = http_json(f"{WEBUI_URL}/api/version", timeout=5)
            return argo_deployed(WEBUI_APP, commit) and bool(v) and v.get("version") == latest
        argo_refresh(WEBUI_APP)
        if wait_until(healthy, 600, 10):
            self.r.add("Open WebUI", "Update", OK, tr("{current} → {latest} through ArgoCD (commit {commit}, backup: "
                                                     "{name})",
                                                     current=current, latest=latest, commit=commit[:7], name=backup.name))
            log_change("Open WebUI", current, latest, "auto", "ok", tr("commit {commit}, database backup {name}", commit=commit[:7], name=backup.name))
            return
        started = self.webui_started(latest)   # before its pods are gone
        # back: undo the commit, ArgoCD rolls the old state out
        ok, rev = gitops_revert(commit, f"revert: Open WebUI {latest} not healthy → back to {current} (Ops-Agent)")
        back, restored, why = False, False, tr("git revert failed")
        if ok:
            argo_refresh(WEBUI_APP)
            restored, why = self.webui_db_back(lambda: argo_app(WEBUI_APP).get("revision") == rev
                                               and _image_tag(WEBUI_NS, WEBUI_APP) == current, current, latest, backup, rollout, started)
            back = restored and wait_until(lambda: argo_deployed(WEBUI_APP, rev) and
                              (http_json(f"{WEBUI_URL}/api/version", timeout=5) or {}).get("version")
                              == current, 600, 10)
        detail = (tr("{latest} not healthy → git revert ({rev}), ArgoCD back to {current}",
                     latest=latest, rev=rev[:7], current=current) if back else
                  tr("{latest} not healthy and rollback NOT confirmed ({rev}) — please check: argocd.local",
                     latest=latest, rev=rev))
        detail += (tr(". Database {why} (backup: {backup})", why=why, backup=backup) if restored else
                   tr(". Database: restore not confirmed ({why}) — backup: {backup}", why=why, backup=backup))
        self.r.add("Open WebUI", "Update", FAIL, detail)
        log_change("Open WebUI", current, latest, "auto", "rolled back" if back else "failed", detail)

    # ── mlx-lm ────────────────────────────────────────────────
    def mlxlm(self) -> None:
        rc, current = run([str(PIPX_PY), "-c", "import mlx_lm; print(mlx_lm.__version__)"], timeout=60)
        latest = self._wanted("mlx-lm")
        if rc != 0 or not latest:
            return self.r.add("mlx-lm", "Version", WARN, tr("version cannot be determined"))
        if not version_kind(current, latest):
            return self.r.add("mlx-lm", "Version", OK, tr("up to date ({current})", current=current))
        if http_status("http://localhost:8083/health") or http_status("http://127.0.0.1:8081/v1/models"):
            return self.r.add("mlx-lm", "Update", INFO, tr("{current} → {latest} available, the AI stack is running — will be "
                                                     "installed by the next run without running models",
                                                     current=current, latest=latest))
        self.act(tr("mlx-lm {current} → {latest} (test with ai test --live, otherwise back to {current})",
                    current=current, latest=latest))
        if self.dry_run:
            return
        rc, out = run(["pipx", "install", "--force", f"mlx-lm=={latest}"], timeout=900)
        ok, detail = rc == 0, out[-200:]
        if ok:
            ok, detail = self._test_ai_stack()
        if ok:
            log_change("mlx-lm", current, latest, "auto", "ok", tr("ai test --live passed"))
            return self.r.add("mlx-lm", "Update", OK, tr("{current} → {latest}, ai test --live passed", current=current, latest=latest))
        rc, out = run(["pipx", "install", "--force", f"mlx-lm=={current}"], timeout=900)
        if rc != 0:
            detail = tr("{latest} faulty ({detail}), reinstalling {current} failed: {out}",
                        latest=latest, detail=detail, current=current, out=out[-200:])
            log_change("mlx-lm", current, latest, "auto", "failed", detail)
            return self.r.add("mlx-lm", "Update", FAIL, detail)
        log_change("mlx-lm", current, latest, "auto", "rolled back", detail)
        self.r.add("mlx-lm", "Update", FAIL, tr("{latest} faulty → back to {current}. {detail}", latest=latest, current=current, detail=detail))

    # ── MemPalace (memory) ─────────────────────────────────
    @staticmethod
    def _mempalace_service(start: bool) -> bool:
        """Stop/start the launchd service; True if confirmed. bootout returns before the service is fully gone — an
        immediate bootstrap then fails (measured 2026-12-02); so wait for it to disappear and retry the start."""
        domain, service = f"gui/{os.getuid()}", f"gui/{os.getuid()}/{MEMPALACE_LABEL}"
        state = lambda: run(["launchctl", "print", service], timeout=10)[0]   # noqa: E731
        loaded = lambda: state() == 0   # noqa: E731
        if not start:
            run(["launchctl", "bootout", service], timeout=60)
            return wait_until(lambda: state() == LAUNCHD_UNKNOWN, 30, 1)   # a hanging launchctl is no proof
        plist = str(Path.home() / f"Library/LaunchAgents/{MEMPALACE_LABEL}.plist")
        return wait_until(lambda: loaded() or run(["launchctl", "bootstrap", domain, plist], timeout=30)[0] == 0, 30, 2)

    @staticmethod
    def _mempalace_ok() -> tuple[bool, str]:
        """Service responds, database intact and a search works (read-only, writes nothing)."""
        if not wait_until(lambda: http_status(f"{MEMPALACE_URL}/healthz") == 200, 90, 3):
            return False, tr("service does not start (log: ~/Library/Logs/mempalace.log)")
        st = http_json(f"{MEMPALACE_URL}/statusz") or {}
        if not st.get("palace", {}).get("sqlite_integrity", {}).get("ok"):
            return False, tr("integrity check failed")
        reply = http_json(f"{MEMPALACE_URL}/mcp", timeout=60, data={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "mempalace_search", "arguments": {"query": "ops test", "limit": 1}}})
        if not reply or "result" not in reply or reply["result"].get("isError"):
            return False, tr("search failed: {reply}", reply=str(reply)[:150])
        return True, st.get("server", {}).get("version", "?")

    def backup_mempalace(self) -> Path | None:
        """Stopped service → consistent copy of ~/.mempalace (palace + configuration), keep the last 5."""
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        dest = new_backup(BACKUP_DIR, "mempalace", ".tar.gz")
        try:
            with tarfile.open(dest, "w:gz") as tar:
                tar.add(MEMPALACE_HOME, arcname=".mempalace", filter=lambda t: None if "/locks" in t.name else t)
        except OSError:
            dest.unlink(missing_ok=True)
            return None
        prune_backups(BACKUP_DIR, "mempalace", ".tar.gz", KEEP_BACKUPS)
        return dest

    @staticmethod
    def _restore_mempalace(backup: Path) -> str:
        """Exchange the palace for the one in the backup, "" if done. Unpacked next to it first: whatever fails, the
        palace is a complete one, before or after."""
        broken = MEMPALACE_HOME.with_name(f".mempalace.broken-{datetime.now():%Y%m%d%H%M%S}")
        try:
            with tempfile.TemporaryDirectory(prefix=".mempalace.restore-", dir=MEMPALACE_HOME.parent) as d:
                with tarfile.open(backup) as tar:
                    tar.extractall(d, filter="data")
                new = Path(d) / ".mempalace"
                if not (new / "palace/chroma.sqlite3").is_file():
                    return tr("the archive contains no palace")
                MEMPALACE_HOME.rename(broken)
                try:
                    new.rename(MEMPALACE_HOME)
                except OSError:
                    broken.rename(MEMPALACE_HOME)
                    raise
        except (OSError, EOFError, tarfile.TarError, zlib.error) as e:
            return f"{type(e).__name__}: {e}"[:200]
        return ""

    def mempalace(self) -> None:
        if not MEMPALACE_PY.exists():
            return self.r.add("MemPalace", "Installation", INFO, tr("not installed (memory/install.sh)"))
        rc, current = run([str(MEMPALACE_PY), "-c", "import mempalace; print(mempalace.__version__)"], timeout=60)
        latest = self._wanted("mempalace")
        update = rc == 0 and latest and version_kind(current, latest)
        self.act(tr("back up MemPalace (service stopped briefly)") + (tr(", then {current} → {latest} with a test, otherwise rollback",
                                                     current=current, latest=latest)
                                                              if update else ""))
        if self.dry_run:
            return
        if held := load_state("mempalace").get("held"):   # software and data of an earlier run may not fit together
            if run(["launchctl", "print", f"gui/{os.getuid()}/{MEMPALACE_LABEL}"], timeout=10)[0] != 0 or not self._mempalace_ok()[0]:
                return self.r.add("MemPalace", tr("Service"), FAIL, tr("stays stopped, neither backup nor update. {held} Then start it by "
                                                     "hand (memory/install.sh); if it runs without errors, the next run "
                                                     "continues normally",
                                                     held=held))
            save_state("mempalace", {})
        start, ran = True, False                         # ran: the new version may have migrated the palace
        try:
            if not self._mempalace_service(start=False):   # copying a palace in use gives an inconsistent backup
                return self.r.add("MemPalace", "Backup", FAIL, tr("service could not be stopped — neither backup nor update"))
            backup = self.backup_mempalace()
            if not backup:
                return self.r.add("MemPalace", "Backup", FAIL, tr("backup failed — no update"))
            self.r.add("MemPalace", "Backup", OK, backup.name)
            if not update:
                return
            try:     # before the first change, for the next runs too: only a confirmed end takes it away again
                save_state("mempalace", {"held": tr("The update {current} → {latest} was not safely completed or taken "
                                                    "back. First install {current} and restore the palace from {backup}.",
                                                    current=current, latest=latest, backup=backup)})
            except OSError as e:
                return self.r.add("MemPalace", "Update", FAIL, tr("no update, state cannot be saved: {e}", e=e))
            start = False                                # until software and data are known to fit together
            rc, out = run(["pipx", "install", "--force", "--python", MEMPALACE_PYTHON, f"mempalace=={latest}"], timeout=900)
            if rc == 0:
                ran = True
                self._mempalace_service(start=True)
                ok, detail = self._mempalace_ok()
                if ok:
                    start = True
                    log_change("MemPalace", current, latest, "auto", "ok", f"backup {backup.name}")
                    return self.r.add("MemPalace", "Update", OK, tr("{current} → {latest}, service and search ok", current=current, latest=latest))
                if not self._mempalace_service(start=False):   # never exchange the palace under a running service
                    detail = (tr("{latest} faulty ({detail}), rollback NOT possible: the service could not be stopped — "
                                 "backup: {backup}",
                                 latest=latest, detail=detail, backup=backup))
                    log_change("MemPalace", current, latest, "auto", "failed", detail)
                    return self.r.add("MemPalace", "Update", FAIL, detail)
            else:
                detail = out[-200:]
            rc, out = run(["pipx", "install", "--force", "--python", MEMPALACE_PYTHON, f"mempalace=={current}"], timeout=900)
            installed = run([str(MEMPALACE_PY), "-c", "import mempalace; print(mempalace.__version__)"], timeout=60)
            if rc != 0 or installed != (0, current):   # the old data under the new software would be migrated again
                start = not ran and installed == (0, current)   # e.g. no network: nothing was replaced, neither software nor data
                detail = (tr("{latest} faulty ({detail}), reinstalling {current} NOT confirmed: {out} — palace left "
                             "alone, service {state}, backup: {backup}",
                             latest=latest, detail=detail, current=current, out=out[-150:], state=tr("keeps running") if start else tr("stays stopped"), backup=backup))
                log_change("MemPalace", current, latest, "auto", "failed", detail)
                return self.r.add("MemPalace", "Update", FAIL, detail)
            if why := self._restore_mempalace(backup):   # the new version may already have migrated the palace
                detail = (tr("{latest} faulty ({detail}), {current} is back, but the palace is not ({why}). The service "
                             "stays stopped, palace unchanged, backup: {backup}",
                             latest=latest, detail=detail, current=current, why=why, backup=backup))
                log_change("MemPalace", current, latest, "auto", "failed", detail)
                return self.r.add("MemPalace", "Update", FAIL, detail)
            start = True
            self._mempalace_service(start=True)
            ok, now = self._mempalace_ok()               # "rolled back" only if the old version really works again
            log_change("MemPalace", current, latest, "auto", "rolled back" if ok else "failed",
                       tr("palace from {name}; {detail}", name=backup.name, detail=detail) + ("" if ok else tr("; afterwards: {now}", now=now)))
            self.r.add("MemPalace", "Update", FAIL, tr("{latest} faulty → back to {current}, palace from {name}", latest=latest, current=current, name=backup.name)
                       + (tr(" restored. {detail}", detail=detail) if ok else tr(", but it does NOT run ({now}) — please check", now=now)))
        finally:
            if start:
                self._mempalace_service(start=True)
                ok, detail = self._mempalace_ok()
                if not ok:
                    self.r.add("MemPalace", tr("Service"), FAIL, detail)
                elif load_state("mempalace"):            # only now it is proven that software and data fit together
                    save_state("mempalace", {})

    @staticmethod
    def _test_ai_stack() -> tuple[bool, str]:
        with ai_stack() as up:
            if not up:
                return False, tr("the stack did not start (log: ops/state/ai-qwen-test.log)")
            rc, out = run(["python3", str(REPO_DIR / "scripts/test_gateway.py"), "--live"], timeout=900, cwd=REPO_DIR)
            return rc == 0, out[-300:]

    # ── Kubernetes components (ArgoCD, ingress-nginx) ──────────
    def _k8s_apply(self, name: str, current: str, target: str, trigger: str, assessment: dict | None = None) -> bool:
        """Apply the manifest of `target` → check rollout + image → otherwise reapply the manifest of `current`."""
        cfg = K8S[name]
        ns, manifest, prepare = cfg["ns"], cfg["manifest"], cfg["prepare"]
        if prepare:
            prepare()
        rc, out = run(["kubectl", "apply", "-n", ns, "--server-side", "--force-conflicts", "-f",
                       manifest.format(v=target)], timeout=600)
        ok, detail = (rc == 0, out[-200:])
        if ok:
            ok, detail = rollout_ok(ns)
        if ok and _image_tag(ns, cfg["deploy"]) == target:
            self.r.add(name, "Update", OK, tr("{current} → {target}, all pods ready", current=current, target=target))
            log_change(name, current, target, trigger, "ok", tr("all pods ready"), assessment)
            return True
        if prepare:
            prepare()
        rc, out = run(["kubectl", "apply", "-n", ns, "--server-side", "--force-conflicts", "-f",
                       manifest.format(v=current)], timeout=600)
        back, why = rollout_ok(ns) if rc == 0 else (False, out[-150:])
        if back and (now := _image_tag(ns, cfg["deploy"])) != current:   # healthy, but is it the old version?
            back, why = False, tr("installed is {now}", now=now or tr("unknown"))
        self.r.add(name, "Update", FAIL, tr("{target} not healthy → ", target=target) + (tr("back to {current}", current=current) if back else
                   tr("rollback to {current} NOT confirmed ({why}) — please check", current=current, why=why)) + f". {detail}")
        log_change(name, current, target, trigger, "rolled back" if back else "failed", detail, assessment)
        return False

    def _queue(self, name: str, current: str, target: str, kind: str, reason: str, a: dict | None, failed: bool = False) -> None:
        """Queue for "ai ops approve" (replaces an older entry for the same component)."""
        if self.dry_run:
            return self.act(tr("queue {name} {current} → {target} for approval (ai ops approve) — {reason}",
                               name=name, current=current, target=target, reason=reason))
        self.r.add(name, tr("Approval needed"), WARN, tr("{current} → {target} is waiting for you: ai ops approve — {reason}",
                                                    current=current, target=target, reason=reason))
        pending = load_state("pending")
        old = pending.get(name, {})
        pending[name] = {"current": current, "target": target, "kind": kind, "reason": reason, "failed": failed,
                         "summary": (a or {}).get("summary", ""), "assessment": a,
                         "since": old.get("since") if old.get("target") == target else
                         datetime.now().isoformat(timespec="seconds")}
        save_state("pending", pending)

    @staticmethod
    def _unqueue(name: str) -> None:
        pending = load_state("pending")
        if pending.pop(name, None) is not None:
            save_state("pending", pending)

    def k8s_component(self, name: str) -> None:
        current, tags = k8s_versions(name)
        if not current or not tags:
            return self.r.add(name, "Version", WARN, tr("version cannot be determined"))
        jump = newer_version(current, tags)
        if not jump:
            if not self.dry_run:
                self._unqueue(name)   # queue entry done (e.g. updated by hand)
        else:
            target, kind = jump
            label = tr("major version") if kind == "major" else tr("minor version")
            a = assess(Update(name, current, target, kind))
            before = load_state("pending").get(name, {})
            if before.get("failed") and before.get("target") == target:   # not the same failure every day
                self._queue(name, current, target, kind, before["reason"], a, failed=True)
            elif auto_ok(a):
                self.act(tr("{name} {current} → {target} ({label}; Scout: does not affect your setup; rollback to "
                            "{current} on failure)",
                            name=name, current=current, target=target, label=label))
                if self.dry_run:
                    return
                self._unqueue(name)
                if self._k8s_apply(name, current, target, "auto", a):
                    return
                self._queue(name, current, target, kind, tr("the automatic attempt failed and was rolled back — details in the "
                                                     "report"), a, failed=True)
                return
            else:
                if not a or a.get("source") != DAILY:
                    reason = tr("the release notes could not be read by the model")
                else:
                    reason = tr("Scout: affects your setup — {summary}", summary=a.get('summary', ''))
                self._queue(name, current, target, kind, reason, a)
        # patches within the installed minor version: always automatic
        minor = ".".join(current.split(".")[:2]) + "."
        same_minor = [t for t in tags if t.startswith(minor)]
        if not same_minor or not version_kind(current, same_minor[0]):
            return self.r.add(name, "Patch", OK, tr("current patch level ({current})", current=current))
        target = same_minor[0]
        self.act(tr("{name} {current} → {target} (patch; rollback to {current} on failure)",
                    name=name, current=current, target=target))
        if not self.dry_run:
            self._k8s_apply(name, current, target, "auto")

    def needs_model(self) -> bool:
        """Is there a minor/major version whose release notes no model has read yet?"""
        for name in K8S:
            current, tags = k8s_versions(name)
            jump = current and tags and newer_version(current, tags)
            if jump and not cached(name, current, jump[0], setup_context(name))[1]:
                return True
        return False

    def kubernetes(self) -> None:
        if not self.dry_run and not model_ready() and self.needs_model():
            self.act(tr("started the Daily model briefly so that the scout can read the release notes"))
            with ai_stack("ai-qwen-scout.log") as up:
                if not up:
                    self.r.add(tr("Release scout"), tr("Model"), WARN, tr("the Daily model did not start — minor/major versions are only "
                                                     "queued (log: ops/state/ai-qwen-scout.log)"))
                for name in K8S:
                    self.k8s_component(name)
            return
        for name in K8S:
            self.k8s_component(name)

    def approve(self, name: str) -> bool:
        """Install an update approved by a human (ai ops approve)."""
        item = load_state("pending").get(name)
        if not item:
            return False
        current, _ = k8s_versions(name)
        if not current:
            self.r.add(name, "Version", FAIL, tr("installed version cannot be determined"))
            return False
        if not version_kind(current, item["target"]):
            self._unqueue(name)
            self.r.add(name, "Update", OK, tr("already on {current}", current=current))
            return True
        self.act(tr("{name} {current} → {target} (approved; rollback to {current} on failure)",
                    name=name, current=current, target=item['target']))
        if self.dry_run:
            return True
        ok = self._k8s_apply(name, current, item["target"], "approved", item.get("assessment"))
        if ok:
            self._unqueue(name)
        return ok

    # ── Flow ──────────────────────────────────────────────────
    # ── Secrets ───────────────────────────────────────────────
    def rotation(self) -> None:
        """Gateway key older than ROTATE_AFTER_DAYS → rotate without downtime (agents/rotate.py)."""
        from agents.rotate import COMPONENT, Rotator
        try:
            Rotator(self.r, dry_run=self.dry_run).run_if_due()
        except Exception as e:   # a rotation bug must not cost the rest of the run its report
            self.r.add("Secrets", COMPONENT, FAIL, tr("rotation agent crashed: {type}: {e}", type=type(e).__name__, e=e))

    def run(self) -> Result:
        if self.channel == "release":
            from agents.release import ReleaseSync
            ReleaseSync(self, self.retry_failed).run()
            return self.r
        if ENVIRONMENT.host:
            self.brew()
            self.docker_desktop()
        if not k8s_ready():   # Docker Desktop not running: try again on the next run
            self.r.add("Kubernetes", "API", INFO, tr("not ready — Open WebUI/Kubernetes updates skipped"))
        else:
            self.openwebui()
            self.kubernetes()
            self.rotation()
        if ENVIRONMENT.host:
            self.mlxlm()
            self.mempalace()
        return self.r

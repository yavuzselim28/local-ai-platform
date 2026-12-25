"""Patch agent: software of the Mac itself — Homebrew, Docker Desktop, mlx-lm."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from agents import evaluation
from agents.patch_base import Component, StackLeft, ai_stack, pipx_install
from i18n import tr
from lib import FAIL, INFO, OK, REPO_DIR, WARN, docker_desktop_update, http_status, log_change, run, step, version_kind

PIPX_PY = Path.home() / ".local/pipx/venvs/mlx-lm/bin/python"


class Brew(Component):
    def update(self) -> None:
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
        # so every pod restarted and the update failed anyway (2026-12-14). DockerDesktop uses its own updater.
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
                       tr("updated: {names}", names=", ".join(names)) if rc == 0 else tr("error: {out}", out=out[-200:]))


class DockerDesktop(Component):
    def update(self) -> None:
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
        ok = rc == 0 and self.job.wait(lambda: docker_desktop_update()[0] == latest and self.job.k8s_ready(), 900, 15)
        if not self.job.k8s_ready():   # e.g. the updater failed after quitting Docker
            run(["open", "-a", "Docker"], timeout=30)
            self.job.wait(self.job.k8s_ready, 600, 10)
        log_change("Docker Desktop", current, latest, "auto", "ok" if ok else "failed", "" if ok else out[-200:])
        self.r.add("Docker Desktop", "Update", OK if ok else WARN,
                   tr("{current} → {latest}, Docker + Kubernetes ready again", current=current, latest=latest) if ok else
                   tr("update to {latest} failed (Kubernetes {state}): {out}", latest=latest, state=tr("ready") if self.job.k8s_ready() else tr("NOT ready"), out=out[-150:]))


STACK = ("http://localhost:8083/health", "http://127.0.0.1:8081/v1/models")


class MlxLm(Component):
    def update(self) -> None:
        rc, current = run([str(PIPX_PY), "-c", "import mlx_lm; print(mlx_lm.__version__)"], timeout=60)
        latest = self.job.wanted("mlx-lm")
        if rc != 0 or not latest:
            return self.r.add("mlx-lm", "Version", WARN, tr("version cannot be determined"))
        if not version_kind(current, latest):
            return self.r.add("mlx-lm", "Version", OK, tr("up to date ({current})", current=current))
        if any(http_status(url) for url in STACK):
            return self.r.add("mlx-lm", "Update", INFO, tr("{current} → {latest} available, the AI stack is running — will be "
                                                     "installed by the next run without running models",
                                                     current=current, latest=latest))
        self.act(tr("mlx-lm {current} → {latest} (test with ai test --live, otherwise back to {current})",
                    current=current, latest=latest))
        if self.dry_run:
            return
        try:
            before = self._evaluate()
        except StackLeft as e:          # never replace a program that is still running
            return self.r.add("mlx-lm", "Update", WARN, str(e))
        if any(http_status(url) for url in STACK):      # started by the user during the evaluation
            return self.r.add("mlx-lm", "Update", INFO, tr("the AI stack was started meanwhile, the update waits for the next run"))
        rc, out = run(pipx_install("mlx-lm", latest), timeout=900)
        ok, detail = rc == 0, out[-200:]
        if ok:
            ok, detail = self._test_ai_stack()
        if ok:
            log_change("mlx-lm", current, latest, "auto", "ok", tr("ai test --live passed"))
            self.r.add("mlx-lm", "Update", OK, tr("{current} → {latest}, ai test --live passed", current=current, latest=latest))
            return self._quality(before)
        rc, out = run(pipx_install("mlx-lm", current), timeout=900)
        if rc != 0:
            detail = tr("{latest} faulty ({detail}), reinstalling {current} failed: {out}",
                        latest=latest, detail=detail, current=current, out=out[-200:])
            log_change("mlx-lm", current, latest, "auto", "failed", detail)
            return self.r.add("mlx-lm", "Update", FAIL, detail)
        log_change("mlx-lm", current, latest, "auto", "rolled back", detail)
        self.r.add("mlx-lm", "Update", FAIL, tr("{latest} faulty → back to {current}. {detail}", latest=latest, current=current, detail=detail))

    def _evaluate(self) -> dict | None:
        """The fixed questions of ai eval. Whatever goes wrong with them: no result, the update does not depend on it."""
        try:
            with ai_stack("ai-qwen-eval.log") as up:
                if not up:
                    raise evaluation.NotReady(tr("the stack did not start (log: {log})", log="ops/state/ai-qwen-eval.log"))
                with step("eval"):
                    result = evaluation.evaluate()
            evaluation.save(result)
            return result
        except StackLeft:
            raise
        except Exception as e:  # noqa: BLE001
            self.r.add("mlx-lm", "ai eval", WARN, tr("not evaluated: {error}", error=f"{type(e).__name__}: {e}"[:300]))
            return None

    def _quality(self, before: dict | None) -> None:
        """Only advice: a few fixed questions are no reason to undo an update by themselves."""
        try:
            after = self._evaluate() if before else None
        except StackLeft as e:
            return self.r.add("mlx-lm", "ai eval", WARN, str(e))
        if not before or not after:
            return
        worse, other = evaluation.compare(before, after)
        text = "; ".join([*worse, *other]) or tr("no clear difference")
        self.r.add("mlx-lm", "ai eval", WARN if worse else OK, f"{text} ({evaluation.summary(after)})")

    @staticmethod
    def _test_ai_stack() -> tuple[bool, str]:
        try:
            with ai_stack() as up:
                if not up:
                    return False, tr("the stack did not start (log: ops/state/ai-qwen-test.log)")
                rc, out = run(["python3", str(REPO_DIR / "scripts/test_gateway.py"), "--live"], timeout=900, cwd=REPO_DIR)
                return rc == 0, out[-300:]
        except (OSError, subprocess.SubprocessError) as e:      # untested is not passed: back to the old version
            return False, f"{type(e).__name__}: {e}"[:300]

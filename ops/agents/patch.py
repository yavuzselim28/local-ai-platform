"""Patch agent: applies updates — per component: check → back up → update → verify → roll back if needed.

One run (daily) updates everything:
  brew formulae and casks, Docker Desktop (its own updater, no sudo; then waits for Docker/Kubernetes),
  Open WebUI (GitOps: DB backup → commit → ArgoCD → verify, else git revert) if Kubernetes is up,
  mlx-lm, MemPalace (always with backup), ArgoCD and Envoy Gateway:
  patches always; minor/major versions automatically if the scout (model) read the release notes
  and nothing affects this setup — otherwise queued for "ai ops approve" (a human decides with y/n).
  If the model isn't running, it is started briefly for the assessment.

Every applied (or rolled back) change ends up in ops/state/changes.jsonl (ai ops report --changes).
The steps of each component are in patch_host.py, patch_webui.py, patch_mempalace.py and patch_k8s.py.
dry_run=True only shows what would happen.
"""
from __future__ import annotations

from agents.patch_base import Job
from agents.patch_host import Brew, DockerDesktop, MlxLm
from agents.patch_k8s import Kubernetes
from agents.patch_mempalace import MemPalace
from agents.patch_webui import OpenWebUI
from agents.recovery import Recovery
from agents.scan import Scan
from i18n import tr
from lib import ENVIRONMENT, FAIL, INFO, Result, step


class PatchAgent(Job):
    def __init__(self, mode: str, dry_run: bool = False, channel: str = "latest", retry_failed: bool = True):
        super().__init__(Result(agent=f"patch ({mode}{tr(', dry run') if dry_run else ''})"), dry_run)
        self.channel, self.retry_failed = channel, retry_failed
        self.brew, self.docker, self.mlxlm = Brew(self), DockerDesktop(self), MlxLm(self)
        self.webui, self.k8s, self.mempalace = OpenWebUI(self), Kubernetes(self), MemPalace(self)
        self.recovery, self.scan = Recovery(self), Scan(self)

    def pinned_components(self, pins: dict[str, str]) -> None:
        """Release channel: exactly these versions, no scout and no queue — the release was tested as a whole."""
        self.pins = pins
        self.k8s.pinned(pins)
        if ENVIRONMENT.host:
            self.mlxlm.update()
            self.mempalace.update()

    def rotation(self) -> None:
        """Gateway key older than ROTATE_AFTER_DAYS → rotate without downtime (agents/rotate.py)."""
        from agents.rotate import COMPONENT, Rotator
        try:
            with step("rotate"):
                Rotator(self.r, dry_run=self.dry_run).run_if_due()
        except Exception as e:   # a rotation bug must not cost the rest of the run its report
            self.r.add("Secrets", COMPONENT, FAIL, tr("rotation agent crashed: {type}: {e}", type=type(e).__name__, e=e))

    def run(self) -> Result:
        self.updates()
        for name, part in (("Recovery", self.recovery), ("Scan", self.scan)):       # after the updates: what is there now
            try:
                with step(name.lower()):
                    part.update()
            except Exception as e:  # must not cost the rest of the run its report
                self.r.add(name, "Agent", FAIL, tr("crashed: {type}: {e}", type=type(e).__name__, e=e))
        return self.r

    def updates(self) -> None:
        if self.channel == "release":
            from agents.release import ReleaseSync
            with step("release"):
                return ReleaseSync(self, self.retry_failed).run()
        if ENVIRONMENT.host:
            with step("brew"):
                self.brew.update()
            with step("docker"):
                self.docker.update()
        if not self.k8s_ready():   # Docker Desktop not running: try again on the next run
            self.r.add("Kubernetes", "API", INFO, tr("not ready — Open WebUI/Kubernetes updates skipped"))
        else:
            with step("webui"):
                self.webui.update()
            with step("kubernetes"):
                self.k8s.update()
            self.rotation()
        if ENVIRONMENT.host:
            with step("mlx"):
                self.mlxlm.update()
            with step("mempalace"):
                self.mempalace.update()

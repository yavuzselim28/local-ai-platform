"""Shared by the parts of the patch agent: the run they belong to, and waiting for something to become true."""
from __future__ import annotations

import subprocess
import time
from contextlib import contextmanager

from agents.scout import model_ready
from i18n import tr
from lib import ENV, REPO_DIR, STATE_DIR, Result, http_json, run


def wait_until(check, timeout: float, interval: float = 5) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return True
        time.sleep(interval)
    return False


def k8s_ready() -> bool:
    return run(["kubectl", "get", "--raw=/readyz"], timeout=10) == (0, "ok")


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


class Job:
    """One run: its result, whether it may change anything, and which versions are wanted."""

    def __init__(self, r: Result, dry_run: bool = False):
        self.r, self.dry_run = r, dry_run
        self.pins: dict[str, str] | None = None   # release channel: fixed versions from versions.json

    wait = staticmethod(lambda check, timeout, interval: wait_until(check, timeout, interval))
    k8s_ready = staticmethod(lambda: k8s_ready())

    def act(self, text: str) -> None:
        self.r.actions.append((tr("[dry run] would: ") if self.dry_run else "") + text)

    def wanted(self, package: str) -> str:
        """Version to install for a PyPI package: from the release, otherwise the newest one."""
        if self.pins is not None:
            return self.pins.get(package, "")
        pypi = http_json(f"https://pypi.org/pypi/{package}/json")
        return pypi["info"]["version"] if pypi else ""


class Component:
    """One thing that gets updated. update() checks, backs up, updates, verifies and rolls back if needed."""

    def __init__(self, job: Job):
        self.job, self.r, self.act = job, job.r, job.act

    @property
    def dry_run(self) -> bool:
        return self.job.dry_run

    def update(self) -> None:
        raise NotImplementedError

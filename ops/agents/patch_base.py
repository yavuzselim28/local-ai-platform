"""Shared by the parts of the patch agent: the run they belong to, and waiting for something to become true."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import time
from contextlib import contextmanager

import lib
from agents.scout import model_ready
from i18n import tr
from lib import ENV, REPO_DIR, STATE_DIR, Result, http_json, run


def wait_until(check, timeout: float, interval: float = 5) -> bool:
    """Asks at least once, and a last time when the time is over. Setting the clock changes nothing."""
    deadline = time.monotonic() + timeout
    while not check():
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(interval, left))
    return True


def pipx_install(package: str, version: str, python: str = "") -> list[str]:
    """The command that replaces the installed version of a program by another one.

    Since 1.22 pipx refuses this for environments of an older pipx, because it does not know whether --preinstall was
    used (seen 2026-12-25: neither the update nor the way back worked). Here it never is, so say so in its record."""
    record = lib.PIPX_VENVS / package / "pipx_metadata.json"
    try:
        data = json.loads(record.read_text())
        if "preinstall_packages" not in data["main_package"]:
            data["main_package"]["preinstall_packages"] = []
            tmp = record.with_suffix(".tmp")
            shutil.copy2(record, tmp)              # keeps the permissions
            tmp.write_text(json.dumps(data, indent=4, sort_keys=True))
            os.replace(tmp, record)
    except (OSError, ValueError, KeyError, TypeError):
        pass                                       # pipx decides, its answer is reported
    return ["pipx", "install", "--force", *(["--python", python] if python else []), f"{package}=={version}"]


def k8s_ready() -> bool:
    return run(["kubectl", "get", "--raw=/readyz"], timeout=10) == (0, "ok")


def end_group(proc: subprocess.Popen, patience: float = 60) -> bool:
    """End a process started with start_new_session and everything it started: asked first, then forced."""
    def gone() -> bool:
        proc.poll()                       # collects the exit code: until then it still counts as a member
        try:
            os.killpg(proc.pid, 0)
        except (ProcessLookupError, PermissionError):      # macOS: PermissionError if only finished ones are left
            return True
        return False
    proc.terminate()                      # the launcher ends its servers itself
    if wait_until(gone, patience, 0.2):
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        if wait_until(gone, 10, 0.2):
            return True
    return False


@contextmanager
def ai_stack(log_name: str = "ai-qwen-test.log"):
    """Daily model + gateway for the duration of the block — only starts them if not already running."""
    if model_ready():
        yield True
        return
    with open(STATE_DIR / log_name, "w") as log:      # the process keeps its own copy
        proc = subprocess.Popen([str(REPO_DIR / "scripts/ai-qwen.sh")], stdout=log, stderr=log,
                                start_new_session=True, env=ENV)
    try:
        yield wait_until(model_ready, 180, 5)
    finally:
        end_group(proc)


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

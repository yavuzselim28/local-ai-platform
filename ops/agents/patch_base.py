"""Shared by the parts of the patch agent: the run they belong to, and waiting for something to become true."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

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
            with tempfile.TemporaryDirectory(dir=record.parent.parent, prefix=".record-") as d:      # same volume, own name
                new = Path(d) / record.name
                shutil.copy2(record, new)          # keeps the permissions
                new.write_text(json.dumps(data, indent=4, sort_keys=True))
                os.replace(new, record)
    except (OSError, ValueError, KeyError, TypeError):
        pass                                       # pipx decides, its answer is reported
    return ["pipx", "install", "--force", *(["--python", python] if python else []), f"{package}=={version}"]


def k8s_ready() -> bool:
    return run(["kubectl", "get", "--raw=/readyz"], timeout=10) == (0, "ok")


def end_group(proc: subprocess.Popen, patience: float = 60) -> bool:
    """End a process started with start_new_session and everything it started: asked first, then forced."""
    def gone() -> bool:
        rc, out = run(["ps", "-A", "-o", "pgid=,stat="], timeout=10)
        alive = rc != 0 or any(int(pgid) == proc.pid and stat[0] != "Z" for pgid, stat in map(str.split, out.splitlines()))
        return not alive and proc.poll() is not None      # poll collects the exit code
    proc.terminate()                      # the launcher ends its servers itself
    if wait_until(gone, patience, 0.2):
        return True
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, sig)
        if wait_until(gone, 10, 0.2):
            return True
    return False


class StackLeft(ChildProcessError):
    """The block of ai_stack went through, but what was started for it is still running."""


@contextmanager
def ai_stack(log_name: str = "ai-qwen-test.log"):
    """Daily model + gateway for the duration of the block — only starts them if not already running."""
    if model_ready():
        yield True
        return
    with open(STATE_DIR / log_name, "w") as log:      # the process keeps its own copy
        proc = subprocess.Popen([str(REPO_DIR / "scripts/ai-qwen.sh")], stdout=log, stderr=log,
                                start_new_session=True, env=ENV)
    left = tr("the stack started for a test could not be ended, please check: ai ops status")
    try:
        yield wait_until(model_ready, 180, 5)
    except BaseException as e:
        if not end_group(proc):
            e.add_note(left)              # the error of the block is the more important one
        raise
    if not end_group(proc):
        raise StackLeft(left)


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

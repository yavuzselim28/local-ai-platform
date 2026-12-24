#!/usr/bin/env python3
"""Frees the ports of our model servers before they start again — without hitting anything else.

  python3 scripts/free_ports.py daily coder gateway vision     (ai-qwen.sh; ai-qwen-vllm.sh: vllm)

Only a process that listens on the port, belongs to this user and is the expected program with the model configured here
gets a signal: SIGTERM, and SIGKILL only if it is still there after TERM_S. A server with another model is not ours (after a
change of the model in config.py: stop the old one yourself). The checkout does not matter, all share the models of this Mac.
If the owner of a port cannot be determined, that is an error, never a reason to go on. Clients connected to the port (browser, Docker) are never touched.
If one port is taken by another program, nothing is stopped at all and the exit code is 1.
A process is identified by PID and start time, checked again right before each signal: a PID can be reused.
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from gateway import config

TERM_S = 20.0     # the gateway stops its coder/vision first and waits up to 15 s for them
KILL_S = 5.0
VLLM_PORT = 8000


def _server(program: str, port: int, model: str) -> str:
    return rf"(^|[\s/]){re.escape(program)}\s(?=(.*\s)?--model {re.escape(model)}(\s|$))(.*\s)?--port {port}(\s|$)"


def vllm_model() -> str:
    """The model in ai-qwen-vllm.sh, the only place that names it."""
    m = re.search(r"vllm-swift serve (\S+)", (Path(__file__).parent / "ai-qwen-vllm.sh").read_text())
    return m[1] if m else "?"


# name → (port, pattern of the command line). The gateway may come from any checkout: the models are shared on this Mac.
SERVICES: dict[str, tuple[int, str]] = {
    "daily": (config.DAILY.port, _server("mlx_lm.server", config.DAILY.port, config.DAILY.hf_id)),
    "coder": (config.CODER.port, _server("mlx_lm.server", config.CODER.port, config.CODER.hf_id)),
    "vision": (config.VISION.port, _server("mlx_vlm.server", config.VISION.port, config.VISION.hf_id)),
    "gateway": (config.GATEWAY_PORT, r"/scripts/ai_gateway\.py(\s|$)"),
    "vllm": (VLLM_PORT, rf"vllm-swift\S*\s+serve\s+{re.escape(vllm_model())}(\s|$)"),
}


@dataclass(frozen=True)
class Process:
    pid: int
    uid: int
    started: str
    command: str


class Unclear(RuntimeError):
    """lsof or ps failed: who uses the port is unknown."""


def _out(cmd: list[str]) -> str:
    """Both tools exit with 1 and stay silent if they find nothing; any message means that they failed."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=20, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unclear(f"{cmd[0]}: {e}") from None
    if p.returncode > 1 or (p.returncode and p.stderr.strip()):
        raise Unclear(f"{cmd[0]}: {p.stderr.strip()[:200] or f'exit code {p.returncode}'}")
    return p.stdout


def listeners(port: int) -> list[int]:
    """PIDs that listen on the port (lsof without -sTCP:LISTEN would also name every connected client)."""
    return sorted({int(p) for p in _out(["lsof", "-nP", "-t", f"-iTCP:{port}", "-sTCP:LISTEN"]).split()})


def describe(pid: int) -> Process | None:
    m = re.match(r"\s*(\d+)\s+(\w+\s+\w+\s+\d+\s+[\d:]+\s+\d+)\s+(.*)", _out(["ps", "-ww", "-o", "uid=,lstart=,command=", "-p", str(pid)]))
    return Process(pid, int(m[1]), m[2], m[3].strip()) if m else None


def _signal(p: Process, sig: int) -> bool:
    """Send only if the PID still is this very process; False if it is gone."""
    if describe(p.pid) != p:
        return False
    try:
        os.kill(p.pid, sig)
    except ProcessLookupError:
        return False
    return True


def _gone(processes: list[Process], seconds: float) -> list[Process]:
    """Wait for the processes to end; returns those still running."""
    end = time.monotonic() + seconds
    while (left := [p for p in processes if describe(p.pid) == p]) and time.monotonic() < end:
        time.sleep(0.2)
    return left


def own(name: str) -> tuple[list[Process], list[str]]:
    """(our servers on the port of this service, problems: somebody else is there)."""
    port, pattern = SERVICES[name]
    ours, problems = [], []
    for pid in listeners(port):
        p = describe(pid)
        if p and p.uid == os.getuid() and re.search(pattern, p.command):
            ours.append(p)
        elif p:
            problems.append(f"port {port} ({name}) is used by another program: PID {pid}, {p.command[:120]}")
        elif pid in listeners(port):     # not just ended
            problems.append(f"port {port} ({name}) is used by PID {pid}, which cannot be identified")
    return ours, problems


def terminate(name: str) -> int:
    """SIGTERM to our server on this port, nothing else (watchdog of the gateway); how many got it."""
    return sum(_signal(p, signal.SIGTERM) for p in own(name)[0])


def free(names: list[str], term_s: float = TERM_S, kill_s: float = KILL_S) -> list[str]:
    """Stop our own servers on the ports of these services; returns the problems (empty = all ports are free)."""
    ours: dict[int, Process] = {}
    problems = []
    for name in names:
        found, foreign = own(name)
        ours |= {p.pid: p for p in found}
        problems += foreign
    if problems:
        return problems
    left = _gone([p for p in ours.values() if _signal(p, signal.SIGTERM)], term_s)
    left = _gone([p for p in left if _signal(p, signal.SIGKILL)], kill_s)
    problems = [f"PID {p.pid} does not end: {p.command[:120]}" for p in left]
    # lsof does not show processes of other users; and somebody may have taken a port just now
    return problems + [f"port {SERVICES[n][0]} ({n}) is still in use" for n in names if not problems and listeners(SERVICES[n][0])]


def main(argv: list[str]) -> int:
    if not argv or any(n not in SERVICES for n in argv):
        sys.exit(f"usage: free_ports.py {'|'.join(SERVICES)} …")
    try:
        problems = free(argv)
    except Unclear as e:
        sys.exit(f"✗ Cannot tell who uses the ports, nothing started ({e})")
    for p in problems:
        print(f"✗ {p}", file=sys.stderr)
    if problems:
        print("  Stop that program yourself, then start again.", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

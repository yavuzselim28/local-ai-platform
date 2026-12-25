"""Local session signals for Agent Arcade. Never open a transcript or return a command line."""
import contextlib
import json
import os
import subprocess
import time
from pathlib import Path

RECENT_S = 30
TOOLS = {"git", "ruff", "helm", "kubectl", "grype", "pytest", "docker"}


def processes(lines):
    """Keep process identity separate from arguments used for matching the platform CLI."""
    table, commands = {}, []
    for line in lines:
        fields = line.split(None, 3)
        if len(fields) == 4 and fields[0].isdigit() and fields[1].isdigit():
            pid, parent, name, command = fields
            table[int(pid)] = (int(parent), name.lower())
            commands.append(command)
    return table, commands


def tools(table, roots):
    """Only show known tool names, never their arguments or paths."""
    found = set()
    for parent, name in table.values():
        if name not in TOOLS:
            continue
        seen = set()
        while parent in table and parent not in seen:
            if parent in roots:
                found.add(name)
                break
            seen.add(parent)
            parent = table[parent][0]
    return sorted(found)


def claude_sessions(folder, table):
    statuses = {}
    for path in folder.glob("*.json"):
        if not path.stem.isdigit() or len(path.stem) > 10 or path.is_symlink():
            continue
        pid = int(path.stem)
        if table.get(pid, (0, ""))[1] != "claude":
            continue
        with contextlib.suppress(OSError, ValueError, AttributeError):
            data = json.loads(path.read_text())
            if data.get("pid") == pid and data.get("kind") == "interactive":
                status = data.get("status")
                statuses[pid] = status if status in ("busy", "idle", "waiting") else "open"
    return {"count": len(statuses), "busy": sum(s == "busy" for s in statuses.values()),
            "idle": sum(s == "idle" for s in statuses.values()), "waiting": sum(s == "waiting" for s in statuses.values()),
            "tools": tools(table, statuses)}


def codex_sessions(folder, table, files, now):
    # One daemon can hold multiple rollouts, and a file can have multiple descriptors.
    roots = {pid for pid, (_, name) in table.items() if name == "codex"}
    paths = set()
    pid = None
    for line in files:
        if line.startswith("p"):
            pid = int(line[1:]) if line[1:].isdigit() else None
        elif pid in roots and line.startswith("n/"):
            path = Path(line[1:])
            if path.is_relative_to(folder) and path.match("rollout-*.jsonl"):
                paths.add(path)
    ages = []
    for path in paths:
        with contextlib.suppress(OSError):
            ages.append(now - path.stat().st_mtime)
    return {"count": len(ages), "recent": sum(0 <= age < RECENT_S for age in ages), "tools": tools(table, roots)}


def observe():
    uid = str(os.getuid())
    signals = {}
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        rows = subprocess.check_output(["ps", "-ww", "-U", uid, "-o", "pid=,ppid=,ucomm=,command="],
                                       timeout=1, text=True, errors="replace")
        table, commands = processes(rows.splitlines())
        signals["claude"] = claude_sessions(Path.home() / ".claude/sessions", table)
        if any(name == "codex" for _, name in table.values()):
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                files = subprocess.check_output(["lsof", "-nP", "-a", "-u", uid, "-c", "/^codex$/", "-Fpn"],
                                                timeout=1, text=True, errors="replace", stderr=subprocess.DEVNULL)
                folder = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
                signals["codex"] = codex_sessions(folder, table, files.splitlines(), time.time())
        else:
            signals["codex"] = {"count": 0, "recent": 0, "tools": []}
        return signals, commands
    return signals, None

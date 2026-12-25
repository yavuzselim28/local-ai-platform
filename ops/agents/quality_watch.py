"""Live view of the reviews: follows progress.log, with a bar from how long each step took last time. Asks no model."""
from __future__ import annotations

import contextlib
import fcntl
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from i18n import tr  # noqa: E402
LINE = re.compile(r"(\d\d):(\d\d):(\d\d) (.*)")
# the log may still have entries in the other language
DONE = re.compile(r"(\w+) (?:reviews|prüft) .*: (?:done after|fertig nach) (\d+) s")
REVIEWERS = re.compile(r"(?:Reviewers|Prüfer): (.*)")
GUESS = {"Offline-tests": 60, "Codex": 20, "Claude": 30}      # seconds, until there is an earlier run
LOST_S = 1200        # longer than any step may take: the review was killed


def seconds(line):
    """(second of the day, text) of a line of progress.log, None for anything else."""
    m = LINE.match(line)
    return (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]), m[4]) if m else None


def step(text):
    return text.split()[0].replace("Tests", "tests")


def usual(lines):
    """{step: seconds it took last time}"""
    known, tests = {}, None
    for at, text in filter(None, map(seconds, lines)):
        if re.match("Offline-[Tt]ests (running|laufen)", text):
            tests = at
        elif re.match("Offline-[Tt]ests (passed|bestanden)", text) and tests is not None:
            known["Offline-tests"], tests = (at - tests) % 86400, None
        elif m := DONE.match(text):
            known[m[1]] = int(m[2])
        else:
            tests = None if text.startswith("──") else tests
    return known


def percent(lines, elapsed):
    """How far the running review is, estimated from earlier runs: a reviewer gets its part at once and reports nothing in between."""
    start = max((n for n, line in enumerate(lines) if " ── " in line), default=0)
    run = [text for _, text in filter(None, map(seconds, lines[start:]))]
    name = step(run[-1])
    parts = max((int(m[1]) for text in run if (m := re.search(r"(?:part|Teil) \d+ (?:of|von) (\d+)", text))), default=1)
    reviewers = next((m[1].split(", ") for text in run if (m := REVIEWERS.match(text))), ["Codex", "Claude"])
    plan = {"Offline-tests": 1, **dict.fromkeys(reviewers, parts)} if "Release" in run[0] else {name: parts}
    if name not in plan or name == "Qwen":              # the number of its parts can change on the way
        return None
    known = {**GUESS, **usual(lines)}
    if not plan.keys() <= known.keys():                 # a reviewer that has never run here: no estimate
        return None
    done = sum(known[step(text)] for text in run if step(text) in plan and re.search("passed|done after|already reviewed|bestanden|fertig nach|schon geprüft", text))
    return min(99, int(100 * (done + min(elapsed, known[name] * 0.95)) / max(1, sum(known[n] * k for n, k in plan.items()))))


def status(lines, now, age=0):
    """The line below the log. now: second of the day; age: seconds since the last entry, the log itself has no date."""
    last = next(filter(None, map(seconds, reversed(lines))), None)
    if not last or not last[1].endswith("…"):
        return tr("Waiting for the next review (Ctrl+C ends the view)")
    elapsed = int(now - last[0]) % 86400
    if max(elapsed, age) > LOST_S:
        return tr("No more messages, the review was probably ended")
    done = percent(lines, elapsed)
    if done is None:
        return f"{elapsed} s"
    return tr("[{value}{value2}] about {done} % · {last} for {elapsed} s", value='█' * (done // 5), value2='░' * (20 - done // 5), done=done, last=last[1].split()[0], elapsed=elapsed)


def watch(store):
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    path, shown = store / "progress.log", None
    with (store / "watch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(tr("The view is already open in another window."))
            return 0
        with contextlib.suppress(KeyboardInterrupt):
            while True:
                lines, age = [], 0
                with contextlib.suppress(OSError):
                    lines, age = path.read_text(errors="replace").splitlines(), time.time() - path.stat().st_mtime
                if shown is None:                       # start with the latest review
                    shown = max((n for n, line in enumerate(lines) if " ── " in line), default=len(lines))
                if len(lines) < shown:                  # the log was started anew
                    shown = 0
                for line in lines[shown:]:
                    print(f"\r\033[K{line}" + ("\a" if re.search(r"^\S+ (Done|Stopped|Fertig|Abgebrochen)", line) else ""))
                shown, t = len(lines), time.localtime()
                print(f"\r\033[K{status(lines, t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec, age)}", end="", flush=True)
                time.sleep(1)
        print()
    return 0


def open_window(store):
    """A Terminal window with watch(), unless one is open already or the review runs in a terminal anyway."""
    if sys.platform != "darwin" or sys.stderr.isatty():
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):          # only a display
        with (store / "watch.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        script = store / "watch.command"
        script.write_text(f"#!/bin/bash\nclear\nexec {shlex.quote(sys.executable)} {shlex.quote(str(ROOT / 'ops/agents/quality.py'))} --watch\n")
        script.chmod(0o700)
        subprocess.run(["open", "-a", "Terminal", str(script)], timeout=20, capture_output=True)


def announce(result):
    """Notification at the end of a release review."""
    with contextlib.suppress(Exception):                # only a display
        from lib import notify
        notify(tr("Release review finished"), {0: tr("Approved, nothing critical. It continues in the chat."),
                                           1: tr("Blocked, the reason is in the report.")}.get(result, tr("Stopped, not approved.")))

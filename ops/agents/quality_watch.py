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
LINE = re.compile(r"(\d\d):(\d\d):(\d\d) (.*)")
DONE = re.compile(r"(\w+) prüft .*: fertig nach (\d+) s")
GUESS = {"Offline-Tests": 60, "Codex": 20, "Claude": 30}      # seconds, until there is an earlier run
LOST_S = 1200        # longer than any step may take: the review was killed


def seconds(line):
    """(second of the day, text) of a line of progress.log, None for anything else."""
    m = LINE.match(line)
    return (int(m[1]) * 3600 + int(m[2]) * 60 + int(m[3]), m[4]) if m else None


def usual(lines):
    """{step: seconds it took last time}"""
    known, tests = {}, None
    for at, text in filter(None, map(seconds, lines)):
        if text.startswith("Offline-Tests laufen"):
            tests = at
        elif text.startswith("Offline-Tests bestanden") and tests is not None:
            known["Offline-Tests"], tests = (at - tests) % 86400, None
        elif m := DONE.match(text):
            known[m[1]] = int(m[2])
        else:
            tests = None if text.startswith("──") else tests
    return known


def percent(lines, elapsed):
    """How far the running review is, estimated from earlier runs: a reviewer gets its part at once and reports nothing in between."""
    start = max((n for n, line in enumerate(lines) if " ── " in line), default=0)
    run = [text for _, text in filter(None, map(seconds, lines[start:]))]
    name = run[-1].split()[0]
    parts = max((int(m[1]) for text in run if (m := re.search(r"Teil \d+ von (\d+)", text))), default=1)
    reviewers = next((text.removeprefix("Prüfer: ").split(", ") for text in run if text.startswith("Prüfer: ")), ["Codex", "Claude"])
    plan = {"Offline-Tests": 1, **dict.fromkeys(reviewers, parts)} if "Release" in run[0] else {name: parts}
    if name not in plan or name == "Qwen":              # the number of its parts can change on the way
        return None
    known = {**GUESS, **usual(lines)}
    done = sum(known[text.split()[0]] for text in run if text.split()[0] in plan and re.search("bestanden|fertig nach|schon geprüft", text))
    return min(99, int(100 * (done + min(elapsed, known[name] * 0.95)) / max(1, sum(known[n] * k for n, k in plan.items()))))


def status(lines, now, age=0):
    """The line below the log. now: second of the day; age: seconds since the last entry, the log itself has no date."""
    last = next(filter(None, map(seconds, reversed(lines))), None)
    if not last or not last[1].endswith("…"):
        return "Warte auf die nächste Prüfung (Strg+C beendet die Anzeige)"
    elapsed = int(now - last[0]) % 86400
    if max(elapsed, age) > LOST_S:
        return "Keine Meldung mehr, die Prüfung wurde vermutlich beendet"
    done = percent(lines, elapsed)
    if done is None:
        return f"{elapsed} s"
    return f"[{'█' * (done // 5)}{'░' * (20 - done // 5)}] ca. {done} % · {last[1].split()[0]} seit {elapsed} s"


def watch(store):
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    path, shown = store / "progress.log", None
    with (store / "watch.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Die Anzeige läuft schon in einem anderen Fenster.")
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
                    print(f"\r\033[K{line}" + ("\a" if re.search(r"^\S+ (Fertig|Abgebrochen)", line) else ""))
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
        notify("Release-Prüfung beendet", {0: "Freigegeben, nichts Kritisches. Es geht im Chat weiter.",
                                           1: "Gesperrt, der Grund steht im Bericht."}.get(result, "Abgebrochen, keine Freigabe."))

#!/usr/bin/env python3
"""Watches the daily runs themselves: a notification if one does not happen (or keeps crashing).

Runs every 30 minutes as its own small launchd job (local-ai-platform.ops-watch, installed by install-launchd.sh of the
checkout that manages the Mac). Standard library only and no imports from the agents: it must still work when they do not.

launchd does not tick while the Mac is off or asleep, so counting ticks measures the time a run could have happened:
an overdue run counts as missing after LATE_TICKS ticks (about 2 h awake), never because the Mac was off.

  python3 ops/watch.py          one check, as launchd does it
  python3 ops/watch.py --list   the daily runs found on this Mac
"""
from __future__ import annotations

import json
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

try:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
    from i18n import moment, tr
except Exception:       # a broken checkout is exactly what has to be reported: then in English
    def tr(text: str, **values) -> str:
        return text.format(**values) if values else text

    def moment(t: datetime) -> str:
        return f"{t:%Y-%m-%d %H:%M}"

AGENTS = Path.home() / "Library/LaunchAgents"
PATTERN = "local-ai-platform.ops-daily*.plist"
STATE = Path(__file__).resolve().parent / "state" / "watch.json"
LATE_TICKS = 4
LEAD = timedelta(hours=1)     # same as AUTO_LEAD in ops.py: a run shortly before the scheduled time counts for it


@dataclass
class Daily:
    name: str                 # environment, e.g. dev
    repo: Path
    slot: datetime            # most recent scheduled time
    last: datetime | None     # last completed run
    status: dict              # what that run recorded: version, level

    @property
    def overdue(self) -> bool:
        return self.last is None or self.last < self.slot - LEAD


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _daily(path: Path, now: datetime) -> Daily:
    plist = plistlib.loads(path.read_bytes())
    repo = Path(plist["WorkingDirectory"])
    at = plist["StartCalendarInterval"]
    slot = now.replace(hour=at["Hour"], minute=at["Minute"], second=0, microsecond=0)
    last = _json(repo / "ops/state/lastrun.json").get("daily")
    return Daily(name=_json(repo / "environment.json").get("name", "dev"), repo=repo,
                 slot=slot if slot <= now else slot - timedelta(days=1),
                 last=datetime.fromtimestamp(last) if last else None,
                 status=_json(repo / "ops/state/status.json"))


def dailies(now: datetime, folder: Path | None = None) -> tuple[list[Daily], dict[str, str]]:
    """(daily runs, {file name: reason} of the unusable ones): one broken file must not end the watch over the others."""
    found, broken = [], {}
    for path in sorted((folder or AGENTS).glob(PATTERN)):
        try:
            found.append(_daily(path, now))
        except Exception as e:   # broken XML, missing keys, impossible times … each raises something else
            broken[path.name] = f"{type(e).__name__}: {e}"[:120]
    return found, broken


def check(found: list[Daily], state: dict, broken: dict[str, str] | None = None, today: str = "") -> tuple[list[str], dict]:
    """(messages to send, new state). One message per missed scheduled time, so a lasting problem is repeated daily;
    a broken schedule file is reported once per day (`today`), right away: its run cannot be watched at all."""
    messages, new = [], {}
    for name, why in (broken or {}).items():
        if state.get(name, {}).get("told") != today:
            messages.append(tr("{name} is broken, run not watched ({why}) — create it again: ops/install-launchd.sh",
                               name=name, why=why))
        new[name] = {"told": today}
    for d in found:
        if not d.overdue:
            continue
        before = state.get(d.name, {})
        ticks, told = before.get("ticks", 0) + 1, before.get("told", "")
        slot = d.slot.isoformat(timespec="minutes")
        if ticks >= LATE_TICKS and told != slot:
            since = tr("since {last:%Y-%m-%d %H:%M}", last=d.last) if d.last else tr("never yet")
            messages.append(tr("{name}: {since} no complete run (was due {slot:%Y-%m-%d %H:%M})",
                               name=d.name, since=since, slot=d.slot))
            told = slot
        new[d.name] = {"ticks": ticks, "told": told}
    return messages, new


def notify(message: str) -> None:
    text = message.replace("\\", "\\\\").replace('"', '\\"')
    subprocess.run(["osascript", "-e", tr("display notification \"{text_}\" with title \"Ops: ⏰ run missed\" subtitle "
                                          "\"Details: ai ops status\"",
                                          text_=text)], timeout=10, check=True, capture_output=True)


def main(argv: list[str]) -> int:
    now = datetime.now()
    found, broken = dailies(now)
    if argv == ["--list"]:
        for d in found:
            print(f"{d.name}\t{d.repo}\t{d.last or '-'}\t{'overdue' if d.overdue else 'ok'}")
        for name, why in broken.items():
            print(f"{name}\t-\t-\tbroken: {why}")
        return 0
    messages, state = check(found, _json(STATE), broken, f"{now:%Y-%m-%d}")
    for m in messages:
        print(f"{moment(now)} {m}", flush=True)
        notify(m)             # an error here ends the run before the state is saved: the next tick tries again
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

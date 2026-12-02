#!/usr/bin/env python3
"""ai-help — Übersicht über alle Befehle (Aliase) des mac-setup.

  ai-help          alle Befehle mit Kurzbeschreibung, nach Bereichen
  ai-help NAME     ausführliche Hilfe eines Befehls (ruft "NAME --help" auf, startet nichts)

Quelle ist dotfiles/.zshrc: jede Zeile  alias name="befehl"   # Beschreibung
Neue Aliase dort mit Beschreibung eintragen, dann erscheinen sie hier automatisch.
"""
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOTFILE = REPO / "dotfiles/.zshrc"
LIVE = Path.home() / ".zshrc"
BOLD, DIM, RESET, CYAN, YELLOW = "\033[1m", "\033[2m", "\033[0m", "\033[36m", "\033[33m"
ALIAS = re.compile(r'^alias ([\w-]+)="((?:[^"\\]|\\.)*)"\s*(?:#\s*(.*))?$')
SECTION = re.compile(r"^# ── (.+?) ─")


def parse(path: Path) -> list[tuple[str, list[tuple[str, str, str]]]]:
    """[(Abschnitt, [(name, befehl, beschreibung)])] in Dateireihenfolge."""
    sections, current = [], None
    for line in path.read_text().splitlines():
        if m := SECTION.match(line):
            current = (m.group(1).strip(), [])
            sections.append(current)
        elif (m := ALIAS.match(line.strip())) and current is not None:
            current[1].append((m.group(1), m.group(2), (m.group(3) or "").strip()))
    return [s for s in sections if s[1]]


def live_aliases() -> set[str]:
    if not LIVE.exists():
        return set()
    return {m.group(1) for line in LIVE.read_text().splitlines() if (m := ALIAS.match(line.strip()))}


def overview() -> None:
    sections, live = parse(DOTFILE), live_aliases()
    width = max(len(n) for _, rows in sections for n, _, _ in rows)
    print(f"{BOLD}mac-setup — Befehle{RESET}  {DIM}(ai-help NAME für Details){RESET}")
    missing = []
    for title, rows in sections:
        print(f"\n{BOLD}{title}{RESET}")
        for name, _, desc in rows:
            mark = ""
            if name not in live:
                missing.append(name)
                mark = f"  {YELLOW}(fehlt in ~/.zshrc){RESET}"
            print(f"  {CYAN}{name:<{width}}{RESET}  {desc or DIM + '—' + RESET}{mark}")
    if missing:
        print(f"\n{YELLOW}Nicht in deiner ~/.zshrc:{RESET} {', '.join(missing)} — "
              f"Zeilen aus {DOTFILE.relative_to(REPO)} übernehmen, dann: source ~/.zshrc")


def details(name: str) -> int:
    rows = {n: (cmd, desc) for _, rs in parse(DOTFILE) for n, cmd, desc in rs}
    seen = []
    while name in rows and name not in seen:            # Alias auf Alias (agent-monitor → ops-status)
        seen.append(name)
        cmd, desc = rows[name]
        if cmd in rows:
            name = cmd
            continue
        print(f"{BOLD}{seen[0]}{RESET}" + (f" (= {name})" if len(seen) > 1 else "") + f" — {desc}\n"
              f"{DIM}→ {cmd}{RESET}\n", flush=True)
        argv = [os.path.expanduser(a) for a in shlex.split(cmd)] + ["--help"]
        return subprocess.run(argv).returncode
    sys.exit(f"Unbekannter Befehl: {name} — ai-help zeigt alle")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(__doc__.strip())
    elif len(sys.argv) > 1:
        sys.exit(details(sys.argv[1]))
    else:
        overview()

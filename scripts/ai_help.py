#!/usr/bin/env python3
"""ai-help — Übersicht über alle Befehle (Aliase) des mac-setup.

  ai-help          alle Befehle mit Beschreibung und den wichtigsten Aufrufen (Spickzettel)
  ai-help NAME     ausführliche Hilfe eines Befehls (ruft "NAME --help" auf, startet nichts)
  ai-help NAME UNTERBEFEHL   Hilfe zu einem Unterbefehl, z. B. ai-help ops rotate

Quelle ist dotfiles/.zshrc:
  alias name="befehl"   # Beschreibung
  #   aufruf            was er tut          ← beliebig viele Beispielzeilen direkt darunter
Neue Aliase dort eintragen, dann erscheinen sie hier automatisch.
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
EXAMPLE = re.compile(r"^#   (\S.*?)(?:\s{2,}(\S.*))?$")   # "#   call    description"


def parse(path: Path) -> list[tuple[str, list[tuple[str, str, str, list]]]]:
    """[(Abschnitt, [(name, befehl, beschreibung, [(aufruf, was)])])] in Dateireihenfolge."""
    sections, current, last = [], None, None
    for line in path.read_text().splitlines():
        if m := SECTION.match(line):
            current, last = (m.group(1).strip(), []), None
            sections.append(current)
        elif (m := ALIAS.match(line.strip())) and current is not None:
            last = (m.group(1), m.group(2), (m.group(3) or "").strip(), [])
            current[1].append(last)
        elif last and (m := EXAMPLE.match(line)):
            last[3].append((m.group(1).strip(), (m.group(2) or "").strip()))
        else:
            last = None                         # example lines only directly below the alias
    return [s for s in sections if s[1]]


def live_aliases() -> set[str]:
    if not LIVE.exists():
        return set()
    return {m.group(1) for line in LIVE.read_text().splitlines() if (m := ALIAS.match(line.strip()))}


def overview() -> None:
    sections, live = parse(DOTFILE), live_aliases()
    names = {n for _, rows in sections for n, *_ in rows}
    # plain second names (alias b="a") not as their own line but as "auch: b" next to a
    also: dict[str, list[str]] = {}
    for _, rows in sections:
        for n, cmd, *_ in rows:
            target = cmd.split()[0] if cmd.split() else ""
            if target in names and cmd.split() == [target]:
                also.setdefault(target, []).append(n)
    hidden = {n for ns in also.values() for n in ns}
    width = max(len(n) for _, rows in sections for n, *_ in rows if n not in hidden)
    ex_width = min(38, max([len(c) for _, rows in sections for *_, exs in rows for c, _ in exs] or [0]))
    print(f"{BOLD}mac-setup — Befehle{RESET}  {DIM}(ai-help NAME für alle Optionen eines Befehls){RESET}")
    missing = []
    for title, rows in sections:
        print(f"\n{BOLD}{title}{RESET}")
        for name, _, desc, examples in rows:
            if name not in live:
                missing.append(name)
            if name in hidden:
                continue
            mark = f"  {YELLOW}(fehlt in ~/.zshrc){RESET}" if name not in live else ""
            alt = f"  {DIM}(auch: {', '.join(also[name])}){RESET}" if name in also else ""
            print(f"  {CYAN}{name:<{width}}{RESET}  {desc or DIM + '—' + RESET}{alt}{mark}")
            for call, what in examples:
                print(f"      {call:<{ex_width}}  {DIM}{what}{RESET}")
    if missing:
        print(f"\n{YELLOW}Nicht in deiner ~/.zshrc:{RESET} {', '.join(missing)} — "
              f"Zeilen aus {DOTFILE.relative_to(REPO)} übernehmen, dann: source ~/.zshrc")


def details(name: str, sub: list[str] | None = None) -> int:
    rows = {n: (cmd, desc) for _, rs in parse(DOTFILE) for n, cmd, desc, _ in rs}
    if name not in rows:
        sys.exit(f"Unbekannter Befehl: {name} — ai-help zeigt alle")
    cmd, desc = rows[name]
    words, chain = shlex.split(cmd), [name]
    while words and words[0] in rows and words[0] not in chain:   # resolve alias to alias (ops-status → ops)
        chain.append(words[0])
        words = shlex.split(rows[words[0]][0]) + words[1:]
        if not desc or desc.startswith("="):
            desc = rows[chain[-1]][1]
    words += [w for w in (sub or []) if not w.startswith("-")]   # ai-help ops rotate → ops rotate --help
    print(f"{BOLD}{' '.join([name, *(sub or [])])}{RESET} — {desc}\n{DIM}→ {' '.join(words)}{RESET}\n", flush=True)
    return subprocess.run([os.path.expanduser(w) for w in words] + ["--help"]).returncode


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help"):
        print(__doc__.strip())
    elif len(sys.argv) > 1:
        sys.exit(details(sys.argv[1], sys.argv[2:]))
    else:
        overview()

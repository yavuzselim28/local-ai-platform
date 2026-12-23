#!/usr/bin/env python3
"""ai-help — Übersicht über alle Befehle des mac-setup.

  ai-help                      alle Befehle, eine Zeile pro Befehl, nach Aufgaben gruppiert
  ai-help BEFEHL               Beispiele und Erklärung zu einem Befehl (startet nichts)
  ai-help BEFEHL UNTERBEFEHL   Hilfe zu einem Unterbefehl, z. B. ai-help ops rotate

Quelle ist dotfiles/.zshrc:
  # ── Abschnitt ──
  alias name="befehl"   # Beschreibung
  #   aufruf            was er tut          ← beliebig viele Beispielzeilen direkt darunter
Neue Aliase dort eintragen, dann erscheinen sie hier automatisch.
"""
from __future__ import annotations

import difflib
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DOTFILE = REPO / "dotfiles/.zshrc"
LIVE = Path.home() / ".zshrc"
BOLD, DIM, RESET, CYAN, YELLOW = "\033[1m", "\033[2m", "\033[0m", "\033[36m", "\033[33m"
ALIAS = re.compile(r'^alias ([\w-]+)="((?:[^"\\]|\\.)*)"\s*(?:#\s*(.*))?$')
SECTION = re.compile(r"^# ── (.+?) ─")
EXAMPLE = re.compile(r"^#   (\S.*?)(?:\s{2,}(\S.*))?$")   # "#   call    description"
SELF = "ai-help"


@dataclass
class Command:
    name: str
    cmd: str
    desc: str
    section: str
    examples: list[tuple[str, str]] = field(default_factory=list)
    also: list[str] = field(default_factory=list)   # plain second names: alias b="a"

    @property
    def shortcut(self) -> bool:
        """alias ops-status="ops status"   # = ops status  → a shortcut, listed under its command"""
        return self.desc.startswith("=")

    @property
    def target(self) -> str:
        words = self.cmd.split()
        return words[0] if len(words) == 1 else ""


def parse(path: Path = DOTFILE) -> dict[str, Command]:
    """All aliases in file order; second names (alias b="a") are folded into a.also."""
    cmds: dict[str, Command] = {}
    section, last = "", None
    for line in path.read_text().splitlines():
        if m := SECTION.match(line):
            section, last = m.group(1).strip(), None
        elif (m := ALIAS.match(line.strip())) and section:
            last = Command(m.group(1), m.group(2), (m.group(3) or "").strip(), section)
            cmds[last.name] = last
        elif last and (m := EXAMPLE.match(line)):
            last.examples.append((m.group(1).strip(), (m.group(2) or "").strip()))
        else:
            last = None                         # example lines only directly below the alias
    for c in cmds.values():
        main = resolve(cmds, c.name)
        if main != c.name:
            cmds[main].also.append(c.name)
    for c in cmds.values():   # shortcuts (and their second names) show up under the command they call
        base = c.cmd.split()[0] if c.cmd.split() else ""
        if c.shortcut and resolve(cmds, c.name) == c.name and base in cmds:
            cmds[base].also.append(f"{', '.join([c.name, *c.also])} = {c.cmd}")
    return cmds


def resolve(cmds: dict[str, Command], name: str) -> str:
    """Follow plain second names to the real command (ai-monitor → ops-status → ops status is NOT plain)."""
    seen = [name]
    while (t := cmds[seen[-1]].target) in cmds and t not in seen:
        seen.append(t)
    return seen[-1]


def live_aliases() -> set[str]:
    if not LIVE.exists():
        return set()
    return {m.group(1) for line in LIVE.read_text().splitlines() if (m := ALIAS.match(line.strip()))}


def overview(cmds: dict[str, Command], live: set[str], color: bool = True) -> str:
    b, d, r, c, y = (BOLD, DIM, RESET, CYAN, YELLOW) if color else ("",) * 5
    shown = [x for x in cmds.values() if resolve(cmds, x.name) == x.name and not x.shortcut and x.name != SELF]
    width = max(len(x.name) for x in shown)
    out = [f"{b}mac-setup — Befehle{r}", f"Erklärung und Beispiele zu einem Befehl: {c}ai-help BEFEHL{r}"]
    section = None
    for x in shown:
        if x.section != section:
            section = x.section
            out += ["", f"{b}{section}{r}"]
        mark = f"  {y}(fehlt in ~/.zshrc){r}" if x.name not in live else ""
        out.append(f"  {c}{x.name:<{width}}{r}  {x.desc or d + '—' + r}{mark}")
    missing = [n for n in cmds if n not in live]
    if missing:
        out += ["", f"{y}Nicht in deiner ~/.zshrc:{r} {', '.join(missing)} — Zeilen aus "
                    f"{DOTFILE.relative_to(REPO)} übernehmen, dann: source ~/.zshrc"]
    return "\n".join(out)


def command_words(cmds: dict[str, Command], name: str) -> list[str]:
    """Full command line behind an alias, aliases of aliases expanded (ops-status → python3 …/ops.py status)."""
    words, seen = shlex.split(cmds[name].cmd), [name]
    while words and words[0] in cmds and words[0] not in seen:
        seen.append(words[0])
        words = shlex.split(cmds[words[0]].cmd) + words[1:]
    return [os.path.expanduser(w) for w in words]


def details(cmds: dict[str, Command], name: str, color: bool = True) -> tuple[str, list[str] | None]:
    """(text, native --help call or None). Curated examples first; the command's own --help only when there
    are none, else just pointed to — it is often long and technical."""
    b, d, r, c = (BOLD, DIM, RESET, CYAN) if color else ("",) * 4
    x = cmds[resolve(cmds, name)]
    out = [f"{b}{x.name}{r} — " + (f"Kurzform von: {x.cmd}" if x.shortcut else x.desc)]
    if x.examples:
        width = max(len(call) for call, _ in x.examples)
        out += ["", f"{b}Beispiele{r}"] + [f"  {c}{call:<{width}}{r}  {what}" for call, what in x.examples]
    if x.also:
        out += ["", f"{b}{'Gleichbedeutend' if x.shortcut else 'Kurzformen'}{r}"] + [f"  {a}" for a in x.also]
    native = command_words(cmds, x.name) + ["--help"]
    if not x.examples:
        return "\n".join(out + [""]), native
    out += ["", f"{d}Alle Optionen und technische Details: {x.name} --help{r}"]
    return "\n".join(out), None


def suggest(cmds: dict[str, Command], name: str) -> str:
    close = difflib.get_close_matches(name, cmds, n=1)
    return f"Unbekannter Befehl: {name}" + (f" — meintest du {close[0]}?" if close else "") + " · ai-help zeigt alle"


def main(argv: list[str]) -> int:
    if argv and argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    cmds = parse()
    if not argv:
        print(overview(cmds, live_aliases()))
        return 0
    name, sub = argv[0], [w for w in argv[1:] if not w.startswith("-")]
    if name not in cmds:
        print(suggest(cmds, name), file=sys.stderr)
        return 1
    if sub:   # ai-help ops rotate → the command's own help for that subcommand
        return subprocess.run(command_words(cmds, name) + sub + ["--help"]).returncode
    text, native = details(cmds, name)
    print(text, flush=True)
    return subprocess.run(native).returncode if native else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

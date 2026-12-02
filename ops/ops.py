#!/usr/bin/env python3
"""Ops-Koordinator: ruft die Agenten auf und lässt den Reporter zusammenfassen.

  python3 ops/ops.py status              # Überblick: Zeitpläne, letzte Läufe, neuester Bericht (Alias: ops-status)
  python3 ops/ops.py health              # Zustand + verfügbare Updates prüfen, Bericht + Benachrichtigung
  python3 ops/ops.py health --no-ai      # ohne KI-Zusammenfassung
  python3 ops/ops.py health --quiet      # ohne macOS-Benachrichtigung (nur Bericht)
  python3 ops/ops.py patch --daily       # Brew-Updates (ohne Docker Desktop), danach Health-Check
  python3 ops/ops.py patch --weekly      # zusätzlich Docker Desktop, Open WebUI, mlx-lm, K8s-Patches
  python3 ops/ops.py patch --weekly --dry-run   # nur anzeigen, was passieren würde
  … --auto                               # (launchd) nur laufen, wenn der letzte Lauf lange genug her ist

launchd startet die Läufe zum Termin UND bei jeder Anmeldung, jeweils mit --auto: so werden Läufe
nachgeholt, die verpasst wurden, weil der Mac ausgeschaltet war — ohne doppelt zu laufen.

Berichte: ops/reports/ (latest.md = neuester). Zustand: ops/state/. Beides nicht im Git.
Exit-Code: 0 ok/info, 1 Warnung, 2 Fehler.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import time                                    # noqa: E402
from lib import FAIL, LEVEL_ORDER, WARN, Lock, load_state, run, save_state  # noqa: E402
from agents.health import run_health          # noqa: E402
from agents.patch import PatchAgent           # noqa: E402
from agents.reporter import report            # noqa: E402
from agents.scout import run_scout            # noqa: E402


# --auto: Mindestabstand zum letzten Lauf. 12 h (statt 24) für täglich, damit ein spät nachgeholter Lauf
# den nächsten 9:30-Termin nicht verhindert und ein Nachholen um 9:00 den Termin um 9:30 überspringt.
AUTO_MIN_HOURS = {"daily": 12, "weekly": 5 * 24}


def hours_since_last_run(mode: str) -> float:
    last = load_state("lastrun").get(mode)
    return (time.time() - last) / 3600 if last else float("inf")


def wait_for_docker(seconds: int = 180) -> None:
    """Direkt nach der Anmeldung startet Docker Desktop noch — kurz warten statt "Docker läuft nicht" zu melden."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=10)[0] == 0:
            return
        time.sleep(10)


def main() -> int:
    p = argparse.ArgumentParser(prog="ops", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", choices=["status", "health", "patch"])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--daily", action="store_const", const="daily", dest="mode")
    mode.add_argument("--weekly", action="store_const", const="weekly", dest="mode")
    p.add_argument("--dry-run", action="store_true", help="nur anzeigen, was der Patch-Agent tun würde")
    p.add_argument("--no-ai", action="store_true", help="ohne KI-Zusammenfassung")
    p.add_argument("--quiet", action="store_true", help="ohne macOS-Benachrichtigung")
    p.add_argument("--no-updates", action="store_true", help="Update-Prüfung überspringen (schneller)")
    p.add_argument("--auto", action="store_true", help="nur laufen, wenn der letzte Lauf lange genug her ist (launchd)")
    a = p.parse_args()
    if a.command == "status":   # nur lesend, kein Lock
        from status import show
        show()
        return 0

    mode = a.mode or "daily"
    if a.auto and a.command == "patch":
        since = hours_since_last_run(mode)
        if since < AUTO_MIN_HOURS[mode]:
            print(f"{time.strftime('%d.%m. %H:%M')} {mode}: letzter Lauf vor {since:.1f} h — nichts nachzuholen")
            return 0
        wait_for_docker()

    with Lock():
        if a.command == "patch":
            results = [PatchAgent(a.mode or "daily", dry_run=a.dry_run).run(),
                       run_health(with_updates=True)]   # Zustand nach den Updates
            name = f"patch-{a.mode or 'daily'}" + ("-dryrun" if a.dry_run else "")
        else:
            results = [run_health(with_updates=not a.no_updates)]
            name = "health"
        updates = [u for r in results for u in r.updates]
        if updates:
            results.append(run_scout(updates, use_ai=not a.no_ai))
        path = report(results, use_ai=not a.no_ai, send_notification=not a.quiet, name=name)
        if a.command == "patch" and not a.dry_run:
            save_state("lastrun", {**load_state("lastrun"), mode: time.time()})

    level = max((r.level for r in results), key=LEVEL_ORDER.get)
    print(open(path).read())
    print(f"\nBericht: {path}")
    return 2 if level == FAIL else 1 if level == WARN else 0


if __name__ == "__main__":
    sys.exit(main())

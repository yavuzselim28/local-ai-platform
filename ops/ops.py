#!/usr/bin/env python3
"""Ops-Koordinator: ruft die Agenten auf und lässt den Reporter zusammenfassen.

  python3 ops/ops.py status              # Überblick: Zeitpläne, letzte Läufe, neuester Bericht (Alias: ops-status)
  python3 ops/ops.py health              # Zustand + verfügbare Updates prüfen, Bericht + Benachrichtigung
  python3 ops/ops.py health --no-ai      # ohne KI-Zusammenfassung
  python3 ops/ops.py health --quiet      # ohne macOS-Benachrichtigung (nur Bericht)
  python3 ops/ops.py patch --daily       # Brew-Updates (ohne Docker Desktop), danach Health-Check
  python3 ops/ops.py patch --weekly      # zusätzlich Docker Desktop, Open WebUI, mlx-lm, K8s-Patches
  python3 ops/ops.py patch --weekly --dry-run   # nur anzeigen, was passieren würde

Berichte: ops/reports/ (latest.md = neuester). Zustand: ops/state/. Beides nicht im Git.
Exit-Code: 0 ok/info, 1 Warnung, 2 Fehler.
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from lib import FAIL, LEVEL_ORDER, WARN, Lock  # noqa: E402
from agents.health import run_health          # noqa: E402
from agents.patch import PatchAgent           # noqa: E402
from agents.reporter import report            # noqa: E402
from agents.scout import run_scout            # noqa: E402


def main() -> int:
    p = argparse.ArgumentParser(description="Ops-Koordinator")
    p.add_argument("command", choices=["status", "health", "patch"])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--daily", action="store_const", const="daily", dest="mode")
    mode.add_argument("--weekly", action="store_const", const="weekly", dest="mode")
    p.add_argument("--dry-run", action="store_true", help="nur anzeigen, was der Patch-Agent tun würde")
    p.add_argument("--no-ai", action="store_true", help="ohne KI-Zusammenfassung")
    p.add_argument("--quiet", action="store_true", help="ohne macOS-Benachrichtigung")
    p.add_argument("--no-updates", action="store_true", help="Update-Prüfung überspringen (schneller)")
    a = p.parse_args()
    if a.command == "status":   # nur lesend, kein Lock
        from status import show
        show()
        return 0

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

    level = max((r.level for r in results), key=LEVEL_ORDER.get)
    print(open(path).read())
    print(f"\nBericht: {path}")
    return 2 if level == FAIL else 1 if level == WARN else 0


if __name__ == "__main__":
    sys.exit(main())

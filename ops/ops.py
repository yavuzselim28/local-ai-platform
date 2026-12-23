#!/usr/bin/env python3
"""Ops-Koordinator: ruft die Agenten auf und lässt den Reporter zusammenfassen.

  python3 ops/ops.py [status]            # Überblick: Zeitpläne, letzte Läufe, neuester Bericht (Alias: ops-status)
  python3 ops/ops.py report              # Bericht + was die Agenten seit deinem letzten Blick getan haben (ai-report)
  python3 ops/ops.py report --changes    # Änderungshistorie: was wurde wann warum aktualisiert (--days N)
  python3 ops/ops.py approve             # vorgemerkte Neben-/Hauptversionen ansehen und mit y/n freigeben (--yes: alle)
  python3 ops/ops.py health              # Zustand + verfügbare Updates prüfen, Bericht + Benachrichtigung
  python3 ops/ops.py health --no-ai      # ohne KI-Zusammenfassung
  python3 ops/ops.py health --quiet      # ohne macOS-Benachrichtigung (nur Bericht)
  python3 ops/ops.py patch               # alles aktualisieren: Brew (inkl. Docker Desktop), Open WebUI, ArgoCD,
                                         # ingress-nginx, mlx-lm, MemPalace — danach Health-Check
  python3 ops/ops.py patch --dry-run     # nur anzeigen, was passieren würde
  python3 ops/ops.py admin-key           # Open-WebUI-Admin-Schlüssel aus der Zwischenablage prüfen und hinterlegen
  python3 ops/ops.py rotate              # Gateway-Schlüssel sofort rotieren, ohne Ausfall (sonst alle 90 Tage im
                                         # Patch-Lauf; --dry-run prüft nur die Voraussetzungen)
  … --auto                               # (launchd) nur laufen, wenn seit dem letzten Termin noch keiner lief

launchd startet den Lauf täglich um 9:30 UND bei jeder Anmeldung, jeweils mit --auto: so werden Läufe
nachgeholt, die verpasst wurden, weil der Mac ausgeschaltet war — ohne doppelt zu laufen.

Berichte: ops/reports/ (latest.md = neuester). Zustand: ops/state/. Beides nicht im Git.
Exit-Code: 0 ok/info, 1 Warnung, 2 Fehler, 3 abgestürzt (Crash-Bericht in reports/).
"""
from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import time                                    # noqa: E402
import traceback                               # noqa: E402 — imported up front: a crash can come from a vanished stdlib
from datetime import datetime, timedelta       # noqa: E402
from lib import (FAIL, LEVEL_ORDER, REPORT_DIR, WARN, Lock, load_state, notify, pending_approvals,  # noqa: E402
                 run, save_state)
from agents.health import run_health          # noqa: E402
from agents.patch import PatchAgent           # noqa: E402
from agents.reporter import report            # noqa: E402
from agents.rotate import run_rotation        # noqa: E402
from agents.scout import run_scout            # noqa: E402


# --auto: a run is due if none happened since the most recent scheduled time (launchd plist). A run up to
# AUTO_LEAD before it counts as done (catch-up at login 9:00 → the 9:30 run is skipped). Unlike a minimum gap,
# a late catch-up (22:00) doesn't swallow the next morning's run.
AUTO_LEAD = timedelta(hours=1)


def is_due(cal: dict, last: float | None, now: datetime) -> tuple[bool, datetime]:
    """(due?, most recent scheduled time) for a launchd StartCalendarInterval and the last run (epoch)."""
    from status import prev_run
    slot = prev_run(cal, now)
    return (last is None or datetime.fromtimestamp(last) < slot - AUTO_LEAD), slot


def wait_for_docker(seconds: int = 180) -> None:
    """Right after login Docker Desktop is still starting — wait briefly instead of reporting "Docker not running"."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        if run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=10)[0] == 0:
            return
        time.sleep(10)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ops", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", nargs="?", default="status", choices=["status", "health", "patch", "approve", "report",
                                                                    "rotate", "admin-key"])
    p.add_argument("--daily", action="store_true", help=argparse.SUPPRESS)   # old flag, same as plain "patch"
    p.add_argument("--dry-run", action="store_true", help="nur anzeigen, was der Patch-Agent tun würde")
    p.add_argument("--no-ai", action="store_true", help="ohne KI-Zusammenfassung")
    p.add_argument("--quiet", action="store_true", help="ohne macOS-Benachrichtigung")
    p.add_argument("--no-updates", action="store_true", help="Update-Prüfung überspringen (schneller)")
    p.add_argument("--auto", action="store_true", help="nur laufen, wenn der letzte Lauf lange genug her ist (launchd)")
    p.add_argument("--yes", action="store_true", help="approve: alle vorgemerkten Updates ohne Rückfrage einspielen")
    p.add_argument("--changes", action="store_true", help="report: Änderungshistorie statt Bericht")
    p.add_argument("--days", type=int, default=30, help="report --changes: Zeitraum in Tagen (Standard 30)")
    return p


def main() -> int:
    a = build_parser().parse_args()
    if a.command == "status":   # read-only, no lock
        from status import show
        show()
        return 0
    if a.command == "report":
        from status import show_changes, show_report
        show_changes(a.days) if a.changes else show_report()
        return 0
    if a.command == "approve":
        return approve(a)
    if a.command == "admin-key":   # Open WebUI admin key for the rotation agent → keychain
        from agents.rotate import store_admin_key
        ok, msg = store_admin_key()
        print(("✅ " if ok else "❌ ") + msg)
        if ok:
            print("   Prüfen: ops rotate --dry-run · auch in Passwörter aktualisieren")
        return 0 if ok else 1

    mode = "daily"
    if a.auto and a.command == "patch":
        from status import schedule
        last = load_state("lastrun").get(mode)
        due, slot = is_due(schedule(mode), last, datetime.now())
        if not due:
            print(f"{time.strftime('%d.%m. %H:%M')} {mode}: Termin {slot:%d.%m. %H:%M} schon erledigt "
                  f"(letzter Lauf {datetime.fromtimestamp(last):%d.%m. %H:%M}) — nichts nachzuholen")
            return 0
        wait_for_docker()

    with Lock():
        if a.command == "patch":
            results = [PatchAgent(mode, dry_run=a.dry_run).run(),
                       run_health(with_updates=True)]   # state after the updates
            name = "patch" + ("-dryrun" if a.dry_run else "")
        elif a.command == "rotate":
            results = [run_rotation(force=True, dry_run=a.dry_run)]
            name = "rotate" + ("-dryrun" if a.dry_run else "")
        else:
            results = [run_health(with_updates=not a.no_updates)]
            name = "health"
        updates = [u for r in results for u in r.updates]
        if updates and a.command != "rotate":
            results.append(run_scout(updates, use_ai=not a.no_ai))
        path = report(results, use_ai=not a.no_ai, send_notification=not a.quiet, name=name)
        if a.command == "patch" and not a.dry_run:
            save_state("lastrun", {**load_state("lastrun"), mode: time.time()})

    level = max((r.level for r in results), key=LEVEL_ORDER.get)
    print(open(path).read())
    print(f"\nBericht: {path}")
    return 2 if level == FAIL else 1 if level == WARN else 0


def approve(a) -> int:
    """Human in the loop: show queued minor/major versions and apply them with y/n."""
    pending = pending_approvals()
    if not pending:
        print("Keine Updates warten auf Freigabe. ✅")
        return 0
    interactive = sys.stdin.isatty() and not a.yes
    agent = PatchAgent("freigabe", dry_run=a.dry_run)
    chosen = []
    for name, item in pending.items():
        ass = item.get("assessment") or {}
        flags = " · ".join(x for x, on in (("🔒 Sicherheitsupdate", ass.get("security")),
                                            ("⚠️ Breaking Changes", ass.get("breaking"))) if on)
        print(f"\n\033[1m{name}: {item['current']} → {item['target']}\033[0m "
              f"({'Hauptversion' if item.get('kind') == 'major' else 'Nebenversion'}, vorgemerkt seit "
              f"{item.get('since', '?')[:16].replace('T', ' ')})")
        print(f"  Warum nicht automatisch: {item.get('reason', '?')}")
        if item.get("summary") and item["summary"] not in item.get("reason", ""):
            print(f"  Scout ({ass.get('source', '?')}): {item['summary']}")
        if flags:
            print(f"  {flags}")
        print("  Sicherheitsnetz: bei Fehler automatischer Rollback auf die alte Version.")
        if a.yes:
            chosen.append(name)
        elif interactive:
            if input("  Einspielen? [y/N] ").strip().lower() in ("y", "j", "ja", "yes"):
                chosen.append(name)
            else:
                print("  → bleibt vorgemerkt")
    if not chosen:
        if not interactive and not a.yes:
            print("\nFreigeben: ops approve (im Terminal) oder ops approve --yes")
        return 0
    with Lock():
        for name in chosen:
            print(f"\n{name}: wird eingespielt …", flush=True)
            agent.approve(name)
        results = [agent.r]
        if not a.dry_run:
            results.append(run_health(with_updates=False))
        path = report(results, use_ai=not a.no_ai, send_notification=False, name="freigabe")
    for c in agent.r.checks:
        print(f"  {c.name}: {c.message}")
    print(f"\nBericht: {path}")
    level = max((r.level for r in results), key=LEVEL_ORDER.get)
    return 2 if level == FAIL else 1 if level == WARN else 0


EXIT_CRASH = 3


def crash_report(argv: list[str]) -> str:
    """Write a report even on a crash — otherwise latest.md silently shows the old state."""
    stamp = time.strftime("%Y-%m-%d_%H%M")
    md = (f"# Ops-Bericht {time.strftime('%d.%m.%Y %H:%M')} — 💥 ABGESTÜRZT\n\n"
          f"Befehl: `ops {' '.join(argv)}`\n\n"
          "Der Lauf ist abgebrochen, bevor ein normaler Bericht entstehen konnte.\n\n"
          f"```\n{traceback.format_exc()}```\n")
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / f"{stamp}-crash.md"
    path.write_text(md)
    (REPORT_DIR / "latest.md").write_text(md)
    return str(path)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        try:
            path = crash_report(sys.argv[1:])
            print(f"\nCrash-Bericht: {path}")
            if "--quiet" not in sys.argv:
                notify("Ops-Team", "Lauf abgestürzt — siehe ops status", "💥 Absturz")
        except Exception:  # noqa: BLE001 — the crash report itself must not crash again
            traceback.print_exc()
        sys.exit(EXIT_CRASH)

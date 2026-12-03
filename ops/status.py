"""ops-status: Überblick über das Ops-Team — Zeitpläne, letzte Läufe, neuester Bericht, Commits, Backups. Nur lesend."""
from __future__ import annotations

import plistlib
import re
from datetime import datetime, timedelta
from pathlib import Path

from lib import ICON, OPS_DIR, REPO_DIR, REPORT_DIR, run

B, D, R = "\033[1m", "\033[2m", "\033[0m"
LEVEL_OF_EXIT = {"0": "✅ ok", "1": "⚠️ Warnung", "2": "❌ Fehler", "3": "💥 abgestürzt"}
WEEKDAYS = ["Sonntag", "Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag"]


def next_run(cal: dict, now: datetime) -> datetime:
    """Nächster Zeitpunkt für ein launchd-StartCalendarInterval (Hour/Minute, optional Weekday 0=Sonntag)."""
    t = now.replace(hour=cal.get("Hour", 0), minute=cal.get("Minute", 0), second=0, microsecond=0)
    for _ in range(8):
        weekday_ok = "Weekday" not in cal or (t.weekday() + 1) % 7 == cal["Weekday"] % 7
        if weekday_ok and t > now:
            return t
        t += timedelta(days=1)
    return t


def job_info(kind: str) -> str:
    label = f"com.yavuz.ops-{kind}"
    rc, out = run(["launchctl", "print", f"gui/{__import__('os').getuid()}/{label}"], timeout=10)
    if rc != 0:
        return f"  {kind:7} {B}nicht installiert{R} (ops/install-launchd.sh)"
    running = "state = running" in out
    runs = re.search(r"\bruns = (\d+)", out)
    code = re.search(r"last exit code = (\S+)", out)
    cal = plistlib.loads((OPS_DIR / "launchd" / f"{label}.plist").read_bytes()).get("StartCalendarInterval", {})
    nxt = next_run(cal, datetime.now())
    when = f"{WEEKDAYS[(nxt.weekday() + 1) % 7]} {nxt:%d.%m. %H:%M}"
    last = "läuft gerade 🔄" if running else LEVEL_OF_EXIT.get(code.group(1) if code else "", "noch nie gelaufen")
    return (f"  {kind:7} letzter Lauf: {last:18} Läufe: {runs.group(1) if runs else 0:>3}   nächster: {when} "
            f"{D}(oder bei Anmeldung, falls verpasst){R}")


def latest_report() -> list[str]:
    path = REPORT_DIR / "latest.md"
    if not path.exists():
        return ["  noch kein Bericht"]
    text = path.read_text()
    lines = [f"  {text.splitlines()[0].lstrip('# ')}"]
    crash = re.search(r"```\n(.*?)```", text, re.S) if "ABGESTÜRZT" in lines[0] else None
    if crash:   # letzte Zeile des Tracebacks = die eigentliche Fehlermeldung
        lines.append(f"  {B}Fehler:{R} {crash.group(1).strip().splitlines()[-1][:200]}")
    m = re.search(r"## Zusammenfassung\n\n(.*?)\n\n", text, re.S)
    if m:
        lines += ["  " + l.strip() for l in m.group(1).splitlines() if l.strip()]
    actions = re.findall(r"^- (.+)$", text, re.M)
    if actions:
        lines.append(f"  {B}Aktionen:{R}")
        lines += [f"    • {a}" for a in actions]
    issues = [l for l in text.splitlines() if l.startswith(("| ⚠️", "| ❌"))]
    if issues:
        lines.append(f"  {B}Auffällig:{R}")
        for l in issues:
            cells = [c.strip() for c in l.strip("|").split("|")]
            lines.append(f"    {cells[0]} {cells[2]}: {cells[3][:150]}")
    updates = re.search(r"## Verfügbare Updates\n\n\|.*?\n\|.*?\n(.*?)(?:\n\n|$)", text, re.S)
    if updates:
        lines.append(f"  {B}Verfügbare Updates:{R}")
        for l in updates.group(1).splitlines():
            c = [x.strip() for x in l.strip("|").split("|")]
            if len(c) >= 4:
                lines.append(f"    {c[0]}: {c[1]} → {c[2]} ({c[3]})")
    return lines


def show() -> None:
    print(f"{B}🛠  Ops-Team{R}\n")
    print(f"{B}Zeitpläne{R}")
    for kind in ("daily", "weekly"):
        print(job_info(kind))
    print(f"\n{B}Neuester Bericht{R} {D}({REPORT_DIR / 'latest.md'}){R}")
    print("\n".join(latest_report()))
    reports = sorted((p for p in REPORT_DIR.glob("20*.md")), reverse=True)[:5]
    if reports:
        print(f"\n{B}Letzte Läufe{R}")
        for p in reports:
            head = p.read_text().splitlines()[0]
            lvl = "💥" if "ABGESTÜRZT" in head else next((icon for icon in ICON.values() if icon in head), "")
            print(f"  {lvl} {p.stem}")
    rc, commits = run(["git", "log", "--oneline", "-3", "--fixed-strings", "--grep=(Ops-Agent)"], cwd=REPO_DIR)
    print(f"\n{B}Commits der Agenten{R}")
    print("\n".join(f"  {c}" for c in commits.splitlines()) if commits.strip() else "  noch keine")
    backups = sorted((Path.home() / "Backups").glob("webui-*.db"))
    if backups:
        print(f"\n{B}Open-WebUI-Backups{R}: {len(backups)}, neuestes {backups[-1].name}")
    print(f"\n{D}Bericht lesen: cat $HOME/mac-setup/ops/reports/latest.md · Live-Log: tail -f "
          f"$HOME/Library/Logs/ops-daily.log · Sofort laufen lassen: launchctl kickstart gui/$(id -u)/com.yavuz.ops-daily{R}")

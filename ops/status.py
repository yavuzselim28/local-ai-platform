"""ops-status / ai-report: overview of the ops team, reports and change history. Read-only (except for the
"last viewed" timestamp for ai-report)."""
from __future__ import annotations

import plistlib
import re
from datetime import datetime, timedelta

import watch
from lib import BACKUP_DIR, ENVIRONMENT, ICON, OPS_DIR, REPO_DIR, REPORT_DIR, load_changes, load_state, pending_approvals, run, save_state

B, D, R = "\033[1m", "\033[2m", "\033[0m"
LEVEL_OF_EXIT = {"0": "✅ ok", "1": "⚠️ Warnung", "2": "❌ Fehler", "3": "💥 abgestürzt"}
WEEKDAYS = ["Sonntag", "Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Samstag"]


def next_run(cal: dict, now: datetime) -> datetime:
    """Next time for a launchd StartCalendarInterval (Hour/Minute, optional Weekday 0=Sunday)."""
    t = now.replace(hour=cal.get("Hour", 0), minute=cal.get("Minute", 0), second=0, microsecond=0)
    for _ in range(8):
        weekday_ok = "Weekday" not in cal or (t.weekday() + 1) % 7 == cal["Weekday"] % 7
        if weekday_ok and t > now:
            return t
        t += timedelta(days=1)
    return t


def prev_run(cal: dict, now: datetime) -> datetime:
    """Most recent scheduled time at or before `now` (counterpart of next_run)."""
    t = now.replace(hour=cal.get("Hour", 0), minute=cal.get("Minute", 0), second=0, microsecond=0)
    for _ in range(8):
        weekday_ok = "Weekday" not in cal or (t.weekday() + 1) % 7 == cal["Weekday"] % 7
        if weekday_ok and t <= now:
            return t
        t -= timedelta(days=1)
    return t


def schedule(kind: str) -> dict:
    """StartCalendarInterval of the launchd job ops-<kind>."""
    plist = OPS_DIR / "launchd" / f"ops-{kind}.plist.tmpl"
    cal = plistlib.loads(plist.read_bytes()).get("StartCalendarInterval", {})
    if kind == "daily":   # install-launchd.sh puts the time of this environment into the plist
        hour, minute = ENVIRONMENT.daily_time.split(":")
        cal = {**cal, "Hour": int(hour), "Minute": int(minute)}
    return cal


def job_info(kind: str) -> str:
    label = f"local-ai-platform.{ENVIRONMENT.daily_job if kind == 'daily' else 'ops-' + kind}"
    rc, out = run(["launchctl", "print", f"gui/{__import__('os').getuid()}/{label}"], timeout=10)
    if rc != 0:
        return f"  {kind:7} {B}nicht installiert{R} (ops/install-launchd.sh)"
    running = "state = running" in out
    runs = re.search(r"\bruns = (\d+)", out)
    code = re.search(r"last exit code = (\S+)", out)
    nxt = next_run(schedule(kind), datetime.now())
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
    if crash:   # last line of the traceback = the actual error message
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


def environments(now: datetime) -> list[str]:
    """One line per daily run installed on this Mac, whichever checkout it belongs to."""
    found, broken = watch.dailies(now)
    lines = [f"  ❌ {name}: defekt, Lauf nicht überwacht ({why}) — ops/install-launchd.sh" for name, why in broken.items()]
    for d in found:
        icon = "⏰" if d.overdue else ICON.get(d.status.get("level", ""), "•")
        last = f"{d.last:%d.%m. %H:%M}" if d.last else "noch nie"
        lines.append(f"  {icon} {d.name:7} {d.status.get('version', ''):22} letzter Lauf: {last}"
                     + (f"  {B}überfällig seit {d.slot:%d.%m. %H:%M}{R}" if d.overdue else ""))
    return lines


def show() -> None:
    print(f"{B}🛠  Ops-Team{R}\n")
    print(f"{B}Zeitpläne{R}")
    print(job_info("daily"))
    envs = environments(datetime.now())
    if envs:
        print(f"\n{B}Umgebungen auf diesem Mac{R}")
        print("\n".join(envs))
    print(f"\n{B}Neuester Bericht{R} {D}({REPORT_DIR / 'latest.md'}){R}")
    print("\n".join(latest_report()))
    reports = sorted((p for p in REPORT_DIR.glob("20*.md")), reverse=True)[:5]
    if reports:
        print(f"\n{B}Letzte Läufe{R}")
        for p in reports:
            head = p.read_text().splitlines()[0]
            lvl = "💥" if "ABGESTÜRZT" in head else next((icon for icon in ICON.values() if icon in head), "")
            print(f"  {lvl} {p.stem}")
    print_pending()
    rc, commits = run(["git", "log", "--oneline", "-3", "--fixed-strings", "--grep=(Ops-Agent)"], cwd=REPO_DIR)
    print(f"\n{B}Commits der Agenten{R}")
    print("\n".join(f"  {c}" for c in commits.splitlines()) if commits.strip() else "  noch keine")
    backups = sorted(BACKUP_DIR.glob("webui-*.db"))
    if backups:
        print(f"\n{B}Open-WebUI-Backups{R}: {len(backups)}, neuestes {backups[-1].name}")
    print(f"\n{D}Bericht lesen: ai-report · Änderungen: ai-report --changes · Live-Log: tail -f "
          f"$HOME/Library/Logs/{ENVIRONMENT.daily_job}.log · Sofort laufen lassen: launchctl kickstart "
          f"gui/$(id -u)/local-ai-platform.{ENVIRONMENT.daily_job}{R}")


# ── Approvals and change history (ai-report) ───────────────
RESULT_ICON = {"ok": "✅", "zurückgerollt": "↩️", "fehlgeschlagen": "❌"}
TRIGGER_LABEL = {"auto": "automatisch", "freigegeben": "von dir freigegeben"}


def print_pending() -> None:
    pending = pending_approvals()
    if not pending:
        return
    print(f"\n{B}⏳ Wartet auf deine Freigabe{R}  {D}(ops approve){R}")
    for name, item in pending.items():
        print(f"  {name}: {item['current']} → {item['target']} — {item.get('reason', '')[:140]}")


def change_line(e: dict) -> str:
    when = e["time"][:16].replace("T", " ")
    ver = f"{e['from']} → {e['to']}" if e.get("from") else e.get("to", "")
    line = (f"  {RESULT_ICON.get(e['result'], '•')} {when}  {e['component']}: {ver}  "
            f"{D}({TRIGGER_LABEL.get(e['trigger'], e['trigger'])}){R}")
    a = e.get("assessment") or {}
    if a.get("summary"):
        line += f"\n      {D}Scout: {a['summary'][:160]}{R}"
    if e["result"] != "ok" and e.get("detail"):
        line += f"\n      {D}{e['detail'][:160]}{R}"
    return line


def show_report() -> None:
    """ai-report: first what happened since the last look, then the latest report."""
    seen = load_state("seen").get("report", "")
    changes = load_changes(since=seen)
    since = f"seit {seen[:16].replace('T', ' ')}" if seen else "bisher"
    print(f"{B}🛠  Was die Agenten {since} getan haben{R}")
    print("\n".join(change_line(e) for e in changes) if changes else "  nichts geändert")
    print_pending()
    path = REPORT_DIR / "latest.md"
    print(f"\n{D}{'─' * 70}{R}")
    print(path.read_text() if path.exists() else "noch kein Bericht")
    print(f"{D}Ältere Berichte: ls {REPORT_DIR} · Änderungshistorie: ai-report --changes{R}")
    save_state("seen", {**load_state("seen"), "report": datetime.now().isoformat(timespec="seconds")})


def show_changes(days: int = 30) -> None:
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    changes = load_changes(since=since)
    print(f"{B}🛠  Änderungen der letzten {days} Tage{R}  {D}(ops/state/changes.jsonl){R}")
    print("\n".join(change_line(e) for e in reversed(changes)) if changes else "  keine")
    print_pending()

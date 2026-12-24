"""ai ops status / ai ops report: overview of the ops team, reports and change history. Read-only (except for the
"last viewed" timestamp for ai ops report)."""
from __future__ import annotations

import plistlib
import re
from datetime import datetime, timedelta

import watch
from lib import BACKUP_DIR, ENVIRONMENT, ICON, OPS_DIR, REPO_DIR, REPORT_DIR, load_changes, load_state, pending_approvals, run, save_state
from i18n import tr  # noqa: E402

CRASHED = re.compile("CRASHED|ABGESTÜRZT")       # reports are kept, so there are some in either language
B, D, R = "\033[1m", "\033[2m", "\033[0m"
LEVEL_OF_EXIT = {"0": "✅ ok", "1": tr("⚠️ warning"), "2": tr("❌ error"), "3": tr("💥 crashed")}
WEEKDAYS = [tr("Sunday"), tr("Monday"), tr("Tuesday"), tr("Wednesday"), tr("Thursday"), tr("Friday"), tr("Saturday")]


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
        return tr("  {kind:7} {b}not installed{r} (ops/install-launchd.sh)", kind=kind, b=B, r=R)
    running = "state = running" in out
    runs = re.search(r"\bruns = (\d+)", out)
    code = re.search(r"last exit code = (\S+)", out)
    nxt = next_run(schedule(kind), datetime.now())
    when = f"{WEEKDAYS[(nxt.weekday() + 1) % 7]} {nxt:%d.%m. %H:%M}"
    last = tr("running now 🔄") if running else LEVEL_OF_EXIT.get(code.group(1) if code else "", tr("never ran"))
    return (tr("  {kind:7} last run: {last:18} runs: {runs:>3}   next: {when} {d}(or at login, if missed){r}",
               kind=kind, last=last, runs=runs.group(1) if runs else 0, when=when, d=D, r=R))


def latest_report() -> list[str]:
    path = REPORT_DIR / "latest.md"
    if not path.exists():
        return [tr("  no report yet")]
    text = path.read_text()
    lines = [f"  {text.splitlines()[0].lstrip('# ')}"]
    crash = re.search(r"```\n(.*?)```", text, re.S) if CRASHED.search(lines[0]) else None
    if crash:   # last line of the traceback = the actual error message
        lines.append(tr("  {b}Error:{r} {crash}", b=B, r=R, crash=crash.group(1).strip().splitlines()[-1][:200]))
    m = re.search(r"## (?:Summary|Zusammenfassung)\n\n(.*?)\n\n", text, re.S)
    if m:
        lines += ["  " + l.strip() for l in m.group(1).splitlines() if l.strip()]
    actions = re.findall(r"^- (.+)$", text, re.M)
    if actions:
        lines.append(tr("  {b}Actions:{r}", b=B, r=R))
        lines += [f"    • {a}" for a in actions]
    issues = [l for l in text.splitlines() if l.startswith(("| ⚠️", "| ❌"))]
    if issues:
        lines.append(tr("  {b}Needs attention:{r}", b=B, r=R))
        for l in issues:
            cells = [c.strip() for c in l.strip("|").split("|")]
            lines.append(f"    {cells[0]} {cells[2]}: {cells[3][:150]}")
    updates = re.search(r"## (?:Available updates|Verfügbare Updates)\n\n\|.*?\n\|.*?\n(.*?)(?:\n\n|$)", text, re.S)
    if updates:
        lines.append(tr("  {b}Available updates:{r}", b=B, r=R))
        for l in updates.group(1).splitlines():
            c = [x.strip() for x in l.strip("|").split("|")]
            if len(c) >= 4:
                lines.append(f"    {c[0]}: {c[1]} → {c[2]} ({c[3]})")
    return lines


def environments(now: datetime) -> list[str]:
    """One line per daily run installed on this Mac, whichever checkout it belongs to."""
    found, broken = watch.dailies(now)
    lines = [tr("  ❌ {name}: broken, run not watched ({why}) — ops/install-launchd.sh", name=name, why=why) for name, why in broken.items()]
    for d in found:
        icon = "⏰" if d.overdue else ICON.get(d.status.get("level", ""), "•")
        last = f"{d.last:%d.%m. %H:%M}" if d.last else tr("never")
        lines.append(tr("  {icon} {name:7} {version:22} last run: {last}", icon=icon, name=d.name, version=d.status.get('version', ''), last=last)
                     + (tr("  {b}overdue since {slot:%Y-%m-%d %H:%M}{r}", b=B, slot=d.slot, r=R) if d.overdue else ""))
    return lines


def show() -> None:
    print(tr("{b}🛠  Ops team{r}\n", b=B, r=R))
    print(tr("{b}Schedules{r}", b=B, r=R))
    print(job_info("daily"))
    envs = environments(datetime.now())
    if envs:
        print(tr("\n{b}Environments on this Mac{r}", b=B, r=R))
        print("\n".join(envs))
    print(tr("\n{b}Latest report{r} {d}({report_dir}){r}", b=B, r=R, d=D, report_dir=REPORT_DIR / 'latest.md'))
    print("\n".join(latest_report()))
    reports = sorted((p for p in REPORT_DIR.glob("20*.md")), reverse=True)[:5]
    if reports:
        print(tr("\n{b}Latest runs{r}", b=B, r=R))
        for p in reports:
            head = p.read_text().splitlines()[0]
            lvl = "💥" if CRASHED.search(head) else next((icon for icon in ICON.values() if icon in head), "")
            print(f"  {lvl} {p.stem}")
    print_pending()
    rc, commits = run(["git", "log", "--oneline", "-3", "--fixed-strings", "--grep=(Ops-Agent)"], cwd=REPO_DIR)
    print(tr("\n{b}Commits of the agents{r}", b=B, r=R))
    print("\n".join(f"  {c}" for c in commits.splitlines()) if commits.strip() else tr("  none yet"))
    backups = sorted(BACKUP_DIR.glob("webui-*.db"))
    if backups:
        print(tr("\n{b}Open WebUI backups{r}: {count}, latest {name}", b=B, r=R, count=len(backups), name=backups[-1].name))
    print(tr("\n{d}Read the report: ai ops report · Changes: ai ops report --changes · Live log: tail -f "
             "$HOME/Library/Logs/{daily_job}.log · Run now: launchctl kickstart gui/$(id "
             "-u)/local-ai-platform.{daily_job}{r}",
             d=D, daily_job=ENVIRONMENT.daily_job, r=R))


# ── Approvals and change history (ai ops report) ───────────────
# with the German values that entries until 2026-12-25 have
RESULT_ICON = {"ok": "✅", "rolled back": "↩️", "failed": "❌", "zurückgerollt": "↩️", "fehlgeschlagen": "❌"}
TRIGGER_LABEL = {"auto": tr("automatically"), "manual": tr("by hand"), "approved": tr("approved by you"),
                 "manuell": tr("by hand"), "freigegeben": tr("approved by you")}


def print_pending() -> None:
    pending = pending_approvals()
    if not pending:
        return
    print(tr("\n{b}⏳ Waiting for your approval{r}  {d}(ai ops approve){r}", b=B, r=R, d=D))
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
    """ai ops report: first what happened since the last look, then the latest report."""
    seen = load_state("seen").get("report", "")
    changes = load_changes(since=seen)
    since = tr("since {seen}", seen=seen[:16].replace('T', ' ')) if seen else tr("so far")
    print(tr("{b}🛠  What the agents did {since}{r}", b=B, since=since, r=R))
    print("\n".join(change_line(e) for e in changes) if changes else tr("  nothing changed"))
    print_pending()
    path = REPORT_DIR / "latest.md"
    print(f"\n{D}{'─' * 70}{R}")
    print(path.read_text() if path.exists() else tr("no report yet"))
    print(tr("{d}Older reports: ls {report_dir} · Change history: ai ops report --changes{r}",
             d=D, report_dir=REPORT_DIR, r=R))
    save_state("seen", {**load_state("seen"), "report": datetime.now().isoformat(timespec="seconds")})


def show_changes(days: int = 30) -> None:
    since = (datetime.now() - timedelta(days=days)).isoformat(timespec="seconds")
    changes = load_changes(since=since)
    print(tr("{b}🛠  Changes of the last {days} days{r}  {d}(ops/state/changes.jsonl){r}", b=B, days=days, r=R, d=D))
    print("\n".join(change_line(e) for e in reversed(changes)) if changes else tr("  none"))
    print_pending()

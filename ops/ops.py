#!/usr/bin/env python3
"""Ops coordinator: calls the agents and lets the reporter sum up.

  python3 ops/ops.py [status]            # overview: schedules, last runs, latest report (alias: ops-status)
  python3 ops/ops.py report              # report + what the agents did since you last looked (ai ops report)
  python3 ops/ops.py report --changes    # change history: what was updated when and why (--days N)
  python3 ops/ops.py approve             # look at queued minor/major versions and approve them with y/n (--yes: all)
  python3 ops/ops.py health              # check state + available updates, report + notification
  python3 ops/ops.py health --no-ai      # without the AI summary
  python3 ops/ops.py health --quiet      # without a macOS notification (report only)
  python3 ops/ops.py patch               # update everything: Brew (incl. Docker Desktop), Open WebUI, ArgoCD,
                                         # Envoy Gateway, mlx-lm, MemPalace — then a health check
  python3 ops/ops.py patch --dry-run     # only show what would happen
  python3 ops/ops.py recovery            # start Open WebUI and MemPalace with copies of their newest backups
  python3 ops/ops.py scan                # known vulnerabilities in images and AI programs (grype)
  python3 ops/ops.py admin-key           # check the Open WebUI admin key on the clipboard and store it
  python3 ops/ops.py rotate              # rotate the gateway key now, without downtime (otherwise every 90 days in the
                                         # patch run; --dry-run only checks the requirements)
  … --auto                               # (launchd) only run if there was no run since the last scheduled time

launchd starts the run daily (dev 9:30, other clusters 10:30) AND at every login, always with --auto: this catches up runs
that were missed because the Mac was off — without running twice.

Reports: ops/reports/ (latest.md = latest). State: ops/state/. Neither is in git.
Exit code: 0 ok/info, 1 warning, 2 error, 3 crashed (crash report in reports/).
"""
from __future__ import annotations

import argparse
import contextlib
import importlib
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import time                                    # noqa: E402
import traceback                               # noqa: E402 — imported up front: a crash can come from a vanished stdlib
from datetime import datetime, timedelta       # noqa: E402
from lib import (ENVIRONMENT, FAIL, HOST_LOCK, LEVEL_ORDER, REPORT_DIR, WARN, Lock, Result, git, load_state,  # noqa: E402
                 notify, pending_approvals, run, save_state, set_step, step)
from agents.health import run_health          # noqa: E402
from agents.patch import PatchAgent           # noqa: E402
from agents.patch_base import Job              # noqa: E402
from agents.recovery import Recovery          # noqa: E402
from agents.reporter import report            # noqa: E402
from agents.rotate import run_rotation        # noqa: E402
from agents.scan import Scan                  # noqa: E402
from agents.scout import run_scout            # noqa: E402
from cli_spec import COMMANDS, GROUPS         # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
from i18n import _, lang, moment, tr                 # noqa: E402
from settings import updates as update_channel  # noqa: E402


# --auto: a run is due if none happened since the most recent scheduled time (launchd plist). A run up to
# AUTO_LEAD before it counts as done (catch-up at login 9:00 → the 9:30 run is skipped). Unlike a minimum gap,
# a late catch-up (22:00) doesn't swallow the next morning's run.
AUTO_LEAD = timedelta(hours=1)
HOST_WAIT_S = 2 * 3600   # --auto: how long to wait for the run of another checkout


def is_due(cal: dict, last: float | None, now: datetime) -> tuple[bool, datetime]:
    """(due?, most recent scheduled time) for a launchd StartCalendarInterval and the last run (epoch)."""
    from status import prev_run
    slot = prev_run(cal, now)
    return (last is None or datetime.fromtimestamp(last) < slot - AUTO_LEAD), slot


def stay_awake() -> None:
    """Until this process ends: otherwise the Mac falls asleep after a few minutes and a run at 9:30 ends in the afternoon."""
    with contextlib.suppress(OSError):
        subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# everything the agents of a patch run import only when they need it (ops/test_ops.py compares)
LATE = ("agents.release", "agents.rotate", "ai_remote", "gateway.config", "gateway.watchdog", "settings", "status")


def wait_for_cluster(seconds: int = 300) -> None:
    """Right after login Docker Desktop and the cluster are still starting — wait instead of reporting them as down."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if run(["kubectl", "get", "--raw=/readyz"], timeout=10) == (0, "ok"):
            return
        time.sleep(10)


def save_status(level: str) -> None:
    """For "ai ops status" and watch.py: what this checkout runs and how the last daily run ended."""
    rc, version = git("describe", "--tags", "--always")
    save_state("status", {"name": ENVIRONMENT.name, "version": version if rc == 0 else "", "level": level,
                          "time": datetime.now().isoformat(timespec="seconds")})


def overview() -> str:
    """ops --help: short overview grouped by task (built from cli_spec, so it matches the commands)."""
    width = max(len(f"ai ops {n}") for _title, names in GROUPS for n in names) + 2
    lines = [_("Ops team: checks, patches and rotates secrets — daily at 9:30 by itself (caught up at login)."),
             _("Help for a command: ai ops COMMAND --help  (or: ai help ops COMMAND)")]
    for title, names in GROUPS:
        lines += ["", _(title)] + [f"  {'ai ops ' + n:<{width}} {_(COMMANDS[n][0])}" for n in names]
    lines += ["", _("Reports: ops/reports/ (latest.md) · exit code: 0 ok, 1 warning, 2 error, 3 crashed")]
    return "\n".join(lines)


class HelpFormat(argparse.RawDescriptionHelpFormatter):
    def add_usage(self, usage, actions, groups, prefix=None):
        super().add_usage(usage, actions, groups, prefix=_("usage: "))


class OpsParser(argparse.ArgumentParser):
    """Errors with a pointer to the help; in German, argparse's English wording is translated."""
    GERMAN = (("unrecognized arguments:", "unbekannte Option:"), ("invalid choice:", "unbekannter Befehl:"),
              ("expected one argument", "Wert fehlt"), ("invalid int value:", "keine Zahl:"),
              ("(choose from", "(möglich:"), (", maybe you meant", " — meintest du"))

    def error(self, message: str):
        message = message.replace("argument command: ", "").replace("argument ", "")
        if lang() == "de":
            for en, de in self.GERMAN:
                message = message.replace(en, de)
        self.exit(2, f"{self.prog}: {message}\n" + _("Help: {prog} --help").format(prog=self.prog) + "\n")


def _help_args(p: argparse.ArgumentParser) -> None:
    p._optionals.title = _("options")
    p.add_argument("-h", "--help", action="help", help=_("show this help"))


def build_parser() -> argparse.ArgumentParser:
    p = OpsParser(prog="ai ops", usage="ai ops " + _("[COMMAND] [OPTIONS]"), description=overview(), add_help=False,
                  formatter_class=HelpFormat)
    _help_args(p)
    # every option has a default here, so the dispatch can read any of them whatever the command
    p.set_defaults(command="status", dry_run=False, no_ai=False, quiet=False, no_updates=False, auto=False,
                   yes=False, write=False, changes=False, days=30, daily=False)
    sub = p.add_subparsers(dest="command", help=argparse.SUPPRESS)
    for name, (summary, details, options) in COMMANDS.items():
        c = sub.add_parser(name, add_help=False, formatter_class=HelpFormat, prog=f"ai ops {name}",
                           usage=f"ai ops {name}" + (" " + _("[OPTIONS]") if options else ""),
                           description=f"{_(summary)}\n\n{_(details)}")
        _help_args(c)
        for flag, text in options:
            if flag == "--days":
                c.add_argument(flag, type=int, default=30, metavar="N", help=_(text))
            else:
                c.add_argument(flag, action="store_true", help=_(text))
        if name == "patch":
            c.add_argument("--daily", action="store_true", help=argparse.SUPPRESS)   # old flag, same as "patch"
    return p


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    a = build_parser().parse_args(argv)
    a.command = a.command or "status"   # plain "ops" = overview
    return a


def main() -> int:
    a = parse_args()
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
    if a.command == "versions":
        from agents.versions import main as versions
        return versions(write=a.write)
    if a.command == "admin-key":   # Open WebUI admin key for the rotation agent → keychain
        from agents.rotate import store_admin_key
        ok, msg = store_admin_key()
        print(("✅ " if ok else "❌ ") + msg)
        if ok:
            print(tr("   Check: ai ops rotate --dry-run · also update it in Passwords"))
        return 0 if ok else 1

    mode = "daily"
    if a.auto and a.command == "patch":
        from status import schedule
        last = load_state("lastrun").get(mode)
        due, slot = is_due(schedule(mode), last, datetime.now())
        if not due:
            print(tr("{now} {mode}: run of {slot:%Y-%m-%d %H:%M} already done (last run {last:%Y-%m-%d %H:%M}) — nothing "
                     "to catch up",
                     now=moment(time.time()), mode=mode, slot=slot, last=datetime.fromtimestamp(last)))
            return 0
        stay_awake()
        wait = HOST_WAIT_S
    else:
        wait = 0

    changes_host = a.command in ("patch", "rotate") and not a.dry_run
    with Lock(HOST_LOCK, wait) if changes_host else contextlib.nullcontext(), Lock():
        if wait:
            wait_for_cluster()
        if a.command == "patch":
            channel = update_channel()
            for name in LATE:      # a release run exchanges the files under this process: do not mix old and new modules
                importlib.import_module(name)
            set_step({})      # a run that was killed may have left its last step
            results = [PatchAgent(mode, dry_run=a.dry_run, channel=channel, retry_failed=not a.auto).run()]
            with step("health"):
                results.append(run_health(with_updates=channel == "latest"))   # state after the updates
            name = "patch" + ("-dryrun" if a.dry_run else "")
        elif a.command == "rotate":
            results = [run_rotation(force=True, dry_run=a.dry_run)]
            name = "rotate" + ("-dryrun" if a.dry_run else "")
        elif a.command in ("recovery", "scan"):
            job, name = Job(Result(agent=a.command)), a.command
            Recovery(job).trials() if name == "recovery" else Scan(job).check()
            results = [job.r]
        else:
            results = [run_health(with_updates=not a.no_updates)]
            name = "health"
        updates = [u for r in results for u in r.updates]
        if updates and a.command != "rotate":
            results.append(run_scout(updates, use_ai=not a.no_ai))
        path = report(results, use_ai=not a.no_ai, send_notification=not a.quiet, name=name)
        level = max((r.level for r in results), key=LEVEL_ORDER.get)
        if a.command == "patch" and not a.dry_run:
            save_status(level)
            save_state("lastrun", {**load_state("lastrun"), mode: time.time()})

    print(open(path).read())
    print(tr("\nReport: {path}", path=path))
    return 2 if level == FAIL else 1 if level == WARN else 0


def approve(a) -> int:
    """Human in the loop: show queued minor/major versions and apply them with y/n."""
    pending = pending_approvals()
    if not pending:
        print(tr("No updates are waiting for approval. ✅"))
        return 0
    interactive = sys.stdin.isatty() and not a.yes
    agent = PatchAgent("approve", dry_run=a.dry_run)
    chosen = []
    for name, item in pending.items():
        ass = item.get("assessment") or {}
        flags = " · ".join(x for x, on in ((tr("🔒 security update"), ass.get("security")),
                                            (tr("⚠️ breaking changes"), ass.get("breaking"))) if on)
        print(tr("\n{b}{name}: {current} → {target}{r} ({state}, queued since {since})",
                 b="\033[1m", r="\033[0m", name=name, current=item['current'], target=item['target'], state=tr("major version") if item.get('kind') == 'major' else tr("minor version"), since=item.get('since', '?')[:16].replace('T', ' ')))
        print(tr("  Why not automatically: {reason}", reason=item.get('reason', '?')))
        if item.get("summary") and item["summary"] not in item.get("reason", ""):
            print(f"  Scout ({tr(ass.get('source', '?'))}): {item['summary']}")
        if flags:
            print(f"  {flags}")
        print(tr("  Safety net: automatic rollback to the old version if it fails."))
        if a.yes:
            chosen.append((name, item["target"]))
        elif interactive:
            if input(tr("  Install? [y/N] ")).strip().lower() in ("y", "j", "ja", "yes"):
                chosen.append((name, item["target"]))
            else:
                print(tr("  → stays queued"))
    if not chosen:
        if not interactive and not a.yes:
            print(tr("\nTo approve: ai ops approve (in a terminal) or ai ops approve --yes"))
        return 0
    with Lock(HOST_LOCK), Lock():
        for name, target in chosen:
            print(tr("\n{name}: installing …", name=name), flush=True)
            agent.k8s.approve(name, target)
        results = [agent.r]
        if not a.dry_run:
            results.append(run_health(with_updates=False))
        path = report(results, use_ai=not a.no_ai, send_notification=False, name="approve")
    for c in agent.r.checks:
        print(f"  {c.name}: {c.message}")
    print(tr("\nReport: {path}", path=path))
    level = max((r.level for r in results), key=LEVEL_ORDER.get)
    return 2 if level == FAIL else 1 if level == WARN else 0


EXIT_CRASH = 3


def crash_report(argv: list[str]) -> str:
    """Write a report even on a crash — otherwise latest.md silently shows the old state."""
    stamp = time.strftime("%Y-%m-%d_%H%M")
    md = (tr("# Ops report {now} — 💥 CRASHED\n\nCommand: `ai ops {argv}`\n\nThe run ended before a normal report could be "
             "written.\n\n```\n{trace}```\n",
             now=moment(time.time()), argv=' '.join(argv), trace=traceback.format_exc()))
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
            print(tr("\nCrash report: {path}", path=path))
            if "--quiet" not in sys.argv:
                notify(tr("Ops team {name}", name=ENVIRONMENT.name), tr("Run crashed — see ai ops status"), tr("💥 Crash"))
        except Exception:  # noqa: BLE001 — the crash report itself must not crash again
            traceback.print_exc()
        sys.exit(EXIT_CRASH)

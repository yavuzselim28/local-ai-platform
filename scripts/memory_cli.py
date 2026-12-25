#!/usr/bin/env python3
"""ai memory — look at the memory of the local AI (MemPalace) and tidy it up.

  ai memory                      overview + the latest memories
  ai memory list [--all]         list memories (latest first; the last 20 without --all)
  ai memory search "question"    search by content (like the gateway)
  ai memory show ID              show one memory in full
  ai memory delete ID [ID …]     delete single ones
  ai memory forget "topic"       find what matches the topic, delete a selection (numbers or all)
  ai memory clear                delete EVERYTHING (backup to ~/Backups first)
  ai memory purge                remove the remains of deleted memories for good (rebuild, service off briefly),
                                 on request also the old backups

IDs can be shortened (the last 8 characters are enough while they are unique).
Talks to the running service (http://127.0.0.1:8765); deleting is final.
"""
import argparse
import contextlib
import hashlib
import itertools
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway.config import MEMORY_URL  # noqa: E402
from gateway.memory import WING, MemoryClient  # noqa: E402
from i18n import tr  # noqa: E402

PALACE_DB = Path.home() / ".mempalace/palace/chroma.sqlite3"
LABEL = "local-ai-platform.mempalace"
BACKUP_DIR = Path.home() / "Backups"
BOLD, DIM, RESET, YELLOW, RED = "\033[1m", "\033[2m", "\033[0m", "\033[33m", "\033[31m"
FORGET_MAX_DISTANCE = 0.35     # tighter than the gateway (0.45): measured 2026-12-03 on topic 0.20–0.27, unrelated 0.48
TIMEOUT = 60
REBUILD_S = 1800

mem = MemoryClient(MEMORY_URL)


def call(tool: str, **args) -> dict:
    try:
        return mem.call(tool, args, TIMEOUT)
    except OSError:
        sys.exit(tr("{red}MemPalace is not running{reset} ({memory_url}) — launchctl kickstart -k "
                    "gui/$UID/local-ai-platform.mempalace",
                    red=RED, reset=RESET, memory_url=MEMORY_URL))


def all_drawers() -> list[dict]:
    out, offset = [], 0
    while True:
        page = call("mempalace_list_drawers", wing=WING, limit=100, offset=offset)
        out += page.get("drawers") or []
        offset += 100
        if offset >= page.get("total", 0):
            break
    return sorted(out, key=lambda d: d.get("metadata", {}).get("filed_at", ""), reverse=True)


def snapshot(palace: Path) -> dict[str, str]:
    """ID → checksum of content and all details of every memory, of all users. Read from the file while the service is stopped."""
    out = {}
    with contextlib.closing(sqlite3.connect(f"{(palace / PALACE_DB.name).resolve().as_uri()}?mode=ro", uri=True)) as db:
        rows = db.execute("select c.name, e.embedding_id, m.key, m.string_value, m.int_value, m.float_value, m.bool_value from embeddings e "
                          "join segments s on s.id = e.segment_id join collections c on c.id = s.collection left join embedding_metadata m "
                          "on m.id = e.id order by 1, 2, 3")
        for name, group in itertools.groupby(rows, key=lambda r: r[:2]):
            out["/".join(name)] = hashlib.sha256(repr([r[2:] for r in group]).encode()).hexdigest()
    return out


def when(d: dict) -> str:
    ts = d.get("metadata", {}).get("filed_at") or d.get("filed_at") or ""
    try:
        return datetime.fromisoformat(ts).astimezone().strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return "?"


def first_line(text: str, width: int = 70) -> str:
    line = (text or "").split("\n", 1)[0].removeprefix("Nutzer: ")
    return line if len(line) <= width else line[: width - 1] + "…"


def print_rows(rows: list[dict], text_key: str, numbered: bool = False) -> None:
    for n, d in enumerate(rows, 1):
        room = d.get("room") or d.get("metadata", {}).get("room", "")
        extra = tr("  {dim}distance {distance:.2f}{reset}", dim=DIM, distance=d['distance'], reset=RESET) if "distance" in d else ""
        num = f"{n:3}) " if numbered else "  "
        print(f"{num}{DIM}{d['drawer_id'][-8:]}{RESET}  {when(d)}  {room:6}  {first_line(d.get(text_key, ''))}{extra}")


def choose(rows: list[dict]) -> list[dict]:
    """Selection by numbers ('1 3'), 'all' (or 'alle') or nothing (Enter)."""
    try:
        answer = input(tr("Delete which ones? Numbers (e.g. 1 3), 'all' or Enter for none: ")).strip().lower()
    except EOFError:
        return []
    if answer in ("all", "alle"):
        return rows
    try:
        picked = sorted({int(x) for x in answer.replace(",", " ").split()})
    except ValueError:
        sys.exit(tr("Invalid input — nothing deleted"))
    if any(not 1 <= i <= len(rows) for i in picked):
        sys.exit(tr("Number not in the list — nothing deleted"))
    return [rows[i - 1] for i in picked]


def resolve(ids: list[str]) -> list[str]:
    """Resolve abbreviated IDs (end of the ID) to full ones."""
    full = [d["drawer_id"] for d in all_drawers()]
    out = []
    for i in ids:
        matches = [f for f in full if f == i or f.endswith(i)]
        if len(matches) != 1:
            sys.exit(f"ID {i!r}: {tr('not found') if not matches else tr('not unique')}")
        out.append(matches[0])
    return out


def confirm(question: str, full: bool = False) -> bool:
    """full: the whole word is needed. English and German answers count in either language."""
    word = tr("yes") if full else tr("y")
    try:
        return input(f"{question} [{word}/N] ").strip().lower() in (("yes", "ja") if full else ("y", "yes", "j", "ja"))
    except EOFError:
        return False


def delete(ids: list[str]) -> bool:
    """Only what the service confirms counts as deleted; False if anything is left."""
    done, errors, revisions = 0, 0, True
    for start in range(0, len(ids), 500):
        res = call("mempalace_delete_drawers", drawer_ids=ids[start:start + 500])
        done += res.get("deleted") or 0
        errors += res.get("errors") or 0
        revisions = revisions and not res.get("revisions_error")
    if done:
        print(tr("✓ {count} memories deleted", count=done))
    left = max(len(ids) - done, errors)
    if left:
        print(tr("{red}{count} NOT confirmed as deleted, please check: ai memory list{reset}", red=RED, count=left, reset=RESET))
    if not revisions:
        print(tr("{red}Earlier versions of deleted memories could not be removed{reset}", red=RED, reset=RESET))
    return not left and revisions


# ── Commands ─────────────────────────────────────────────────
def cmd_overview(_):
    rows = all_drawers()
    size = sum(f.stat().st_size for f in Path.home().joinpath(".mempalace").rglob("*") if f.is_file())
    rooms = {}
    for d in rows:
        rooms[d.get("room", "?")] = rooms.get(d.get("room", "?"), 0) + 1
    print(tr("{bold}Memory{reset}: {count} memories ({rooms}), {size:.1f} MB on disk",
             bold=BOLD, reset=RESET, count=len(rows), rooms=', '.join(f'{k} {v}' for k, v in sorted(rooms.items())) or '—', size=size / 1e6))
    if rows:
        print(tr("\n{bold}Latest{reset}:", bold=BOLD, reset=RESET))
        print_rows(rows[:10], "content_preview")
        print(tr("\n{dim}More: ai memory list --all · show ID · search \"…\" · forget \"…\" · clear{reset}",
                 dim=DIM, reset=RESET))


def cmd_list(a):
    rows = all_drawers()
    print_rows(rows if a.all else rows[:20], "content_preview")
    if not a.all and len(rows) > 20:
        print(tr("{dim}… {count} more (ai memory list --all){reset}", dim=DIM, count=len(rows) - 20, reset=RESET))


def cmd_search(a):
    res = call("mempalace_search", query=a.query[:250], wing=WING, limit=a.limit)
    print_rows(res.get("results") or [], "text")


def cmd_show(a):
    for drawer_id in resolve(a.ids):
        d = call("mempalace_get_drawer", drawer_id=drawer_id)
        print(f"{BOLD}{drawer_id}{RESET}  {when(d)}  {d.get('room', '')}\n{'─' * 60}\n{d.get('content', '')}\n")


def cmd_delete(a):
    ids = resolve(a.ids)
    if (a.yes or confirm(tr("Delete {count} memories for good?", count=len(ids)))) and not delete(ids):
        sys.exit(1)


def cmd_forget(a):
    res = call("mempalace_search", query=a.query[:250], wing=WING, limit=50, max_distance=FORGET_MAX_DISTANCE)
    rows = res.get("results") or []
    if not rows:
        return print(tr("Nothing matching found."))
    print(tr("{count} matching memories:", count=len(rows)))
    print_rows(rows, "text", numbered=True)
    picked = choose(rows)
    if not picked:
        return print(tr("Nothing deleted."))
    if not delete([r["drawer_id"] for r in picked]):
        sys.exit(1)


# ── Stop/start the service (for purge) ────────────────────────
def _launchctl(*args) -> int:
    return subprocess.run(["launchctl", *args], capture_output=True).returncode


def _wait(check, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(1)
    return False


def service_stop() -> None:
    service = f"gui/{os.getuid()}/{LABEL}"
    _launchctl("bootout", service)
    # bootout returns too early; 113 = "could not find service", any other error says nothing (as in scripts/launchd.sh)
    if not _wait(lambda: _launchctl("print", service) == 113, 30):
        # the bootout may have worked although nobody confirmed it: do not leave the memory switched off
        sys.exit(tr("The MemPalace service could not be stopped — nothing changed, ") +
                 (tr("the service still answers") if service_start() else tr("but the service does not answer. Set it up again: memory/install.sh")))


def service_start() -> bool:
    plist = str(Path.home() / f"Library/LaunchAgents/{LABEL}.plist")
    domain, service = f"gui/{os.getuid()}", f"gui/{os.getuid()}/{LABEL}"
    _wait(lambda: _launchctl("print", service) == 0 or _launchctl("bootstrap", domain, plist) == 0, 30)
    return _wait(mem.healthy, 60)


def cmd_purge(a):
    """Deleted memories stay in ChromaDB's write-ahead log (embeddings_queue) until the index takes them over
    after ~1000 writes — a VACUUM doesn't remove them (measured 2026-12-03). Hence
    'mempalace repair rebuild-index': rebuilds the palace from the current memories only."""
    backups = sorted(BACKUP_DIR.glob("mempalace-*.tar.gz"))
    print(tr("Rebuilds the memory from all {count} current memories; remains of deleted ones disappear. The service is "
             "off briefly for that.",
             count=len(all_drawers())))
    if not confirm(tr("Continue?")):
        return print(tr("Cancelled."))
    drop_backups = bool(backups) and confirm(
        tr("Also delete the {count} old backups in ~/Backups? They contain earlier states (then there is no backup until "
           "the next ops run).",
           count=len(backups)), full=True)
    palace = PALACE_DB.parent
    service_stop()            # until everything is checked: nobody writes in between
    try:
        why, count, archives = rebuild(palace)
    except NoPalace as e:     # starting the service would create an empty palace in its place
        sys.exit(tr("{red}{e}{reset}\nThe service stays stopped.", red=RED, e=e, reset=RESET))
    except BaseException:
        print(tr("{red}Interrupted, the state is not checked: the service stays stopped.{reset} First look at {palace} "
                 "and {palace}.pre-rebuild-*, then start it (memory/install.sh)",
                 red=RED, reset=RESET, palace=palace))
        raise
    started = service_start()
    if why:
        sys.exit(tr("{red}Rebuild failed:{reset} {why}\nThe old state is there", red=RED, reset=RESET, why=why) +
                 (tr(", the service is running.") if started else tr(", {red}but the service does not start{reset} — check the log",
                                                     red=RED, reset=RESET)))
    if not started:
        sys.exit(tr("{red}Rebuilt, but the service does not start{reset} — the old state is kept: {map}",
                    red=RED, reset=RESET, map=', '.join(map(str, archives))))
    for arc in archives:                       # old state with all leftovers
        shutil.rmtree(arc)
    print(tr("✓ Rebuilt, service running, all {count} entries checked; remains removed", count=count))
    if drop_backups:
        for b in backups:
            b.unlink()
        print(tr("✓ {count} backups deleted", count=len(backups)))


class NoPalace(Exception):
    """The old state could not be put back in its place."""


def rebuild(palace: Path) -> tuple[str, int, list[Path]]:
    """(reason of a failure or "", number of entries, archives of the old state). After a failure the old state is in place
    again, compared by content; if that is impossible: NoPalace."""
    try:
        old = snapshot(palace)
    except sqlite3.Error as e:
        return tr("content not readable ({e})", e=e), 0, []
    before = {p.name for p in palace.parent.glob("palace.pre-rebuild-*")}
    archives = lambda: [p for p in sorted(palace.parent.glob("palace.pre-rebuild-*")) if p.name not in before]  # noqa: E731

    def same(folder: Path) -> bool:
        try:
            return snapshot(folder) == old
        except sqlite3.Error:
            return False
    why = ""
    try:
        r = subprocess.run([str(Path.home() / ".local/bin/mempalace"), "--palace", str(palace), "repair", "rebuild-index", "--yes"],
                           capture_output=True, text=True, timeout=REBUILD_S, env={**os.environ, "MEMPALACE_HUB_FORWARD": "0"})
        if r.returncode or "Rebuild complete" not in r.stdout:
            why = (r.stdout + r.stderr)[-500:] or f"Exit {r.returncode}"
        elif not same(palace):
            why = tr("memories are missing or changed")
    except (OSError, subprocess.SubprocessError, KeyboardInterrupt) as e:       # Ctrl-C too: first back to a safe state
        why = f"{type(e).__name__}: {e}"[:300]
    if not why or same(palace):
        return why, len(old), archives()
    good = next((p for p in archives() if same(p)), None)
    if not good:
        raise NoPalace(tr("{why}\nNo complete old state found. Please restore from ~/Backups.", why=why))
    try:
        if palace.exists():
            palace.rename(palace.with_name(f"palace.failed-purge-{datetime.now():%Y%m%d%H%M%S}"))
        good.rename(palace)
    except OSError as e:
        raise NoPalace(tr("{why}\nThe old state is in {good} and could not be renamed back ({e}).",
                          why=why, good=good, e=e)) from e
    return why, len(old), []


def cmd_clear(a):
    rows = all_drawers()
    if not rows:
        return print(tr("The memory is already empty."))
    if not confirm(tr("{red}Delete ALL {count} memories?{reset}", red=RED, count=len(rows), reset=RESET), full=True):
        return print(tr("Cancelled."))
    backup = Path.home() / "Backups" / f"mempalace-before-clear-{datetime.now():%Y-%m-%d_%H%M}.tar.gz"
    backup.parent.mkdir(exist_ok=True)
    with tarfile.open(backup, "w:gz") as tar:   # service keeps running: copy for emergencies, not for rollback
        tar.add(Path.home() / ".mempalace", arcname=".mempalace", filter=lambda t: None if "/locks" in t.name else t)
    print(f"Backup: {backup}")
    complete = delete([d["drawer_id"] for d in rows])
    print(tr("{dim}Remains stay in the database file and in the backup until you run 'ai memory purge'.{reset}",
             dim=DIM, reset=RESET))
    if not complete:
        sys.exit(1)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai memory", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("list", help=tr("list them (latest first)"))
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("search", help=tr("search the content"))
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=10)
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("show", help=tr("show in full"))
    s.add_argument("ids", nargs="+")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("delete", help=tr("delete single ones"))
    s.add_argument("ids", nargs="+")
    s.add_argument("-y", "--yes", action="store_true", help=tr("without asking"))
    s.set_defaults(fn=cmd_delete)
    s = sub.add_parser("forget", help=tr("delete everything about a topic (asks first)"))
    s.add_argument("query")
    s.set_defaults(fn=cmd_forget)
    s = sub.add_parser("clear", help=tr("delete everything (with a backup)"))
    s.set_defaults(fn=cmd_clear)
    s = sub.add_parser("purge", help=tr("remove the remains of deleted memories for good"))
    s.set_defaults(fn=cmd_purge)
    return p


def main():
    a = build_parser().parse_args()
    (a.fn if a.cmd else cmd_overview)(a)


if __name__ == "__main__":
    main()

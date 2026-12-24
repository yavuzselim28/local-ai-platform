#!/usr/bin/env python3
"""ai-memory — Gedächtnis der lokalen AI (MemPalace) ansehen und aufräumen.

  ai-memory                      Überblick + die neuesten Erinnerungen
  ai-memory list [--all]         Erinnerungen auflisten (neueste zuerst; ohne --all die letzten 20)
  ai-memory search "Frage"       inhaltlich suchen (wie das Gateway)
  ai-memory show ID              eine Erinnerung vollständig anzeigen
  ai-memory delete ID [ID …]     gezielt löschen
  ai-memory forget "Thema"       Passendes zum Thema finden, Auswahl löschen (Nummern oder alle)
  ai-memory clear                ALLES löschen (vorher Backup nach ~/Backups)
  ai-memory purge                Reste gelöschter Erinnerungen endgültig entfernen (Neuaufbau, Dienst kurz aus),
                                 auf Wunsch auch die alten Backups

IDs dürfen abgekürzt werden (die letzten 8 Zeichen reichen, solange eindeutig).
Spricht den laufenden Dienst an (http://127.0.0.1:8765); Löschen ist endgültig.
"""
import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway.config import MEMORY_URL  # noqa: E402
from gateway.memory import WING, MemoryClient  # noqa: E402

PALACE_DB = Path.home() / ".mempalace/palace/chroma.sqlite3"
LABEL = "local-ai-platform.mempalace"
BACKUP_DIR = Path.home() / "Backups"
BOLD, DIM, RESET, YELLOW, RED = "\033[1m", "\033[2m", "\033[0m", "\033[33m", "\033[31m"
FORGET_MAX_DISTANCE = 0.35     # tighter than the gateway (0.45): measured 2026-12-03 on topic 0.20–0.27, unrelated 0.48
TIMEOUT = 60

mem = MemoryClient(MEMORY_URL)


def call(tool: str, **args) -> dict:
    try:
        return mem.call(tool, args, TIMEOUT)
    except OSError:
        sys.exit(f"{RED}MemPalace läuft nicht{RESET} ({MEMORY_URL}) — launchctl kickstart -k gui/$UID/local-ai-platform.mempalace")


def all_drawers() -> list[dict]:
    out, offset = [], 0
    while True:
        page = call("mempalace_list_drawers", wing=WING, limit=100, offset=offset)
        out += page.get("drawers") or []
        offset += 100
        if offset >= page.get("total", 0):
            break
    return sorted(out, key=lambda d: d.get("metadata", {}).get("filed_at", ""), reverse=True)


def snapshot() -> dict[str, str]:
    """ID → checksum of area and content, of every memory in the palace: also those of other users (own wings)."""
    def ask(tool: str, **args) -> dict:
        res = call(tool, **args)
        if res.get("error") or res.get("errors"):
            raise RuntimeError(f"{tool}: {res.get('error') or res['errors']}")
        return res

    ids, total = [], 1
    while len(ids) < total:
        page = ask("mempalace_list_drawers", limit=100, offset=len(ids))
        total = page["total"]
        if total and not page["drawers"]:
            raise RuntimeError("Liste unvollständig")
        ids += [d["drawer_id"] for d in page["drawers"]]
    out = {}
    for start in range(0, len(ids), 500):
        for d in ask("mempalace_get_drawers", drawer_ids=ids[start:start + 500])["results"]:
            out[d["drawer_id"]] = hashlib.sha256(f"{d['wing']}\0{d['room']}\0{d['content']}".encode()).hexdigest()
    if len(out) != total:
        raise RuntimeError(f"{len(out)} von {total} Erinnerungen gelesen")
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
        extra = f"  {DIM}Abstand {d['distance']:.2f}{RESET}" if "distance" in d else ""
        num = f"{n:3}) " if numbered else "  "
        print(f"{num}{DIM}{d['drawer_id'][-8:]}{RESET}  {when(d)}  {room:6}  {first_line(d.get(text_key, ''))}{extra}")


def choose(rows: list[dict]) -> list[dict]:
    """Selection by numbers ('1 3'), 'alle' or nothing (Enter)."""
    try:
        answer = input("Welche löschen? Nummern (z.B. 1 3), 'alle' oder Enter für keine: ").strip().lower()
    except EOFError:
        return []
    if answer == "alle":
        return rows
    try:
        picked = sorted({int(x) for x in answer.replace(",", " ").split()})
    except ValueError:
        sys.exit("Ungültige Eingabe — nichts gelöscht")
    if any(not 1 <= i <= len(rows) for i in picked):
        sys.exit("Nummer außerhalb der Liste — nichts gelöscht")
    return [rows[i - 1] for i in picked]


def resolve(ids: list[str]) -> list[str]:
    """Resolve abbreviated IDs (end of the ID) to full ones."""
    full = [d["drawer_id"] for d in all_drawers()]
    out = []
    for i in ids:
        matches = [f for f in full if f == i or f.endswith(i)]
        if len(matches) != 1:
            sys.exit(f"ID {i!r}: {'nicht gefunden' if not matches else 'nicht eindeutig'}")
        out.append(matches[0])
    return out


def confirm(question: str, word: str = "j") -> bool:
    try:
        return input(f"{question} [{word}/N] ").strip().lower() == word
    except EOFError:
        return False


def delete(ids: list[str]) -> None:
    for start in range(0, len(ids), 500):
        res = call("mempalace_delete_drawers", drawer_ids=ids[start:start + 500])
        if res.get("errors"):
            print(f"{YELLOW}{res['errors']} konnten nicht gelöscht werden{RESET}")
    print(f"✓ {len(ids)} Erinnerung(en) gelöscht")


# ── Commands ─────────────────────────────────────────────────
def cmd_overview(_):
    rows = all_drawers()
    size = sum(f.stat().st_size for f in Path.home().joinpath(".mempalace").rglob("*") if f.is_file())
    rooms = {}
    for d in rows:
        rooms[d.get("room", "?")] = rooms.get(d.get("room", "?"), 0) + 1
    print(f"{BOLD}Gedächtnis{RESET}: {len(rows)} Erinnerungen "
          f"({', '.join(f'{k} {v}' for k, v in sorted(rooms.items())) or '—'}), {size / 1e6:.1f} MB auf der Platte")
    if rows:
        print(f"\n{BOLD}Neueste{RESET}:")
        print_rows(rows[:10], "content_preview")
        print(f"\n{DIM}Mehr: ai-memory list --all · show ID · search \"…\" · forget \"…\" · clear{RESET}")


def cmd_list(a):
    rows = all_drawers()
    print_rows(rows if a.all else rows[:20], "content_preview")
    if not a.all and len(rows) > 20:
        print(f"{DIM}… {len(rows) - 20} weitere (ai-memory list --all){RESET}")


def cmd_search(a):
    res = call("mempalace_search", query=a.query[:250], wing=WING, limit=a.limit)
    print_rows(res.get("results") or [], "text")


def cmd_show(a):
    for drawer_id in resolve(a.ids):
        d = call("mempalace_get_drawer", drawer_id=drawer_id)
        print(f"{BOLD}{drawer_id}{RESET}  {when(d)}  {d.get('room', '')}\n{'─' * 60}\n{d.get('content', '')}\n")


def cmd_delete(a):
    ids = resolve(a.ids)
    if a.yes or confirm(f"{len(ids)} Erinnerung(en) endgültig löschen?"):
        delete(ids)


def cmd_forget(a):
    res = call("mempalace_search", query=a.query[:250], wing=WING, limit=50, max_distance=FORGET_MAX_DISTANCE)
    rows = res.get("results") or []
    if not rows:
        return print("Nichts Passendes gefunden.")
    print(f"{len(rows)} passende Erinnerung(en):")
    print_rows(rows, "text", numbered=True)
    picked = choose(rows)
    if picked:
        delete([r["drawer_id"] for r in picked])
    else:
        print("Nichts gelöscht.")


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
        sys.exit("MemPalace-Dienst ließ sich nicht stoppen — nichts geändert")


def service_start() -> bool:
    plist = str(Path.home() / f"Library/LaunchAgents/{LABEL}.plist")
    domain, service = f"gui/{os.getuid()}", f"gui/{os.getuid()}/{LABEL}"
    _wait(lambda: _launchctl("print", service) == 0 or _launchctl("bootstrap", domain, plist) == 0, 30)
    return _wait(mem.healthy, 60)


def cmd_purge(a):
    """Deleted memories stay in ChromaDB's write-ahead log (embeddings_queue) until the index takes them over
    after ~1000 writes — a VACUUM doesn't remove them (measured 2026-12-03). Hence
    'mempalace repair rebuild-index': rebuilds the palace from the current memories only."""
    try:
        old = snapshot()
    except (RuntimeError, KeyError) as e:
        sys.exit(f"Bestand nicht vollständig lesbar ({e}) — nichts geändert")
    backups = sorted(BACKUP_DIR.glob("mempalace-*.tar.gz"))
    print(f"Baut das Gedächtnis aus allen {len(old)} aktuellen Erinnerungen neu auf; Reste gelöschter Erinnerungen "
          "verschwinden dabei. Der Dienst ist dafür kurz aus.")
    if not confirm("Fortfahren?"):
        return print("Abgebrochen.")
    drop_backups = bool(backups) and confirm(
        f"Auch die {len(backups)} alten Backups in ~/Backups löschen? Sie enthalten frühere Stände "
        "(danach gibt es bis zum nächsten Ops-Lauf kein Backup).", "ja")
    palace = PALACE_DB.parent
    before = {p.name for p in palace.parent.glob("palace.pre-rebuild-*")}
    service_stop()
    try:
        r = subprocess.run([str(Path.home() / ".local/bin/mempalace"), "--palace", str(palace), "repair", "rebuild-index", "--yes"],
                           capture_output=True, text=True, env={**os.environ, "MEMPALACE_HUB_FORWARD": "0"})
        archives = [p for p in palace.parent.glob("palace.pre-rebuild-*") if p.name not in before]
        ok = r.returncode == 0 and "Rebuild complete" in r.stdout
    finally:
        started = service_start()
    try:
        new = snapshot() if started else {}
        lost = [i for i, checksum in old.items() if new.get(i) != checksum]
    except (RuntimeError, KeyError, SystemExit) as e:
        new, lost = {}, [str(e)]
    if not ok or not started or lost:
        print(f"{RED}Neuaufbau fehlgeschlagen oder Erinnerungen fehlen/verändert: {len(lost)} von {len(old)}{RESET}")
        if archives:                           # restore the old state
            service_stop()
            palace.rename(palace.with_name(f"palace.failed-purge-{datetime.now():%Y%m%d%H%M%S}"))
            archives[0].rename(palace)
            print("Alter Stand wiederhergestellt" + (" — Dienst läuft" if service_start() else
                                                     f" — {RED}Dienst startet nicht{RESET}, Log prüfen"))
        sys.exit((r.stdout + r.stderr)[-500:])
    for arc in archives:                       # old state with all leftovers
        shutil.rmtree(arc)
    print(f"✓ Neu aufgebaut, Dienst läuft, {len(new)} Erinnerungen vorhanden und geprüft; Reste entfernt")
    if drop_backups:
        for b in backups:
            b.unlink()
        print(f"✓ {len(backups)} Backups gelöscht")


def cmd_clear(a):
    rows = all_drawers()
    if not rows:
        return print("Gedächtnis ist schon leer.")
    if not confirm(f"{RED}ALLE {len(rows)} Erinnerungen löschen?{RESET}", "ja"):
        return print("Abgebrochen.")
    backup = Path.home() / "Backups" / f"mempalace-vor-clear-{datetime.now():%Y-%m-%d_%H%M}.tar.gz"
    backup.parent.mkdir(exist_ok=True)
    with tarfile.open(backup, "w:gz") as tar:   # service keeps running: copy for emergencies, not for rollback
        tar.add(Path.home() / ".mempalace", arcname=".mempalace", filter=lambda t: None if "/locks" in t.name else t)
    print(f"Backup: {backup}")
    delete([d["drawer_id"] for d in rows])
    print(f"{DIM}Reste bleiben in der Datenbankdatei und im Backup, bis 'ai-memory purge' läuft.{RESET}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai-memory", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    s = sub.add_parser("list", help="auflisten (neueste zuerst)")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_list)
    s = sub.add_parser("search", help="inhaltlich suchen")
    s.add_argument("query")
    s.add_argument("--limit", type=int, default=10)
    s.set_defaults(fn=cmd_search)
    s = sub.add_parser("show", help="vollständig anzeigen")
    s.add_argument("ids", nargs="+")
    s.set_defaults(fn=cmd_show)
    s = sub.add_parser("delete", help="gezielt löschen")
    s.add_argument("ids", nargs="+")
    s.add_argument("-y", "--yes", action="store_true", help="ohne Rückfrage")
    s.set_defaults(fn=cmd_delete)
    s = sub.add_parser("forget", help="alles zu einem Thema löschen (mit Rückfrage)")
    s.add_argument("query")
    s.set_defaults(fn=cmd_forget)
    s = sub.add_parser("clear", help="alles löschen (mit Backup)")
    s.set_defaults(fn=cmd_clear)
    s = sub.add_parser("purge", help="Reste gelöschter Erinnerungen endgültig entfernen")
    s.set_defaults(fn=cmd_purge)
    return p


def main():
    a = build_parser().parse_args()
    (a.fn if a.cmd else cmd_overview)(a)


if __name__ == "__main__":
    main()

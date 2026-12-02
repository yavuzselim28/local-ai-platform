#!/usr/bin/env python3
"""ai-stats — Auswertung der Router-Statistik (~/Library/Logs/qwen-router-stats.jsonl).

  ai-stats            letzte 7 Tage
  ai-stats --days 1   nur heute/letzte 24h
"""
import argparse, json, os, statistics, sys, time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from qwen.config import STATS_FILE as FILE  # noqa: E402
BOLD, DIM, RESET, CYAN, GREEN, YELLOW = "\033[1m", "\033[2m", "\033[0m", "\033[36m", "\033[32m", "\033[33m"


def main():
    p = argparse.ArgumentParser(prog="ai-stats", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=float, default=7)
    a = p.parse_args()
    since = time.time() - a.days * 86400
    if not os.path.exists(FILE):
        print(f"Noch keine Statistik ({FILE}). Sie entsteht, sobald der Router Anfragen bekommt.")
        return
    rows = []
    with open(FILE) as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("ts", 0) >= since:
                rows.append(r)
    reqs = [r for r in rows if r.get("event") == "request"]
    starts = [r for r in rows if r.get("event") == "coder_start"]
    stops = [r for r in rows if r.get("event") == "coder_stop"]

    print(f"{BOLD}ai-stats{RESET} — letzte {a.days:g} Tage, {len(reqs)} Anfragen\n")
    if not reqs:
        print("Keine Anfragen im Zeitraum.")
        return

    by_target = defaultdict(list)
    for r in reqs:
        by_target[r.get("target", "?")].append(r)
    print(f"{'Modell':8} {'Anfragen':>8} {'Ø Dauer':>9} {'Median':>8} {'max':>8} {'Ø Zeichen':>10}")
    for tgt, rs in sorted(by_target.items()):
        secs = [r.get("seconds", 0) for r in rs]
        chars = [r.get("chars", 0) for r in rs]
        color = CYAN if tgt == "daily" else GREEN
        print(f"{color}{tgt:8}{RESET} {len(rs):8} {statistics.mean(secs):8.1f}s {statistics.median(secs):7.1f}s "
              f"{max(secs):7.1f}s {statistics.mean(chars):10.0f}")

    how = Counter(r.get("how") for r in reqs)
    models = Counter(r.get("model") for r in reqs)
    print(f"\n{BOLD}Wie geroutet{RESET}: " + ", ".join(f"{k} {v}" for k, v in how.most_common()))
    print(f"{BOLD}Angefragte Modelle{RESET}: " + ", ".join(f"{k} {v}" for k, v in models.most_common()))

    loops = [r for r in reqs if r.get("loop_guard")]
    errors = [r for r in reqs if r.get("error") and r.get("error") != "client_closed"]
    closed = [r for r in reqs if r.get("error") == "client_closed"]
    stripped = [r for r in reqs if r.get("tools_stripped")]
    print(f"\n{BOLD}Schleifenschutz{RESET}: {len(loops)}× gegriffen"
          + (f" ({', '.join(time.strftime('%d.%m. %H:%M', time.localtime(r['ts'])) for r in loops[-5:])})" if loops else ""))
    print(f"{BOLD}Tools für Coder entfernt{RESET}: {len(stripped)}×   "
          f"{BOLD}Abgebrochen vom Client{RESET}: {len(closed)}×   {BOLD}Fehler{RESET}: {len(errors)}×")
    for r in errors[-3:]:
        print(f"  {YELLOW}{time.strftime('%d.%m. %H:%M', time.localtime(r['ts']))} {r.get('target')}: {r.get('error')}{RESET}")

    # nur Anfragen mit aktivem Gedächtnis (ohne Tests/Ops-Agenten mit X-Qwen-Memory: off)
    mem = [r for r in reqs if r.get("memory") == "on"]
    if mem:
        with_hits = [r for r in mem if r["memory_hits"]]
        print(f"{BOLD}Gedächtnis{RESET}: bei {len(with_hits)} von {len(mem)} Anfragen Erinnerungen genutzt "
              f"({sum(r['memory_hits'] for r in mem)} insgesamt), {sum(1 for r in mem if r.get('memory_saved'))} Chats abgelegt")

    # Coder-Ladezeiten (Start → Stop)
    loaded = 0.0
    open_start = None
    for r in sorted(starts + stops, key=lambda x: x["ts"]):
        if r["event"] == "coder_start":
            open_start = r["ts"]
        elif open_start is not None:
            loaded += r["ts"] - open_start
            open_start = None
    if open_start is not None:
        loaded += time.time() - open_start
    print(f"\n{BOLD}Coder bei Bedarf{RESET}: {len(starts)}× gestartet, {len(stops)}× entladen, "
          f"insgesamt {loaded / 3600:.1f} h geladen {DIM}(Rest der Zeit ~17–24 GB RAM frei){RESET}")


if __name__ == "__main__":
    main()

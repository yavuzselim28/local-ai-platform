#!/usr/bin/env python3
"""ai-stats — Auswertung der Gateway-Statistik (~/Library/Logs/ai-gateway-stats.jsonl).

  ai-stats            letzte 7 Tage
  ai-stats --days 1   nur heute/letzte 24h
"""
import argparse, json, os, statistics, sys, time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway.config import STATS_FILE as FILE  # noqa: E402
BOLD, DIM, RESET, CYAN, GREEN, YELLOW = "\033[1m", "\033[2m", "\033[0m", "\033[36m", "\033[32m", "\033[33m"


def pct(values, q):
    """q-quantile (0–1) without numpy; with few values the nearest value."""
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def print_first_token(reqs):
    """Time to first token — only your streamed chats (background tasks excluded), from arrival at the gateway.
    Preparation = memory recall + model start if needed; thinking = first token to first answer token."""
    rs = [r for r in reqs if r.get("ttft_s") is not None and r.get("how") != "aufgabe"]
    if not rs:
        print(f"\n{BOLD}Zeit bis zum ersten Wort{RESET}: {DIM}noch keine Messwerte (werden seit dem 04.12.2026 erfasst){RESET}")
        return
    print(f"\n{BOLD}Zeit bis zum ersten Wort{RESET} {DIM}(deine Chats, Median / 90 % schneller als){RESET}")
    print(f"{'Modell':8} {'Chats':>6} {'Vorbereitung':>14} {'erstes Zeichen':>16} {'erste Antwort':>15} {'davon Denken':>14}")
    by = defaultdict(list)
    for r in rs:
        by[r.get("target", "?")].append(r)
    for tgt, group in sorted(by.items()):
        def col(vals):
            return f"{statistics.median(vals):5.1f}s / {pct(vals, 0.9):4.1f}s" if vals else f"{'–':>13}"
        prep = [r["prep_s"] for r in group if r.get("prep_s") is not None]
        first = [r["ttft_s"] for r in group]
        ans = [r["answer_s"] for r in group if r.get("answer_s") is not None]
        think = [r["answer_s"] - r["ttft_s"] for r in group if r.get("answer_s") is not None]
        print(f"{tgt:8} {len(group):6} {col(prep):>14} {col(first):>16} {col(ans):>15} {col(think):>14}")
    tri = Counter(r["triage"] for r in reqs if r.get("triage"))
    if tri:
        print(f"{DIM}qwen-auto Selbsteinschätzung: {tri.get('direkt', 0)}× direkt, {tri.get('werkzeug', 0)}× gleich "
              f"gesucht, {tri.get('denken', 0)}× nachgedacht, {tri.get('netz', 0)}× vom Sicherheitsnetz umgeleitet{RESET}")
    capped = [r for r in reqs if r.get("think_capped")]
    if capped:
        print(f"{DIM}Denk-Budget gegriffen: {len(capped)}× (Denken abgebrochen, direkt geantwortet){RESET}")
    tasks = [r["deferred_s"] for r in reqs if r.get("deferred_s") is not None]
    held = [w for w in tasks if w > 2.0]   # more than the grace period (1.5 s) → a chat had priority
    if tasks:
        print(f"{DIM}Hintergrundaufgaben: {len(held)} von {len(tasks)} für einen Chat zurückgestellt"
              + (f", Median {statistics.median(held):.1f} s" if held else "") + f"{RESET}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai-stats", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=float, default=7, help="Zeitraum in Tagen (Standard 7)")
    return p


def main():
    a = build_parser().parse_args()
    since = time.time() - a.days * 86400
    if not os.path.exists(FILE):
        print(f"Noch keine Statistik ({FILE}). Sie entsteht, sobald das Gateway Anfragen bekommt.")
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
        color = CYAN if tgt == "daily" else YELLOW if tgt == "vision" else GREEN
        print(f"{color}{tgt:8}{RESET} {len(rs):8} {statistics.mean(secs):8.1f}s {statistics.median(secs):7.1f}s "
              f"{max(secs):7.1f}s {statistics.mean(chars):10.0f}")

    print_first_token(reqs)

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
    print(f"{BOLD}Tools entfernt (Coder/Bild){RESET}: {len(stripped)}×   "
          f"{BOLD}Abgebrochen vom Client{RESET}: {len(closed)}×   {BOLD}Fehler{RESET}: {len(errors)}×")
    for r in errors[-3:]:
        print(f"  {YELLOW}{time.strftime('%d.%m. %H:%M', time.localtime(r['ts']))} {r.get('target')}: {r.get('error')}{RESET}")

    # only requests with memory active (excluding tests/ops agents with X-Qwen-Memory: off)
    mem = [r for r in reqs if r.get("memory") == "on"]
    if mem:
        with_hits = [r for r in mem if r["memory_hits"]]
        print(f"{BOLD}Gedächtnis{RESET}: bei {len(with_hits)} von {len(mem)} Anfragen Erinnerungen genutzt "
              f"({sum(r['memory_hits'] for r in mem)} insgesamt), {sum(1 for r in mem if r.get('memory_saved'))} Chats abgelegt")

    # on-demand models: load periods (start → stop)
    print()
    for event, label, ram in (("coder", "Coder", "~17–24 GB"), ("vision", "Vision (Bilder)", "~16 GB")):
        starts = [r for r in rows if r.get("event") == f"{event}_start"]
        stops = [r for r in rows if r.get("event") == f"{event}_stop"]
        loaded, open_start = 0.0, None
        for r in sorted(starts + stops, key=lambda x: x["ts"]):
            if r["event"] == f"{event}_start":
                open_start = r["ts"]
            elif open_start is not None:
                loaded += r["ts"] - open_start
                open_start = None
        if open_start is not None:
            loaded += time.time() - open_start
        print(f"{BOLD}{label} bei Bedarf{RESET}: {len(starts)}× gestartet, {len(stops)}× entladen, "
              f"insgesamt {loaded / 3600:.1f} h geladen {DIM}(Rest der Zeit {ram} RAM frei){RESET}")

if __name__ == "__main__":
    main()

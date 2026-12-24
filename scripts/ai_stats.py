#!/usr/bin/env python3
"""ai-stats — evaluates the statistics of the gateway (~/Library/Logs/ai-gateway-stats.jsonl).

  ai-stats            last 7 days
  ai-stats --days 1   only today/the last 24 h
"""
import argparse, json, os, statistics, sys, time
from collections import Counter, defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway.config import STATS_FILE as FILE  # noqa: E402
from i18n import tr  # noqa: E402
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
        print(tr("\n{bold}Time to the first word{reset}: {dim}no measurements yet (recorded since 2026-12-04){reset}",
                 bold=BOLD, reset=RESET, dim=DIM))
        return
    print(tr("\n{bold}Time to the first word{reset} {dim}(your chats, median / 90 % faster than){reset}",
             bold=BOLD, reset=RESET, dim=DIM))
    print(f"{tr("Model"):8} {'Chats':>6} {tr("Preparation"):>14} {tr("first token"):>16} {tr("first answer"):>15} {tr("thinking"):>14}")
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
        print(tr("{dim}qwen-auto self-assessment: {direkt}× direct, {werkzeug}× searched right away, {denken}× thought "
                 "first, {netz}× redirected by the safety net{reset}",
                 dim=DIM, direkt=tri.get('direkt', 0), werkzeug=tri.get('werkzeug', 0), denken=tri.get('denken', 0), netz=tri.get('netz', 0), reset=RESET))
    capped = [r for r in reqs if r.get("think_capped")]
    if capped:
        print(tr("{dim}Thinking budget used up: {count}× (thinking stopped, answered directly){reset}",
                 dim=DIM, count=len(capped), reset=RESET))
    tasks = [r["deferred_s"] for r in reqs if r.get("deferred_s") is not None]
    held = [w for w in tasks if w > 2.0]   # more than the grace period (1.5 s) → a chat had priority
    if tasks:
        print(tr("{dim}Background tasks: {count} of {count2} held back for a chat",
                 dim=DIM, count=len(held), count2=len(tasks))
              + (tr(", median {statistics:.1f} s", statistics=statistics.median(held)) if held else "") + f"{RESET}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai-stats", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=float, default=7, help=tr("period in days (default 7)"))
    return p


def main():
    a = build_parser().parse_args()
    since = time.time() - a.days * 86400
    if not os.path.exists(FILE):
        print(tr("No statistics yet ({file}). They appear as soon as the gateway gets requests.", file=FILE))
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

    print(tr("{bold}ai-stats{reset} — last {days:g} days, {count} requests\n",
             bold=BOLD, reset=RESET, days=a.days, count=len(reqs)))
    if not reqs:
        print(tr("No requests in this period."))
        return

    by_target = defaultdict(list)
    for r in reqs:
        by_target[r.get("target", "?")].append(r)
    print(f"{tr("Model"):8} {tr("Requests"):>8} {tr("Ø time"):>9} {'Median':>8} {'max':>8} {tr("Ø chars"):>10}")
    for tgt, rs in sorted(by_target.items()):
        secs = [r.get("seconds", 0) for r in rs]
        chars = [r.get("chars", 0) for r in rs]
        color = CYAN if tgt == "daily" else YELLOW if tgt == "vision" else GREEN
        print(f"{color}{tgt:8}{RESET} {len(rs):8} {statistics.mean(secs):8.1f}s {statistics.median(secs):7.1f}s "
              f"{max(secs):7.1f}s {statistics.mean(chars):10.0f}")

    print_first_token(reqs)

    how = Counter(r.get("how") for r in reqs)
    models = Counter(r.get("model") for r in reqs)
    names = {"fest": tr("fixed"), "aufgabe": tr("task"), "bild": tr("image"), "recherche": tr("research")}   # as stored → as shown
    print(tr("\n{bold}How it was routed{reset}: ", bold=BOLD, reset=RESET) + ", ".join(f"{names.get(k, k)} {v}" for k, v in how.most_common()))
    print(tr("{bold}Requested models{reset}: ", bold=BOLD, reset=RESET) + ", ".join(f"{k} {v}" for k, v in models.most_common()))

    loops = [r for r in reqs if r.get("loop_guard")]
    errors = [r for r in reqs if r.get("error") and r.get("error") != "client_closed"]
    closed = [r for r in reqs if r.get("error") == "client_closed"]
    stripped = [r for r in reqs if r.get("tools_stripped")]
    print(tr("\n{bold}Loop guard{reset}: triggered {count}×", bold=BOLD, reset=RESET, count=len(loops))
          + (f" ({', '.join(time.strftime('%d.%m. %H:%M', time.localtime(r['ts'])) for r in loops[-5:])})" if loops else ""))
    print(tr("{bold}Tools removed (coder/image){reset}: {count}×   {bold}Closed by the client{reset}: {count2}×   "
             "{bold}Errors{reset}: {count3}×",
             bold=BOLD, reset=RESET, count=len(stripped), count2=len(closed), count3=len(errors)))
    for r in errors[-3:]:
        print(f"  {YELLOW}{time.strftime('%d.%m. %H:%M', time.localtime(r['ts']))} {r.get('target')}: {r.get('error')}{RESET}")

    # only requests with memory active (excluding tests/ops agents with X-Qwen-Memory: off)
    mem = [r for r in reqs if r.get("memory") == "on"]
    if mem:
        with_hits = [r for r in mem if r["memory_hits"]]
        print(tr("{bold}Memory{reset}: used in {count} of {count2} requests ({total} memories in total), {total2} chats "
                 "saved",
                 bold=BOLD, reset=RESET, count=len(with_hits), count2=len(mem), total=sum(r['memory_hits'] for r in mem), total2=sum(1 for r in mem if r.get('memory_saved'))))

    # on-demand models: load periods (start → stop)
    print()
    for event, label, ram in (("coder", "Coder", "~17–24 GB"), ("vision", tr("Vision (images)"), "~16 GB")):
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
        print(tr("{bold}{label} on demand{reset}: started {count}×, unloaded {count2}×, loaded for {loaded:.1f} h in "
                 "total {dim}({ram} RAM free the rest of the time){reset}",
                 bold=BOLD, label=label, reset=RESET, count=len(starts), count2=len(stops), loaded=loaded / 3600, dim=DIM, ram=ram))

if __name__ == "__main__":
    main()

"""Reporter: results → Markdown report + macOS notification, optionally with an AI summary.

The AI summary uses the local Daily model only if it is already running (no 16 GB load for
a report). It summarises only the measured results — the tables below remain the source of truth.
"""
from __future__ import annotations

import json
from datetime import datetime

from lib import ENVIRONMENT, FAIL, ICON, LEVEL_ORDER, OK, REPORT_DIR, WARN, Result, gateway_headers, http_json, notify

GATEWAY = "http://localhost:8083"
KIND_LABEL = {"patch": "Patch", "minor": "Nebenversion", "major": "Hauptversion", "unknown": "?"}


def to_markdown(results: list[Result], summary: str | None) -> str:
    level = max((r.level for r in results), key=LEVEL_ORDER.get, default=OK)
    lines = [f"# Ops-Bericht {datetime.now():%d.%m.%Y %H:%M} — {ICON[level]} {level.upper()}", ""]
    if summary:
        lines += ["## Zusammenfassung", "", summary.strip(), "", "_(KI-Zusammenfassung des lokalen Daily-Modells — "
                  "maßgeblich sind die Tabellen unten)_", ""]
    for r in results:
        if r.actions:
            lines += [f"## Aktionen ({r.agent})", ""] + [f"- {a}" for a in r.actions] + [""]
        if r.checks:
            lines += [f"## Prüfungen ({r.agent})", "", "| | Bereich | Prüfung | Ergebnis |", "|---|---|---|---|"]
            for c in sorted(r.checks, key=lambda c: -LEVEL_ORDER[c.level]):
                lines.append(f"| {ICON[c.level]} | {c.area} | {c.name} | {c.message.replace('|', '/')} |")
            lines.append("")
        if r.updates:
            lines += ["## Verfügbare Updates", "", "| Komponente | installiert | verfügbar | Art | Hinweis |",
                      "|---|---|---|---|---|"]
            for u in r.updates:
                lines.append(f"| {u.component} | {u.current} | {u.latest} | {KIND_LABEL.get(u.kind, u.kind)} | {u.note} |")
            lines.append("")
    return "\n".join(lines)


def ai_summary(results: list[Result]) -> str | None:
    health = http_json(f"{GATEWAY}/health", timeout=5)
    if not health or not health.get("daily"):
        return None
    facts = json.dumps([{"checks": [c.__dict__ for c in r.checks if c.level != OK],
                         "updates": [u.__dict__ for u in r.updates], "actions": r.actions} for r in results],
                       ensure_ascii=False)
    prompt = ("Du bist der Ops-Reporter für ein lokales Mac-Setup (Kubernetes in Docker Desktop, lokale "
              "KI-Modelle). Fasse die folgenden Messergebnisse in 2–4 kurzen deutschen Sätzen zusammen: "
              "Was ist wichtig, was sollte der Nutzer tun? Erfinde nichts, nenne nur, was in den Daten steht. "
              "\"actions\" hat der Agent bereits ausgeführt — nenne sie als erledigt, nie als Aufgabe für den Nutzer. "
              "Wenn nichts Auffälliges dabei ist, sag das in einem Satz.\n\nDaten (nur Auffälligkeiten):\n" + facts)
    resp = http_json(f"{GATEWAY}/v1/chat/completions", timeout=180, headers=gateway_headers(), data={
        "model": "qwen-daily", "max_tokens": 2000, "messages": [{"role": "user", "content": prompt}]})
    try:
        text = (resp["choices"][0]["message"]["content"] or "").strip()   # empty if the model only "thinks"
        return text.split("</think>")[-1].strip() or None
    except (TypeError, KeyError, IndexError, AttributeError):
        return None


def report(results: list[Result], use_ai: bool = True, send_notification: bool = True, name: str = "ops") -> str:
    summary = ai_summary(results) if use_ai else None
    md = to_markdown(results, summary)
    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = REPORT_DIR / f"{datetime.now():%Y-%m-%d_%H%M}-{name}.md"
    path.write_text(md)
    (REPORT_DIR / "latest.md").write_text(md)
    if send_notification:
        checks = [c for r in results for c in r.checks]
        fails = [c for c in checks if c.level == FAIL]
        warns = [c for c in checks if c.level == WARN]
        updates = sum(len(r.updates) for r in results)
        actions = sum(len(r.actions) for r in results)
        if fails:
            title, msg = "Ops: ❌ Handlungsbedarf", "; ".join(f"{c.name}: {c.message}" for c in fails)
        elif warns:
            title, msg = f"Ops: ⚠️ {len(warns)} Warnung(en)", "; ".join(f"{c.name}: {c.message}" for c in warns)
        else:
            title, msg = "Ops: ✅ alles in Ordnung", "Keine Auffälligkeiten."
        extra = ", ".join(x for x in (f"{actions} Aktion(en)" if actions else "",
                                      f"{updates} Update(s) verfügbar" if updates else "") if x)
        if ENVIRONMENT.name != "dev":
            title = title.replace("Ops:", f"Ops {ENVIRONMENT.name}:")
        notify(title, msg, subtitle=extra)
    return str(path)

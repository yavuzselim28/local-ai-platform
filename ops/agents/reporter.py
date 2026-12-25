"""Reporter: results → Markdown report + macOS notification, optionally with an AI summary.

The AI summary uses the local Daily model only if it is already running (no 16 GB load for
a report). It summarises only the measured results — the tables below remain the source of truth.
"""
from __future__ import annotations

import json
from datetime import datetime

from lib import ENVIRONMENT, FAIL, ICON, LEVEL_ORDER, OK, REPORT_DIR, WARN, Result, gateway_headers, http_json, notify
from i18n import tr  # noqa: E402

GATEWAY = "http://localhost:8083"
KIND_LABEL = {"patch": "Patch", "minor": tr("minor version"), "major": tr("major version"), "unknown": "?"}


def to_markdown(results: list[Result], summary: str | None) -> str:
    level = max((r.level for r in results), key=LEVEL_ORDER.get, default=OK)
    lines = [tr("# Ops report {datetime:%Y-%m-%d %H:%M} — {icon} {level}", datetime=datetime.now(), icon=ICON[level], level=level.upper()), ""]
    if summary:
        lines += [tr("## Summary"), "", summary.strip(), "", tr("_(AI summary by the local Daily model — the tables below are what "
                                                     "counts)_"), ""]
    for r in results:
        if r.actions:
            lines += [tr("## Actions ({agent})", agent=r.agent), ""] + [f"- {a}" for a in r.actions] + [""]
        if r.checks:
            lines += [tr("## Checks ({agent})", agent=r.agent), "", tr("| | Area | Check | Result |"), "|---|---|---|---|"]
            for c in sorted(r.checks, key=lambda c: -LEVEL_ORDER[c.level]):
                lines.append(f"| {ICON[c.level]} | {c.area} | {c.name} | {c.message.replace('|', '/')} |")
            lines.append("")
        if r.updates:
            lines += [tr("## Available updates"), "", tr("| Component | installed | available | Kind | Note |"),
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
    prompt = (tr("You are the ops reporter for a local Mac setup (Kubernetes in Docker Desktop, local AI models). "
                 "Summarise the following results in 2–4 short English sentences: what matters, what should the user do? "
                 "Invent nothing, mention only what is in the data. \"actions\" were already carried out by the agent — "
                 "report them as done, never as a task for the user. If there is nothing notable, say so in one "
                 "sentence.\n\nData (only what is notable):\n") + facts)
    resp = http_json(f"{GATEWAY}/v1/chat/completions", timeout=180, headers={**gateway_headers(), "X-Qwen-Activity": "report"}, data={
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
            title, msg = tr("Ops: ❌ action needed"), "; ".join(f"{c.name}: {c.message}" for c in fails)
        elif warns:
            title, msg = tr("Ops: ⚠️ {count} warning(s)", count=len(warns)), "; ".join(f"{c.name}: {c.message}" for c in warns)
        else:
            title, msg = tr("Ops: ✅ all fine"), tr("Nothing notable.")
        extra = ", ".join(x for x in (tr("{actions} action(s)", actions=actions) if actions else "",
                                      tr("{updates} update(s) available", updates=updates) if updates else "") if x)
        if ENVIRONMENT.name != "dev":
            title = title.replace("Ops:", f"Ops {ENVIRONMENT.name}:")
        notify(title, msg, subtitle=extra)
    return str(path)

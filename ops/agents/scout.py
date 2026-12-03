"""Release-Scout: liest Release Notes verfügbarer Updates und schätzt ein: Sicherheitsupdate? Breaking Changes?

Quelle: GitHub-Releases aller Versionen zwischen installiert und neuest. Bewertung durch das lokale
Daily-Modell (nur wenn es schon läuft), sonst Stichwortsuche. Bewertungen werden pro Komponente+Version
gecacht (ops/state/scout.json), damit tägliche Läufe nicht immer wieder dieselben Notes lesen.
Ein Fehler hier ist harmlos: der Scout entscheidet nichts, er informiert nur.
"""
from __future__ import annotations

import json
import re

from lib import INFO, NO_MEMORY, WARN, Result, Update, http_json, load_state, parse_version, run, save_state

ROUTER = "http://localhost:8083"
# Komponente → (GitHub-Repo, Tag-Präfix)
SOURCES = {
    "Open WebUI": ("open-webui/open-webui", "v"),
    "ArgoCD": ("argoproj/argo-cd", "v"),
    "ingress-nginx": ("kubernetes/ingress-nginx", "controller-v"),
    "mlx-lm (Modell-Server)": ("ml-explore/mlx-lm", "v"),
    "MemPalace (Gedächtnis)": ("MemPalace/mempalace", "v"),
}
MAX_NOTES_CHARS = 12_000
SECURITY_WORDS = re.compile(r"\b(CVE-\d{4}-\d+|security|vulnerab\w*|GHSA-[\w-]+|exploit|XSS|RCE|injection)\b", re.I)
BREAKING_WORDS = re.compile(r"\b(breaking|BREAKING CHANGE|removed|deprecat\w*|migration required|incompatib\w*)\b", re.I)


def release_notes(repo: str, prefix: str, current: str, latest: str) -> str:
    rc, out = run(["gh", "api", f"repos/{repo}/releases?per_page=50", "--jq",
                   "[.[] | select(.draft == false and .prerelease == false) | {tag: .tag_name, body: .body}]"], timeout=30, stderr=False)
    try:
        releases = json.loads(out) if rc == 0 else []
    except ValueError:
        return ""
    cur, lat = parse_version(current), parse_version(latest)
    parts = []
    for rel in releases:
        if not rel["tag"].startswith(prefix):
            continue
        v = parse_version(rel["tag"])
        if v and cur and lat and cur < v <= lat:
            parts.append(f"## {rel['tag']}\n{(rel.get('body') or '')[:3000]}")
    return "\n\n".join(parts)[:MAX_NOTES_CHARS]


def heuristic(notes: str) -> dict:
    sec = sorted(set(m.group(0) for m in SECURITY_WORDS.finditer(notes)))[:5]
    brk = bool(BREAKING_WORDS.search(notes))
    parts = []
    if sec:
        parts.append("Hinweise auf Sicherheitsthemen: " + ", ".join(sec) + ".")
    if brk:
        parts.append("Release Notes erwähnen Breaking Changes/Entfernungen.")
    return {"security": bool(sec), "breaking": brk, "source": "Stichwortsuche",
            "summary": " ".join(parts) or "keine Auffälligkeiten"}


def ai_assessment(component: str, update: Update, notes: str) -> dict | None:
    if not (http_json(f"{ROUTER}/health", timeout=5) or {}).get("daily"):
        return None
    prompt = (f"Du bist Release-Scout. Komponente: {component}, Update {update.current} → {update.latest}. "
              "Lies die Release Notes und antworte NUR mit JSON in genau diesem Format: "
              '{"security": true/false, "breaking": true/false, "summary": "max. 2 deutsche Sätze: was ist '
              'wichtig für einen lokalen Einzelnutzer?"}. security=true nur bei behobenen Sicherheitslücken '
              "(CVE, Vulnerability, Security Fix). breaking=true nur, wenn Nutzer etwas anpassen müssen. "
              "Erfinde nichts.\n\nRelease Notes:\n" + notes)
    resp = http_json(f"{ROUTER}/v1/chat/completions", timeout=300, headers=NO_MEMORY, data={
        "model": "qwen-daily", "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]})
    try:
        text = resp["choices"][0]["message"]["content"].split("</think>")[-1]
        data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        return {"security": bool(data.get("security")), "breaking": bool(data.get("breaking")),
                "summary": str(data.get("summary", "")).strip(), "source": "Daily-Modell"}
    except (TypeError, KeyError, IndexError, AttributeError, ValueError):
        return None


def run_scout(updates: list[Update], use_ai: bool = True) -> Result:
    r = Result(agent="scout")
    cache = load_state("scout")
    for u in updates:
        src = SOURCES.get(u.component)
        if not src:
            continue
        key = f"{u.component}|{u.current}|{u.latest}"
        if key not in cache:
            notes = release_notes(*src, u.current, u.latest)
            if not notes:
                continue
            cache[key] = (ai_assessment(u.component, u, notes) if use_ai else None) or heuristic(notes)
        a = cache[key]
        flags = [x for x, on in (("🔒 Sicherheitsupdate", a["security"]), ("⚠️ Breaking Changes", a["breaking"])) if on]
        level = WARN if a["security"] else INFO
        r.add("Release-Scout", f"{u.component} {u.current}→{u.latest}", level,
              f"{' · '.join(flags) + ' — ' if flags else ''}{a['summary']} ({a['source']})")
    save_state("scout", cache)
    return r

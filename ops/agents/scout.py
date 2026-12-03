"""Release-Scout: liest Release Notes verfügbarer Updates und schätzt ein: Sicherheitsupdate? Breaking Changes?

Quelle: GitHub-Releases aller Versionen zwischen installiert und neuest. Bewertung durch das lokale
Daily-Modell (nur wenn es läuft), sonst Stichwortsuche. Das Modell bekommt zusätzlich die tatsächlich
genutzte Konfiguration (z.B. Ingress-Annotations) und beurteilt, ob Breaking Changes DIESES Setup betreffen.

Gecacht (ops/state/scout.json) werden nur Modell-Bewertungen — eine Stichwortsuche ist vorläufig und wird
neu bewertet, sobald das Modell läuft. Bei Neben-/Hauptversionen sagt die Stichwortsuche ehrlich
"nicht vom Modell geprüft" statt "keine Auffälligkeiten".

Der Patch-Agent nutzt assess() + auto_ok(): Neben-/Hauptversionen werden nur automatisch eingespielt, wenn das
Modell die Notes gelesen hat und nichts dieses Setup betrifft — sonst warten sie auf "ops approve".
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
CACHE_VERSION = "v3"   # v3: mit affects_setup + .0-Releases priorisiert; ältere Einträge werden neu bewertet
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
    if not cur or not lat:
        return ""
    picked = []
    for rel in releases:
        v = parse_version(rel["tag"]) if rel["tag"].startswith(prefix) else None
        if not v or not cur < v <= lat:
            continue
        # Bei Sprüngen zählen die .0-Releases jeder Nebenversion (dort stehen Breaking Changes) und die Patches
        # der Zielversion — Backports älterer Zweige (z.B. 1.13.9 auf dem Weg 1.12→1.15) verdrängen sonst
        # die wichtigen Notes aus dem Zeichenbudget.
        same_line = v[:2] == cur[:2] or v[:2] == lat[:2]
        if same_line or (len(v) > 2 and v[2] == 0):
            picked.append((v, rel))
    parts = [f"## {rel['tag']}\n{(rel.get('body') or '')[:3000]}" for v, rel in sorted(picked, key=lambda x: x[0])]
    return "\n\n".join(parts)[:MAX_NOTES_CHARS]


def heuristic(notes: str, kind: str = "patch") -> dict:
    sec = sorted(set(m.group(0) for m in SECURITY_WORDS.finditer(notes)))[:5]
    brk = bool(BREAKING_WORDS.search(notes))
    parts = []
    if sec:
        parts.append("Hinweise auf Sicherheitsthemen: " + ", ".join(sec) + ".")
    if brk:
        parts.append("Release Notes erwähnen Breaking Changes/Entfernungen.")
    if not parts:   # bei Sprüngen über Neben-/Hauptversionen sagt "keine Treffer" fast nichts aus
        parts.append("nicht vom Modell geprüft, Stichwortsuche ohne Treffer" if kind in ("minor", "major")
                     else "keine Auffälligkeiten")
    return {"security": bool(sec), "breaking": brk, "affects_setup": None, "source": "Stichwortsuche",
            "summary": " ".join(parts)}


def model_ready() -> bool:
    return bool((http_json(f"{ROUTER}/health", timeout=5) or {}).get("daily"))


def _keys(ns: str, cm: str) -> list[str]:
    rc, out = run(["kubectl", "get", "configmap", "-n", ns, cm, "-o", "json"], timeout=15, stderr=False)
    try:
        return sorted((json.loads(out).get("data") or {}).keys()) if rc == 0 else []
    except ValueError:
        return []


def setup_context(component: str) -> str:
    """Was von der Komponente tatsächlich genutzt wird — damit das Modell Breaking Changes gegen DIESES Setup prüft."""
    rc, ver = run(["kubectl", "version", "-o", "json"], timeout=15, stderr=False)
    try:
        k8s = json.loads(ver)["serverVersion"]["gitVersion"] if rc == 0 else "?"
    except (ValueError, KeyError):
        k8s = "?"
    lines = [f"Lokaler Einzelnutzer-Cluster (Docker Desktop), Kubernetes {k8s}."]
    if component == "ingress-nginx":
        rc, out = run(["kubectl", "get", "ingress", "-A", "-o", "json"], timeout=15, stderr=False)
        try:
            items = json.loads(out)["items"] if rc == 0 else []
        except (ValueError, KeyError):
            items = []
        annotations = sorted({a for i in items for a in (i["metadata"].get("annotations") or {})
                              if "nginx" in a})
        lines += [f"Installiert aus dem statischen Manifest (provider/cloud), {len(items)} Ingress-Objekt(e).",
                  "Genutzte Ingress-Annotations: " + (", ".join(annotations) or "keine"),
                  "Controller-ConfigMap-Schlüssel: " + (", ".join(_keys("ingress-nginx", "ingress-nginx-controller"))
                                                         or "keine (Standardwerte)")]
    elif component == "ArgoCD":
        rc, out = run(["kubectl", "get", "applications", "-n", "argocd", "-o", "name"], timeout=15)
        lines += ["Installiert aus manifests/install.yaml (ohne HA), "
                  f"{len(out.split()) if rc == 0 else '?'} Application(s).",
                  "argocd-cm-Schlüssel: " + (", ".join(_keys("argocd", "argocd-cm")) or "keine"),
                  "argocd-cmd-params-cm-Schlüssel: " + (", ".join(_keys("argocd", "argocd-cmd-params-cm")) or "keine")]
    return "\n".join(lines)


def ai_assessment(component: str, update: Update, notes: str, setup: str = "") -> dict | None:
    if not model_ready():
        return None
    prompt = (f"Du bist Release-Scout. Komponente: {component}, Update {update.current} → {update.latest} "
              f"({update.kind}). Lies die Release Notes und antworte NUR mit JSON in genau diesem Format: "
              '{"security": true/false, "breaking": true/false, "affects_setup": true/false, '
              '"summary": "max. 2 deutsche Sätze: was ist wichtig für dieses Setup?"}. '
              "security=true nur bei behobenen Sicherheitslücken (CVE, Vulnerability, Security Fix). "
              "breaking=true, wenn irgendetwas entfernt oder inkompatibel geändert wurde. "
              "affects_setup=true, wenn eine dieser Änderungen das unten beschriebene Setup betrifft "
              "(genutzte Annotation/Option entfernt oder geändert, Kubernetes-Version nicht mehr unterstützt, "
              "manuelle Migration nötig) ODER wenn du es aus den Notes nicht sicher ausschließen kannst. "
              "Erfinde nichts.\n\nSetup:\n" + (setup or "Lokaler Einzelnutzer-Mac.") +
              "\n\nRelease Notes:\n" + notes)
    resp = http_json(f"{ROUTER}/v1/chat/completions", timeout=300, headers=NO_MEMORY, data={
        "model": "qwen-daily", "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]})
    try:
        text = resp["choices"][0]["message"]["content"].split("</think>")[-1]
        data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        return {"security": bool(data.get("security")), "breaking": bool(data.get("breaking")),
                # fehlt das Feld, gilt es als "betroffen" — im Zweifel fragen statt automatisch einspielen
                "affects_setup": bool(data.get("affects_setup", True)),
                "summary": str(data.get("summary", "")).strip(), "source": "Daily-Modell"}
    except (TypeError, KeyError, IndexError, AttributeError, ValueError):
        return None


def assess(u: Update, use_ai: bool = True) -> dict | None:
    """Bewertung eines Updates: aus dem Cache (nur Modell-Bewertungen), sonst neu. None = keine Release Notes."""
    src = SOURCES.get(u.component)
    if not src:
        return None
    cache = load_state("scout")
    key = f"{CACHE_VERSION}|{u.component}|{u.current}|{u.latest}"
    if key in cache:
        return cache[key]
    notes = release_notes(*src, u.current, u.latest)
    if not notes:
        return None
    a = ai_assessment(u.component, u, notes, setup_context(u.component)) if use_ai else None
    if a:
        cache[key] = a
        save_state("scout", cache)
        return a
    return heuristic(notes, u.kind)


def auto_ok(a: dict | None) -> bool:
    """Darf eine Neben-/Hauptversion ohne Rückfrage eingespielt werden?"""
    return bool(a) and a.get("source") == "Daily-Modell" and a.get("affects_setup") is False


def run_scout(updates: list[Update], use_ai: bool = True) -> Result:
    r = Result(agent="scout")
    for u in updates:
        a = assess(u, use_ai)
        if not a:
            continue
        flags = [x for x, on in (("🔒 Sicherheitsupdate", a["security"]), ("⚠️ Breaking Changes", a["breaking"]),
                                 ("🎯 betrifft dein Setup", a.get("affects_setup"))) if on]
        level = WARN if a["security"] else INFO
        r.add("Release-Scout", f"{u.component} {u.current}→{u.latest}", level,
              f"{' · '.join(flags) + ' — ' if flags else ''}{a['summary']} ({a['source']})")
    return r

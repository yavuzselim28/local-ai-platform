"""Release scout: reads release notes of available updates and assesses: security update? Breaking changes?

Source: GitHub releases of all versions between installed and newest. Assessed by the local Daily model
(only if running), otherwise keyword search. The model also gets the configuration actually in use
(e.g. ingress annotations) and judges whether breaking changes affect THIS setup.

Only model assessments are cached (ops/state/scout.json) — a keyword search is provisional and is
re-assessed as soon as the model runs. For minor/major versions the keyword search honestly says
"not checked by the model" instead of "nothing notable".

The patch agent uses assess() + auto_ok(): minor/major versions are only applied automatically if the
model read the notes and nothing affects this setup — otherwise they wait for "ops approve".
"""
from __future__ import annotations

import hashlib
import json
import re

from lib import ENVIRONMENT, INFO, WARN, Result, Update, gateway_headers, http_json, load_state, parse_version, run, save_state

GATEWAY = "http://localhost:8083"
# component → (GitHub repo, tag prefix)
SOURCES = {
    "Open WebUI": ("open-webui/open-webui", "v"),
    "ArgoCD": ("argoproj/argo-cd", "v"),
    "ingress-nginx": ("kubernetes/ingress-nginx", "controller-v"),
    "mlx-lm (Modell-Server)": ("ml-explore/mlx-lm", "v"),
    "MemPalace (Gedächtnis)": ("MemPalace/mempalace", "v"),
}
MAX_NOTES_CHARS, MAX_RELEASE_CHARS, MAX_RELEASES = 48_000, 15_000, 50
CACHE_VERSION = "v4"   # v4: never from incomplete notes, key with the setup; older entries are re-assessed
CUT = "[… hier fehlen Release Notes …]"      # in the notes: something was left out, so no automatic update
UNKNOWN = "NICHT ERMITTELBAR"                 # in the setup: a query failed, so no automatic update either
SECURITY_WORDS = re.compile(r"\b(CVE-\d{4}-\d+|security|vulnerab\w*|GHSA-[\w-]+|exploit|XSS|RCE|injection)\b", re.I)
BREAKING_WORDS = re.compile(r"\b(breaking|BREAKING CHANGE|removed|deprecat\w*|migration required|incompatib\w*)\b", re.I)


def release_notes(repo: str, prefix: str, current: str, latest: str) -> str:
    rc, out = run(["gh", "api", f"repos/{repo}/releases?per_page={MAX_RELEASES}", "--jq",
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
        # For jumps, the .0 releases of every minor version count (that's where breaking changes are) plus the patches
        # of the target version — backports of older branches (e.g. 1.13.9 on the way 1.12→1.15) would otherwise push
        # the important notes out of the character budget.
        same_line = v[:2] == cur[:2] or v[:2] == lat[:2]
        if same_line or (len(v) > 2 and v[2] == 0):
            picked.append((v, rel))
    if not picked:
        return ""
    cut = lambda text, limit: text if len(text) <= limit else f"{text[:limit]}\n{CUT}"  # noqa: E731
    notes = cut("\n\n".join(f"## {rel['tag']}\n{cut(rel.get('body') or '', MAX_RELEASE_CHARS)}"
                            for v, rel in sorted(picked, key=lambda x: x[0])), MAX_NOTES_CHARS)
    seen = [v for rel in releases if rel["tag"].startswith(prefix) and (v := parse_version(rel["tag"]))]
    there = {v for v, _ in picked}
    last = {major: max([v[1] for v in seen if v[0] == major and cur < v <= lat], default=0) for major in range(cur[0], lat[0] + 1)}
    steps = [(major, n) for major in last      # every minor version on the way, of every major version
             for n in range(cur[1] + 1 if major == cur[0] else 0, last[major] + 1)]
    # target missing, notes empty, a version on the way missing, or the list does not reach back far enough
    if (lat not in there or any(not (rel.get("body") or "").strip() for _, rel in picked) or min(seen) > cur
            or any(step not in {v[:2] for v in there} for step in steps)):
        notes += f"\n{CUT}"
    return notes


def heuristic(notes: str, kind: str = "patch") -> dict:
    sec = sorted(set(m.group(0) for m in SECURITY_WORDS.finditer(notes)))[:5]
    brk = bool(BREAKING_WORDS.search(notes))
    parts = []
    if sec:
        parts.append("Hinweise auf Sicherheitsthemen: " + ", ".join(sec) + ".")
    if brk:
        parts.append("Release Notes erwähnen Breaking Changes/Entfernungen.")
    if not parts:   # for jumps across minor/major versions "no hits" says almost nothing
        parts.append("nicht vom Modell geprüft, Stichwortsuche ohne Treffer" if kind in ("minor", "major")
                     else "keine Auffälligkeiten")
    return {"security": bool(sec), "breaking": brk, "affects_setup": None, "source": "Stichwortsuche",
            "summary": " ".join(parts)}


def model_ready() -> bool:
    return bool((http_json(f"{GATEWAY}/health", timeout=5) or {}).get("daily"))


def _keys(ns: str, cm: str, none: str) -> str:
    rc, out = run(["kubectl", "get", "configmap", "-n", ns, cm, "-o", "json"], timeout=15, stderr=False)
    try:
        return ", ".join(sorted(json.loads(out).get("data") or {})) or none if rc == 0 else UNKNOWN
    except (ValueError, AttributeError):
        return UNKNOWN


def setup_context(component: str) -> str:
    """What of the component is actually used — so the model checks breaking changes against THIS setup."""
    rc, ver = run(["kubectl", "version", "-o", "json"], timeout=15, stderr=False)
    try:
        k8s = json.loads(ver)["serverVersion"]["gitVersion"] if rc == 0 else UNKNOWN
    except (ValueError, KeyError):
        k8s = UNKNOWN
    lines = [f"Lokaler Einzelnutzer-Cluster (Docker Desktop), Kubernetes {k8s}."]
    if component == "ingress-nginx":
        rc, out = run(["kubectl", "get", "ingress", "-A", "-o", "json"], timeout=15, stderr=False)
        try:
            items = json.loads(out)["items"] if rc == 0 else None
        except (ValueError, KeyError):
            items = None
        annotations = sorted({a for i in items or [] for a in (i["metadata"].get("annotations") or {})
                              if "nginx" in a})
        lines += [f"Installiert aus dem statischen Manifest (provider/{ENVIRONMENT.ingress}), {UNKNOWN if items is None else len(items)} Ingress-Objekt(e).",
                  "Genutzte Ingress-Annotations: " + (", ".join(annotations) or "keine"),
                  "Controller-ConfigMap-Schlüssel: " + _keys("ingress-nginx", "ingress-nginx-controller", "keine (Standardwerte)")]
    elif component == "ArgoCD":
        rc, out = run(["kubectl", "get", "applications", "-n", "argocd", "-o", "name"], timeout=15)
        lines += ["Installiert aus manifests/install.yaml (ohne HA), "
                  f"{len(out.split()) if rc == 0 else UNKNOWN} Application(s).",
                  "argocd-cm-Schlüssel: " + _keys("argocd", "argocd-cm", "keine"),
                  "argocd-cmd-params-cm-Schlüssel: " + _keys("argocd", "argocd-cmd-params-cm", "keine")]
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
    resp = http_json(f"{GATEWAY}/v1/chat/completions", timeout=300, headers=gateway_headers(), data={
        "model": "qwen-daily", "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]})
    try:
        text = resp["choices"][0]["message"]["content"].split("</think>")[-1]
        data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        return {"security": bool(data.get("security")), "breaking": bool(data.get("breaking")),
                # if the field is missing it counts as "affected" — when in doubt ask instead of applying automatically
                "affects_setup": data.get("affects_setup") is not False,
                "summary": str(data.get("summary", "")).strip(), "source": "Daily-Modell"}
    except (TypeError, KeyError, IndexError, AttributeError, ValueError):
        return None


def cached(component: str, current: str, latest: str, setup: str) -> tuple[str, dict | None]:
    """(key, earlier model assessment). The setup is part of the key: a changed one needs a new assessment."""
    key = f"{CACHE_VERSION}|{component}|{current}|{latest}|{hashlib.sha256(setup.encode()).hexdigest()[:12]}"
    return key, load_state("scout").get(key)


def assess(u: Update, use_ai: bool = True) -> dict | None:
    """Assessment of an update: from the cache (model assessments only), otherwise fresh. None = no release notes."""
    src = SOURCES.get(u.component)
    if not src:
        return None
    setup = setup_context(u.component)
    key, known = cached(u.component, u.current, u.latest, setup)
    if known:
        return known
    notes = release_notes(*src, u.current, u.latest)
    if not notes:
        return None
    a = ai_assessment(u.component, u, notes, setup) if use_ai else None
    if a and (CUT in notes or UNKNOWN in setup):       # a "does not affect you" would be a guess
        what = "Release Notes" if CUT in notes else "Setup"
        a = {**a, "affects_setup": True, "summary": f"{what} nur unvollständig lesbar, bitte selbst prüfen. {a['summary']}"}
    if a:
        if UNKNOWN not in setup and CUT not in notes:       # may be complete next time
            save_state("scout", {**load_state("scout"), key: a})
        return a
    return heuristic(notes, u.kind)


def auto_ok(a: dict | None) -> bool:
    """May a minor/major version be applied without asking?"""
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

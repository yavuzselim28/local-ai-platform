"""Release scout: reads release notes of available updates and assesses: security update? Breaking changes?

Source: GitHub releases of all versions between installed and newest. Assessed by the local Daily model
(only if running), otherwise keyword search. The model also gets the configuration actually in use
(e.g. kinds of the Gateway API) and judges whether breaking changes affect THIS setup.

Only model assessments are cached (ops/state/scout.json) — a keyword search is provisional and is
re-assessed as soon as the model runs. For minor/major versions the keyword search honestly says
"not checked by the model" instead of "nothing notable".

The patch agent uses assess() + auto_ok(): minor/major versions are only applied automatically if the
model read the notes and nothing affects this setup — otherwise they wait for "ai ops approve".
"""
from __future__ import annotations

import hashlib
import json
import re

from lib import INFO, WARN, Result, Update, gateway_headers, http_json, load_state, parse_version, run, save_state
from i18n import N_, lang, tr

GATEWAY = "http://localhost:8083"
# component → (GitHub repo, tag prefix)
SOURCES = {
    "Open WebUI": ("open-webui/open-webui", "v"),
    "ArgoCD": ("argoproj/argo-cd", "v"),
    "Envoy Gateway": ("envoyproxy/gateway", "v"),
    "mlx-lm": ("ml-explore/mlx-lm", "v"),
    "MemPalace": ("MemPalace/mempalace", "v"),
}
MAX_NOTES_CHARS, MAX_RELEASE_CHARS, MAX_RELEASES = 48_000, 15_000, 50
CACHE_VERSION = "v5"   # v5: names of the sources in English; v4: never from incomplete notes, key with the setup; older entries are re-assessed
DAILY = N_("daily model")            # source of an assessment: only this one allows an automatic update
CUT = "[… release notes are missing here …]"      # in the notes: something was left out, so no automatic update
UNKNOWN = "CANNOT BE DETERMINED"               # in the setup: a query failed, so no automatic update either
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
        parts.append(tr("Mentions of security topics: ") + ", ".join(sec) + ".")
    if brk:
        parts.append(tr("The release notes mention breaking changes/removals."))
    if not parts:   # for jumps across minor/major versions "no hits" says almost nothing
        parts.append(tr("not checked by the model, keyword search without a match") if kind in ("minor", "major")
                     else tr("nothing notable"))
    return {"security": bool(sec), "breaking": brk, "affects_setup": None, "source": N_("keyword search"),
            "summary": " ".join(parts)}


def model_ready() -> bool:
    return bool((http_json(f"{GATEWAY}/health", timeout=5) or {}).get("daily"))


def _keys(ns: str, cm: str, none: str) -> str:
    rc, out = run(["kubectl", "get", "configmap", "-n", ns, cm, "-o", "json"], timeout=15, stderr=False)
    try:
        return ", ".join(sorted(json.loads(out).get("data") or {})) or none if rc == 0 else UNKNOWN
    except (ValueError, AttributeError):
        return UNKNOWN


def _gateway_objects() -> str:
    """Every object of the Gateway API and Envoy Gateway, whatever kind: also a policy somebody added by hand."""
    kinds = []
    for group in ("gateway.networking.k8s.io", "gateway.envoyproxy.io"):
        rc, out = run(["kubectl", "api-resources", f"--api-group={group}", "--verbs=list", "-o", "name"], timeout=15, stderr=False)
        if rc or not out.split():
            return UNKNOWN
        kinds += out.split()
    rc, out = run(["kubectl", "api-resources", "--api-group=gateway.networking.x-k8s.io", "--verbs=list", "-o", "name"], timeout=15, stderr=False)
    if rc:
        return UNKNOWN
    kinds += out.split()        # experimental kinds, need not be there
    rc, out = run(["kubectl", "get", ",".join(kinds), "-A", "-o", "json"], timeout=30, stderr=False)
    try:
        used = sorted(f"{i['kind']} ({i['apiVersion']}) {json.dumps(i['spec'], sort_keys=True)}" for i in json.loads(out)["items"]) if rc == 0 else [UNKNOWN]
    except (ValueError, KeyError, TypeError):
        used = [UNKNOWN]
    return "; ".join(used) or "none"


def setup_context(component: str) -> str:
    """What of the component is actually used — so the model checks breaking changes against THIS setup."""
    rc, ver = run(["kubectl", "version", "-o", "json"], timeout=15, stderr=False)
    try:
        k8s = json.loads(ver)["serverVersion"]["gitVersion"] if rc == 0 else UNKNOWN
    except (ValueError, KeyError):
        k8s = UNKNOWN
    lines = [f"Local single-user cluster (Docker Desktop), Kubernetes {k8s}."]
    if component == "Envoy Gateway":
        lines += ["Installed from the static install.yaml, which includes the CRDs of the Gateway API.",
                  "All objects in use, complete: " + _gateway_objects()]
    elif component == "ArgoCD":
        rc, out = run(["kubectl", "get", "applications", "-n", "argocd", "-o", "name"], timeout=15)
        lines += [f"Installed from manifests/install.yaml (without HA), {len(out.split()) if rc == 0 else UNKNOWN} application(s).",
                  "argocd-cm keys: " + _keys("argocd", "argocd-cm", "none"),
                  "argocd-cmd-params-cm keys: " + _keys("argocd", "argocd-cmd-params-cm", "none")]
    return "\n".join(lines)


def ai_assessment(component: str, update: Update, notes: str, setup: str = "") -> dict | None:
    if not model_ready():
        return None
    prompt = (tr("You are a release scout. Component: {component}, update {current} → {latest} ({kind}). Read the release "
                 "notes and answer ONLY with JSON in exactly this format: {{\"security\": true/false, \"breaking\": "
                 "true/false, \"affects_setup\": true/false, \"summary\": \"max. 2 English sentences: what matters for this "
                 "setup?\"}}. security=true only for fixed security holes (CVE, vulnerability, security fix). "
                 "breaking=true if anything was removed or changed incompatibly. affects_setup=true if one of these "
                 "changes affects the setup described below (an annotation/option in use removed or changed, Kubernetes "
                 "version no longer supported, manual migration needed) OR if you cannot rule it out for sure from the "
                 "notes. Invent nothing.\n\nSetup:\n",
                 component=component, current=update.current, latest=update.latest, kind=update.kind) + (setup or "Local single-user Mac.") +
              "\n\nRelease Notes:\n" + notes)
    resp = http_json(f"{GATEWAY}/v1/chat/completions", timeout=300, headers={**gateway_headers(), "X-Qwen-Activity": "scout"}, data={
        "model": "qwen-daily", "max_tokens": 4000, "messages": [{"role": "user", "content": prompt}]})
    try:
        text = resp["choices"][0]["message"]["content"].split("</think>")[-1]
        data = json.loads(re.search(r"\{.*\}", text, re.S).group(0))
        return {"security": bool(data.get("security")), "breaking": bool(data.get("breaking")),
                # if the field is missing it counts as "affected" — when in doubt ask instead of applying automatically
                "affects_setup": data.get("affects_setup") is not False,
                "summary": str(data.get("summary", "")).strip(), "source": DAILY}
    except (TypeError, KeyError, IndexError, AttributeError, ValueError):
        return None


def cached(component: str, current: str, latest: str, setup: str) -> tuple[str, dict | None]:
    """(key, earlier model assessment). The setup is part of the key: a changed one needs a new
    assessment. The language too: the summary is written in it."""
    key = f"{CACHE_VERSION}|{component}|{current}|{latest}|{hashlib.sha256(setup.encode()).hexdigest()[:12]}|{lang()}"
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
        a = {**a, "affects_setup": True, "summary": tr("{what} only partly readable, please check yourself. {summary}",
                                                     what=what, summary=a['summary'])}
    if a:
        if UNKNOWN not in setup and CUT not in notes:       # may be complete next time
            save_state("scout", {**load_state("scout"), key: a})
        return a
    return heuristic(notes, u.kind)


def auto_ok(a: dict | None) -> bool:
    """May a minor/major version be applied without asking?"""
    return bool(a) and a.get("source") == DAILY and a.get("affects_setup") is False


def run_scout(updates: list[Update], use_ai: bool = True) -> Result:
    r = Result(agent="scout")
    for u in updates:
        a = assess(u, use_ai)
        if not a:
            continue
        flags = [x for x, on in ((tr("🔒 security update"), a["security"]), (tr("⚠️ breaking changes"), a["breaking"]),
                                 (tr("🎯 affects your setup"), a.get("affects_setup"))) if on]
        level = WARN if a["security"] else INFO
        r.add(tr("Release scout"), f"{u.component} {u.current}→{u.latest}", level,
              f"{' · '.join(flags) + ' — ' if flags else ''}{a['summary']} ({tr(a['source'])})")
    return r

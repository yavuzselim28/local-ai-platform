"""Health agent: checks the state of the local setup and which updates are available. Changes nothing.

Pod check deliberately via container status (state.waiting.reason, restartCount) and not just the
pod phase: a pod in CrashLoopBackOff often still has phase=Running.
"""
from __future__ import annotations

import json
import os
import re
import shutil

from lib import (ARGO_APPS, WEBUI_APP, WEBUI_NS, FAIL, INFO, MEMPALACE_PY, MEMPALACE_URL, ENVIRONMENT, OK, WEBUI_URL, WARN, REPO_DIR, Result, Update, argo_app, docker_desktop_update, http_json,
                 http_status, load_state, run, save_state, version_kind)

DISK_WARN_GB, DISK_FAIL_GB = 50, 15
SWAP_WARN_GB = 4
BAD_REASONS = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError", "OOMKilled"}



def last_exit(statuses: list[dict]) -> str:
    """Reason and age of the last container exit, e.g. " (OOMKilled, vor 34 h)" — a restart counted now may be old."""
    from datetime import datetime, timezone
    for c in statuses:
        t = (c.get("lastState") or {}).get("terminated") or {}
        if t.get("finishedAt"):
            try:
                age = datetime.now(timezone.utc) - datetime.fromisoformat(t["finishedAt"].replace("Z", "+00:00"))
            except ValueError:
                return f" ({t.get('reason') or 'beendet'})"
            h = age.total_seconds() / 3600
            when = f"vor {h:.0f} h" if h >= 1 else f"vor {age.total_seconds() / 60:.0f} min"
            return f" ({t.get('reason') or 'beendet'}, {when})"
    return ""

def check_docker_k8s(r: Result) -> bool:
    rc, out = run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=10)
    if rc != 0:
        r.add("Docker", "Engine", FAIL, "Docker antwortet nicht — Docker Desktop starten")
        return False
    r.add("Docker", "Engine", OK, f"läuft (Version {out})")
    rc, out = run(["kubectl", "get", "--raw=/readyz"], timeout=10)
    if rc != 0 or out != "ok":
        r.add("Kubernetes", "API", FAIL, "API-Server nicht bereit")
        return False
    r.add("Kubernetes", "API", OK, f"bereit (Cluster {ENVIRONMENT.name})")
    return True


def check_pods(r: Result) -> None:
    rc, out = run(["kubectl", "get", "pods", "-A", "-o", "json"], timeout=20, stderr=False)
    if rc != 0:
        r.add("Kubernetes", "Pods", FAIL, f"kubectl fehlgeschlagen: {out[:120]}")
        return
    prev = load_state("restarts")
    now, problems, new_restarts = {}, [], []
    items = json.loads(out)["items"]
    for p in items:
        ns, name = p["metadata"]["namespace"], p["metadata"]["name"]
        phase = p["status"].get("phase")
        if phase == "Succeeded":
            continue
        statuses = p["status"].get("containerStatuses") or []
        restarts = sum(c.get("restartCount", 0) for c in statuses)
        key = f"{ns}/{name}"
        now[key] = restarts
        reasons = {c.get("state", {}).get("waiting", {}).get("reason") for c in statuses} & BAD_REASONS
        not_ready = [c["name"] for c in statuses if not c.get("ready")]
        if reasons:
            problems.append(f"{key}: {', '.join(sorted(reasons))}")
        elif phase != "Running":
            problems.append(f"{key}: Phase {phase}")
        elif not_ready:
            problems.append(f"{key}: Container nicht bereit ({', '.join(not_ready)})")
        if key in prev and restarts > prev[key]:
            new_restarts.append(f"{key} +{restarts - prev[key]}{last_exit(statuses)}")
    save_state("restarts", now)
    if problems:
        r.add("Kubernetes", "Pods", FAIL, "; ".join(problems))
    else:
        r.add("Kubernetes", "Pods", OK, f"{len(now)} Pods laufen")
    if new_restarts:
        r.add("Kubernetes", "Neustarts", WARN, "seit letztem Lauf: " + ", ".join(new_restarts))


def check_memory_disk(r: Result) -> None:
    free_gb = shutil.disk_usage("/").free / 1e9
    lvl = FAIL if free_gb < DISK_FAIL_GB else WARN if free_gb < DISK_WARN_GB else OK
    r.add("Speicher", "Platte", lvl, f"{free_gb:.0f} GB frei")
    rc, out = run(["sysctl", "-n", "vm.swapusage"])
    m = re.search(r"used = ([\d.,]+)M", out)
    if m:
        swap_gb = float(m.group(1).replace(",", ".")) / 1024
        r.add("Speicher", "Swap", WARN if swap_gb > SWAP_WARN_GB else OK, f"{swap_gb:.1f} GB genutzt")
    rc, out = run(["memory_pressure"], timeout=15)
    m = re.search(r"free percentage:\s*(\d+)%", out)
    if m:
        free = int(m.group(1))
        r.add("Speicher", "RAM", WARN if free < 15 else OK, f"{free}% frei")


def daily_probe() -> tuple[bool, str]:
    import sys
    sys.path.insert(0, str(REPO_DIR / "scripts"))
    from gateway import config
    from gateway.watchdog import probe
    return probe(config.MODEL_HOST, config.DAILY.port, config.DAILY.hf_id)


def check_ai_stack(r: Result) -> None:
    h = http_json("http://localhost:8083/health", timeout=5)
    if h is None:
        r.add("KI-Stack", "Gateway", INFO, "läuft nicht (ai-start bei Bedarf)")
    else:
        daily_ok, daily_msg = bool(h.get("daily")), "bereit" if h.get("daily") else "NICHT erreichbar"
        if daily_ok:   # /v1/models alone doesn't detect a hung Daily → real mini request (1 token)
            daily_ok, why = daily_probe()
            daily_msg = "bereit" if daily_ok else f"antwortet nicht ({why}) — das Gateway startet ihn bei der nächsten Anfrage neu, sonst ai-start"
        r.add("KI-Stack", "Gateway", OK if daily_ok else WARN, f"Daily {daily_msg}, Coder: {h.get('coder_state', '?')}")
    st = http_json(f"{MEMPALACE_URL}/statusz", timeout=5)
    if not st:
        r.add("KI-Stack", "Gedächtnis", FAIL, "MemPalace läuft nicht (launchctl kickstart -k gui/$UID/local-ai-platform.mempalace)")
    elif not st.get("palace", {}).get("sqlite_integrity", {}).get("ok", True):
        r.add("KI-Stack", "Gedächtnis", FAIL, "MemPalace: Datenbank-Integritätsprüfung fehlgeschlagen (Backup in ~/Backups)")
    else:
        r.add("KI-Stack", "Gedächtnis", OK, f"MemPalace {st.get('server', {}).get('version', '?')} läuft")
    code = http_status(WEBUI_URL, timeout=5)
    if code == 200:
        r.add("KI-Stack", "Open WebUI", OK, f"erreichbar ({WEBUI_URL})")
    else:
        r.add("KI-Stack", "Open WebUI", WARN, "nicht erreichbar (Pod/Service prüfen: kubectl -n ai get pods,svc)")
        return
    if ENVIRONMENT.host:   # phone access and its login check belong to the everyday Open WebUI
        check_remote(r)


def check_gitops(r: Result) -> None:
    """GitHub → ArgoCD → cluster: are all applications in sync with main and healthy?"""
    apps = {name: argo_app(name) for name in ARGO_APPS}
    missing = [n for n, a in apps.items() if not a]
    if len(missing) == len(apps):
        return r.add("GitOps", "ArgoCD", WARN, f"keine Applications — einmalig: {REPO_DIR}/argocd/bootstrap.sh")
    bad = [f"{n}: {a.get('sync') or '?'}/{a.get('health') or '?'}" for n, a in apps.items()
           if a and (a.get("sync") != "Synced" or a.get("health") != "Healthy")]
    bad += [f"{n}: fehlt" for n in missing]
    if bad:
        return r.add("GitOps", "ArgoCD", WARN, "nicht synchron/gesund: " + ", ".join(bad) + " (argocd.local)")
    rev = apps[WEBUI_APP].get("revision", "")[:7]
    r.add("GitOps", "ArgoCD", OK, f"{len(apps)} Apps synchron mit GitHub main ({rev})")


def check_websearch(r: Result) -> None:
    rc, out = run(["kubectl", "-n", "search", "get", "deploy", "searxng", "-o", "jsonpath={.status.readyReplicas}"],
                  timeout=10)
    if rc != 0:
        r.add("KI-Stack", "Websuche", WARN, f"SearXNG fehlt — kubectl apply -f {REPO_DIR}/k8s/searxng.yaml (oder ai-start)")
    elif out.strip() != "1":
        r.add("KI-Stack", "Websuche", WARN, "SearXNG-Pod nicht bereit (kubectl -n search get pods)")
    else:
        r.add("KI-Stack", "Websuche", OK, "SearXNG bereit")


def check_remote(r: Result) -> None:
    """Open WebUI login and phone access via Tailscale (scripts/ai_remote.py)."""
    import sys
    sys.path.insert(0, str(REPO_DIR / "scripts"))
    import ai_remote
    auth = ai_remote.webui_auth()
    if auth is False:
        r.add("KI-Stack", "Anmeldung", WARN, "Open WebUI läuft ohne Anmeldung (charts/open-webui/values.yaml auth)")
    elif auth and ai_remote.default_password_works():
        r.add("KI-Stack", "Anmeldung", WARN, "Open WebUI hat noch das Startpasswort admin@localhost/admin — ändern")
    elif auth:
        r.add("KI-Stack", "Anmeldung", OK, "Open WebUI mit Anmeldung")
    st = ai_remote.status()
    on = ai_remote.serving(st)
    if on is None:
        r.add("KI-Stack", "Handy-Zugriff", INFO, "Zustand unklar — Tailscale antwortete nicht (z. B. direkt nach dem Aufwachen)")
    elif not on:
        r.add("KI-Stack", "Handy-Zugriff", INFO, "ausgeschaltet — einschalten mit dem Befehl ai-remote on")
    elif st.get("BackendState") != "Running":
        r.add("KI-Stack", "Handy-Zugriff", WARN, f"Freigabe an, aber Tailscale {st.get('BackendState') or 'aus'}")
    else:
        r.add("KI-Stack", "Handy-Zugriff", OK, ai_remote.url(st))


def check_watch(r: Result) -> None:
    """ops-watch reports missed runs; this is the check that ops-watch itself works."""
    rc, out = run(["launchctl", "print", f"gui/{os.getuid()}/local-ai-platform.ops-watch"], timeout=10)
    code = re.search(r"last exit code = (\d+)", out)
    if rc != 0:
        r.add("Zeitplan", "Überwachung", WARN, "nicht installiert — ausgefallene Läufe fallen nicht auf (ops/install-launchd.sh)")
    elif code and code.group(1) != "0":
        r.add("Zeitplan", "Überwachung", WARN, "bricht mit Fehler ab — siehe ~/Library/Logs/ops-watch.log")
    else:
        r.add("Zeitplan", "Überwachung", OK, "aktiv, meldet ausgefallene Läufe")


def check_repo(r: Result) -> None:
    rc, out = run(["git", "status", "--porcelain"], cwd=REPO_DIR)
    changed = [l for l in out.splitlines() if l.strip()]
    rc2, ahead = run(["git", "rev-list", "--count", "@{u}..HEAD"], cwd=REPO_DIR)
    msg = []
    if changed:
        msg.append(f"{len(changed)} uncommittete Änderung(en)")
    if rc2 == 0 and ahead.strip() not in ("", "0"):
        msg.append(f"{ahead.strip()} Commit(s) nicht gepusht")
    r.add("Repo", REPO_DIR.name, INFO if msg else OK, ", ".join(msg) if msg else "sauber, synchron mit GitHub")


# ── Updates ───────────────────────────────────────────────────
def _gh_releases(repo: str, limit: int = 40) -> list[str]:
    rc, out = run(["gh", "api", f"repos/{repo}/releases?per_page={limit}", "--jq",
                   "[.[] | select(.prerelease == false and .draft == false) | .tag_name]"], timeout=30, stderr=False)
    try:
        return json.loads(out) if rc == 0 else []
    except ValueError:
        return []


def _image_tag(ns: str, deploy: str) -> str:
    rc, out = run(["kubectl", "get", "deploy", "-n", ns, deploy, "-o",
                   "jsonpath={.spec.template.spec.containers[0].image}"], timeout=10)
    return out.split("@")[0].rsplit(":", 1)[-1] if rc == 0 and ":" in out else ""


def _add_update(r: Result, component: str, current: str, latest: str, note: str = "") -> None:
    kind = version_kind(current, latest)
    if kind:
        r.updates.append(Update(component, current, latest, kind, note))


def check_updates(r: Result, k8s_ok: bool) -> None:
    rc, out = run(["brew", "outdated", "--json=v2"], timeout=120, stderr=False)
    if rc == 0:
        d = json.loads(out)
        for f in d.get("formulae", []):
            _add_update(r, f"brew: {f['name']}", f["installed_versions"][-1], f["current_version"])
        for c in [c for c in d.get("casks", []) if c["name"] != "docker-desktop"]:   # see below
            _add_update(r, f"brew cask: {c['name']}", c["installed_versions"][-1] if isinstance(c["installed_versions"], list)
                        else str(c["installed_versions"]), c["current_version"])
    current, latest = docker_desktop_update()   # its own updater, brew's record of it can be stale
    if latest:
        _add_update(r, "Docker Desktop", current, latest)
    rc, cur = run([str(__import__("pathlib").Path.home() / ".local/pipx/venvs/mlx-lm/bin/python"), "-c",
                   "import mlx_lm; print(mlx_lm.__version__)"], timeout=30)
    pypi = http_json("https://pypi.org/pypi/mlx-lm/json")
    if rc == 0 and pypi:
        _add_update(r, "mlx-lm (Modell-Server)", cur, pypi["info"]["version"])
    rc, cur = run([str(MEMPALACE_PY), "-c", "import mempalace; print(mempalace.__version__)"], timeout=30)
    pypi = http_json("https://pypi.org/pypi/mempalace/json")
    if rc == 0 and pypi:
        _add_update(r, "MemPalace (Gedächtnis)", cur, pypi["info"]["version"])
    if not k8s_ok:
        return
    webui = _image_tag(WEBUI_NS, WEBUI_APP)
    tags = _gh_releases("open-webui/open-webui", 5)
    if webui and tags:
        _add_update(r, "Open WebUI", webui, tags[0].lstrip("v"))
    argo = _image_tag("argocd", "argocd-server")
    tags = _gh_releases("argoproj/argo-cd")
    if argo and tags:
        same_minor = [t for t in tags if t.startswith(".".join(argo.split(".")[:2]) + ".")]
        if same_minor:
            _add_update(r, "ArgoCD", argo, same_minor[0], "Patch innerhalb der Nebenversion")
        if tags[0] != (same_minor[0] if same_minor else argo):
            _add_update(r, "ArgoCD", argo, tags[0], "neueste Version")
    ingress = _image_tag("ingress-nginx", "ingress-nginx-controller")
    tags = [t.removeprefix("controller-") for t in _gh_releases("kubernetes/ingress-nginx") if t.startswith("controller-v")]
    if ingress and tags:
        same_minor = [t for t in tags if t.startswith(".".join(ingress.split(".")[:2]) + ".")]
        if same_minor:
            _add_update(r, "ingress-nginx", ingress, same_minor[0], "Patch innerhalb der Nebenversion")
        if tags[0] != (same_minor[0] if same_minor else ingress):
            _add_update(r, "ingress-nginx", ingress, tags[0], "neueste Version")


def _guarded(r: Result, area: str, check, *args):
    """A crashing check is reported as a warning instead of preventing the whole run (and the report)."""
    try:
        return check(r, *args)
    except Exception as e:  # noqa: BLE001 — deliberately broad: every check is optional
        r.add(area, check.__name__, WARN, f"Prüfung abgestürzt: {type(e).__name__}: {str(e)[:150]}")
        return None


def check_secrets(r: Result) -> None:
    from settings import updates
    if updates() == "release":
        return r.add("Secrets", "Rotation", INFO, "Release-Modus: der Schlüssel kommt aus dem Release")
    from agents.rotate import check_rotation_ready
    check_rotation_ready(r)


def run_health(with_updates: bool = True) -> Result:
    r = Result(agent="health")
    k8s_ok = bool(_guarded(r, "Kubernetes", check_docker_k8s))
    if k8s_ok:
        _guarded(r, "Kubernetes", check_pods)
        _guarded(r, "Websuche", check_websearch)
        _guarded(r, "GitOps", check_gitops)
    _guarded(r, "Speicher", check_memory_disk)
    _guarded(r, "KI-Stack", check_ai_stack)
    _guarded(r, "Secrets", check_secrets)
    _guarded(r, "Zeitplan", check_watch)
    _guarded(r, "Repo", check_repo)
    if with_updates:
        _guarded(r, "Updates", check_updates, k8s_ok)
    return r

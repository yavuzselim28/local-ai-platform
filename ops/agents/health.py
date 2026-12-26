"""Health agent: checks the state of the local setup and which updates are available. Changes nothing.

Pod check deliberately via container status (state.waiting.reason, restartCount) and not just the
pod phase: a pod in CrashLoopBackOff often still has phase=Running.
"""
from __future__ import annotations

import json
import os
import re
import shutil

from lib import (ARGO_APPS, WEBUI_APP, WEBUI_NS, FAIL, INFO, MEMPALACE_PY, MEMPALACE_URL, ENVIRONMENT, OK, WEBUI_URL, WARN, REPO_DIR, Result, Update, argo_app, docker_desktop_update, http_json, parse_version,
                 http_status, load_state, run, save_state, version_kind)
from i18n import tr  # noqa: E402
from agents import quality, risks  # noqa: E402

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
                return f" ({t.get('reason') or tr('ended')})"
            h = age.total_seconds() / 3600
            when = tr("{h:.0f} h ago", h=h) if h >= 1 else tr("{age:.0f} min ago", age=age.total_seconds() / 60)
            return f" ({t.get('reason') or tr('ended')}, {when})"
    return ""

def check_docker_k8s(r: Result) -> bool:
    rc, out = run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=10)
    if rc != 0:
        r.add("Docker", "Engine", FAIL, tr("Docker does not answer — start Docker Desktop"))
        return False
    r.add("Docker", "Engine", OK, tr("running (version {out})", out=out))
    rc, out = run(["kubectl", "get", "--raw=/readyz"], timeout=10)
    if rc != 0 or out != "ok":
        r.add("Kubernetes", "API", FAIL, tr("API server not ready"))
        return False
    r.add("Kubernetes", "API", OK, tr("ready (cluster {name})", name=ENVIRONMENT.name))
    return True


def check_pods(r: Result) -> None:
    rc, out = run(["kubectl", "get", "pods", "-A", "-o", "json"], timeout=20, stderr=False)
    if rc != 0:
        r.add("Kubernetes", "Pods", FAIL, tr("kubectl failed: {out}", out=out[:120]))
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
            problems.append(tr("{key}: phase {phase}", key=key, phase=phase))
        elif not_ready:
            problems.append(tr("{key}: container not ready ({not_ready})", key=key, not_ready=', '.join(not_ready)))
        if key in prev and restarts > prev[key]:
            new_restarts.append(f"{key} +{restarts - prev[key]}{last_exit(statuses)}")
    save_state("restarts", now)
    if problems:
        r.add("Kubernetes", "Pods", FAIL, "; ".join(problems))
    else:
        r.add("Kubernetes", "Pods", OK, tr("{count} pods running", count=len(now)))
    if new_restarts:
        r.add("Kubernetes", tr("Restarts"), WARN, tr("since the last run: ") + ", ".join(new_restarts))


def check_memory_disk(r: Result) -> None:
    free_gb = shutil.disk_usage("/").free / 1e9
    lvl = FAIL if free_gb < DISK_FAIL_GB else WARN if free_gb < DISK_WARN_GB else OK
    r.add(tr("Storage"), tr("Disk"), lvl, tr("{free_gb:.0f} GB free", free_gb=free_gb))
    rc, out = run(["sysctl", "-n", "vm.swapusage"])
    m = re.search(r"used = ([\d.,]+)M", out)
    if m:
        swap_gb = float(m.group(1).replace(",", ".")) / 1024
        r.add(tr("Storage"), "Swap", WARN if swap_gb > SWAP_WARN_GB else OK, tr("{used:.1f} GB used", used=swap_gb))
    rc, out = run(["memory_pressure"], timeout=15)
    m = re.search(r"free percentage:\s*(\d+)%", out)
    if m:
        free = int(m.group(1))
        r.add(tr("Storage"), "RAM", WARN if free < 15 else OK, tr("{free}% free", free=free))


def daily_probe() -> tuple[bool, str]:
    import sys
    sys.path.insert(0, str(REPO_DIR / "scripts"))
    from gateway import config
    from gateway.watchdog import probe
    return probe(config.MODEL_HOST, config.DAILY.port, config.DAILY.hf_id)


def check_ai_stack(r: Result) -> None:
    h = http_json("http://localhost:8083/health", timeout=5)
    if h is None:
        r.add(tr("AI stack"), "Gateway", INFO, tr("not running (ai start when needed)"))
    else:
        daily_ok, daily_msg = bool(h.get("daily")), tr("ready") if h.get("daily") else tr("NOT reachable")
        if daily_ok:   # /v1/models alone doesn't detect a hung Daily → real mini request (1 token)
            daily_ok, why = daily_probe()
            daily_msg = tr("ready") if daily_ok else tr("does not answer ({why}) — the gateway restarts it with the next "
                                                     "request, otherwise ai start",
                                                     why=why)
        r.add(tr("AI stack"), "Gateway", OK if daily_ok else WARN, f"Daily {daily_msg}, Coder: {h.get('coder_state', '?')}")
    st = http_json(f"{MEMPALACE_URL}/statusz", timeout=5)
    if not st:
        r.add(tr("AI stack"), tr("Memory"), FAIL, tr("MemPalace is not running (launchctl kickstart -k "
                                                 "gui/$UID/local-ai-platform.mempalace)"))
    elif not st.get("palace", {}).get("sqlite_integrity", {}).get("ok", True):
        r.add(tr("AI stack"), tr("Memory"), FAIL, tr("MemPalace: integrity check of the database failed (backup in ~/Backups)"))
    else:
        r.add(tr("AI stack"), tr("Memory"), OK, tr("MemPalace {version} running", version=st.get('server', {}).get('version', '?')))
    code = http_status(WEBUI_URL, timeout=5)
    if code == 200:
        r.add(tr("AI stack"), "Open WebUI", OK, tr("reachable ({url})", url=WEBUI_URL))
    else:
        r.add(tr("AI stack"), "Open WebUI", WARN, tr("not reachable (check pod/service: kubectl -n ai get pods,svc)"))
        return
    if ENVIRONMENT.host:   # phone access and its login check belong to the everyday Open WebUI
        check_remote(r)


def check_gitops(r: Result) -> None:
    """GitHub → ArgoCD → cluster: are all applications in sync with main and healthy?"""
    apps = {name: argo_app(name) for name in ARGO_APPS}
    missing = [n for n, a in apps.items() if not a]
    if len(missing) == len(apps):
        return r.add("GitOps", "ArgoCD", WARN, tr("no applications — once: {repo_dir}/argocd/bootstrap.sh", repo_dir=REPO_DIR))
    bad = [f"{n}: {a.get('sync') or '?'}/{a.get('health') or '?'}" for n, a in apps.items()
           if a and (a.get("sync") != "Synced" or a.get("health") != "Healthy")]
    bad += [tr("{n}: missing", n=n) for n in missing]
    if bad:
        return r.add("GitOps", "ArgoCD", WARN, tr("not in sync/healthy: ") + ", ".join(bad) + " (argocd.local)")
    rev = apps[WEBUI_APP].get("revision", "")[:7]
    r.add("GitOps", "ArgoCD", OK, tr("{count} apps in sync with GitHub main ({rev})", count=len(apps), rev=rev))


def check_monitoring(r: Result) -> None:
    """Prometheus and Grafana (docs/monitoring.md): do they run, and what do they report?"""
    if not ENVIRONMENT.monitored:
        return
    apps = {name: argo_app(name) for name in ("monitoring", "monitoring-key")}
    if not any(apps.values()):
        rc, known = run(["kubectl", "get", "applications", "-n", "argocd", "-o", "name"], timeout=15)
        if rc != 0 or "/monitoring" in known:
            return r.add("GitOps", "Monitoring", WARN, tr("ArgoCD does not answer"))
        return r.add("GitOps", "Monitoring", INFO, tr("not set up yet — once: {repo_dir}/argocd/bootstrap.sh", repo_dir=REPO_DIR))
    bad = [f"{n}: {a.get('sync') or '?'}/{a.get('health') or '?'}" for n, a in apps.items()
           if a.get("sync") != "Synced" or a.get("health") != "Healthy"]
    if bad:
        return r.add("GitOps", "Monitoring", WARN, tr("not in sync/healthy: ") + ", ".join(bad))
    rc, out = run(["kubectl", "get", "--raw", "/api/v1/namespaces/monitoring/services/prometheus:9090/proxy/api/v1/alerts"],
                  timeout=15, stderr=False)
    if rc != 0:
        return r.add("GitOps", "Monitoring", WARN, tr("Prometheus does not answer"))
    firing = [a for a in json.loads(out)["data"]["alerts"] if a["state"] == "firing" and a["labels"].get("severity") != "info"]
    texts = sorted({a["annotations"].get("summary") or a["labels"]["alertname"] for a in firing})
    r.add("GitOps", "Monitoring", WARN if texts else OK, " ".join(texts) or tr("no alerts (ai grafana)"))


def check_websearch(r: Result) -> None:
    rc, out = run(["kubectl", "-n", "search", "get", "deploy", "searxng", "-o", "jsonpath={.status.readyReplicas}"],
                  timeout=10)
    if rc != 0:
        r.add(tr("AI stack"), tr("Web search"), WARN, tr("SearXNG is missing — kubectl apply -f {repo_dir}/k8s/searxng.yaml (or "
                                               "ai start)",
                                               repo_dir=REPO_DIR))
    elif out.strip() != "1":
        r.add(tr("AI stack"), tr("Web search"), WARN, tr("SearXNG pod not ready (kubectl -n search get pods)"))
    else:
        r.add(tr("AI stack"), tr("Web search"), OK, tr("SearXNG ready"))


def check_remote(r: Result) -> None:
    """Open WebUI login and phone access via Tailscale (scripts/ai_remote.py)."""
    import sys
    sys.path.insert(0, str(REPO_DIR / "scripts"))
    import ai_remote
    auth = ai_remote.webui_auth()
    if auth is False:
        r.add(tr("AI stack"), tr("Login"), WARN, tr("Open WebUI runs without login (charts/open-webui/values.yaml auth)"))
    elif auth and ai_remote.default_password_works():
        r.add(tr("AI stack"), tr("Login"), WARN, tr("Open WebUI still has the initial password admin@localhost/admin — change "
                                                "it"))
    elif auth:
        r.add(tr("AI stack"), tr("Login"), OK, tr("Open WebUI with login"))
    st = ai_remote.status()
    on = ai_remote.serving(st)
    if on is None:
        r.add(tr("AI stack"), tr("Phone access"), INFO, tr("state unclear — Tailscale did not answer (e.g. right after waking up)"))
    elif not on:
        r.add(tr("AI stack"), tr("Phone access"), INFO, tr("off — turn it on with the command ai remote on"))
    elif st.get("BackendState") != "Running":
        r.add(tr("AI stack"), tr("Phone access"), WARN, tr("access on, but Tailscale {backendstate}", backendstate=st.get('BackendState') or tr("off")))
    else:
        r.add(tr("AI stack"), tr("Phone access"), OK, ai_remote.url(st))


def check_watch(r: Result) -> None:
    """ops-watch reports missed runs; this is the check that ops-watch itself works."""
    rc, out = run(["launchctl", "print", f"gui/{os.getuid()}/local-ai-platform.ops-watch"], timeout=10)
    code = re.search(r"last exit code = (\d+)", out)
    if rc != 0:
        r.add(tr("Schedule"), tr("Watch"), WARN, tr("not installed — nobody notices missed runs (ops/install-launchd.sh)"))
    elif code and code.group(1) != "0":
        r.add(tr("Schedule"), tr("Watch"), WARN, tr("ends with an error — see ~/Library/Logs/ops-watch.log"))
    else:
        r.add(tr("Schedule"), tr("Watch"), OK, tr("active, reports missed runs"))


def check_repo(r: Result) -> None:
    rc, out = run(["git", "status", "--porcelain"], cwd=REPO_DIR)
    changed = [l for l in out.splitlines() if l.strip()]
    rc2, ahead = run(["git", "rev-list", "--count", "@{u}..HEAD"], cwd=REPO_DIR)
    msg = []
    if changed:
        msg.append(tr("{count} uncommitted change(s)", count=len(changed)))
    if rc2 == 0 and ahead.strip() not in ("", "0"):
        msg.append(tr("{ahead} commit(s) not pushed", ahead=ahead.strip()))
    r.add("Repo", REPO_DIR.name, INFO if msg else OK, ", ".join(msg) if msg else tr("clean, in sync with GitHub"))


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
        _add_update(r, "mlx-lm", cur, pypi["info"]["version"])
    rc, cur = run([str(MEMPALACE_PY), "-c", "import mempalace; print(mempalace.__version__)"], timeout=30)
    pypi = http_json("https://pypi.org/pypi/mempalace/json")
    if rc == 0 and pypi:
        _add_update(r, "MemPalace", cur, pypi["info"]["version"])
    if not k8s_ok:
        return
    webui = _image_tag(WEBUI_NS, WEBUI_APP)
    tags = _gh_releases("open-webui/open-webui", 5)
    if webui and tags:
        _add_update(r, "Open WebUI", webui, tags[0].lstrip("v"))
    for name, deploy, repo in (("Prometheus", "prometheus", "prometheus/prometheus"), ("Grafana", "grafana", "grafana/grafana"),
                               ("kube-state-metrics", "kube-state-metrics", "kubernetes/kube-state-metrics")):
        current = _image_tag("monitoring", deploy) if ENVIRONMENT.monitored else ""
        tags = [t for t in _gh_releases(repo) if re.match(r"v\d+\.\d+", t)] if current else []      # some publish other things too
        newest = max(tags, key=parse_version, default="")
        if newest:
            _add_update(r, name, current, newest if current.startswith("v") else newest.lstrip("v"), "charts/monitoring/values.yaml")
    for name, ns, deploy, repo in (("ArgoCD", "argocd", "argocd-server", "argoproj/argo-cd"),
                                   ("Envoy Gateway", "envoy-gateway-system", "envoy-gateway", "envoyproxy/gateway")):
        current, tags = _image_tag(ns, deploy), sorted(_gh_releases(repo), key=parse_version, reverse=True)
        if not current or not tags:
            continue
        same_minor = [t for t in tags if t.startswith(".".join(current.split(".")[:2]) + ".")]
        if same_minor:
            _add_update(r, name, current, same_minor[0], tr("patch within the minor version"))
        if tags[0] != (same_minor[0] if same_minor else current):
            _add_update(r, name, current, tags[0], tr("latest version"))


def _guarded(r: Result, area: str, check, *args):
    """A crashing check is reported as a warning instead of preventing the whole run (and the report)."""
    try:
        return check(r, *args)
    except Exception as e:  # noqa: BLE001 — deliberately broad: every check is optional
        r.add(area, check.__name__, WARN, tr("check crashed: {type}: {e}", type=type(e).__name__, e=str(e)[:150]))
        return None


def check_secrets(r: Result) -> None:
    from settings import updates
    if updates() == "release":
        return r.add("Secrets", "Rotation", INFO, tr("release mode: the key comes from the release"))
    from agents.rotate import check_rotation_ready
    check_rotation_ready(r)


def check_risks(r: Result) -> None:
    """Only a reminder: known risks never block anything."""
    items = risks.load(quality.STORE)
    if not items or not ENVIRONMENT.host:       # one list for the whole Mac, so one reminder
        return
    todo = risks.to_decide(items, quality.git)
    again = sum(bool(why) for _item, why in todo)
    if not todo:
        return r.add("Repo", tr("Known risks"), OK, tr("all decided"))
    r.add("Repo", tr("Known risks"), INFO, tr("{open} open, {again} accepted ones to look at again: ai quality --risks",
                                              open=len(todo) - again, again=again))


def run_health(with_updates: bool = True) -> Result:
    r = Result(agent="health")
    k8s_ok = bool(_guarded(r, "Kubernetes", check_docker_k8s))
    if k8s_ok:
        _guarded(r, "Kubernetes", check_pods)
        _guarded(r, tr("Web search"), check_websearch)
        _guarded(r, "GitOps", check_gitops)
        _guarded(r, "GitOps", check_monitoring)
    _guarded(r, tr("Storage"), check_memory_disk)
    _guarded(r, tr("AI stack"), check_ai_stack)
    _guarded(r, "Secrets", check_secrets)
    _guarded(r, tr("Schedule"), check_watch)
    _guarded(r, "Repo", check_repo)
    _guarded(r, tr("Known risks"), check_risks)
    if with_updates:
        _guarded(r, "Updates", check_updates, k8s_ok)
    return r

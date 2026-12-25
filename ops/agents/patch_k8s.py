"""Patch agent: ArgoCD and Envoy Gateway, installed from upstream manifests.

Patches always; minor/major versions automatically if the scout read the release notes and nothing affects this setup,
otherwise queued for "ai ops approve"."""
from __future__ import annotations

import json
import tempfile
from datetime import datetime
from pathlib import Path

from agents.health import _gh_releases, _image_tag
from agents.patch_base import Component, StackLeft, ai_stack, wait_until
from agents.scout import DAILY, assess, auto_ok, cached, model_ready, setup_context
from i18n import tr
from lib import FAIL, INFO, OK, WARN, Update, load_state, log_change, parse_version, run, save_state, version_kind

ARGOCD_MANIFEST = "https://raw.githubusercontent.com/argoproj/argo-cd/{v}/manifests/install.yaml"
ENVOY = "envoy-gateway-system"
ENVOY_MANIFEST = "https://github.com/envoyproxy/gateway/releases/download/{v}/install.yaml"      # with the CRDs of the Gateway API


def _delete_certgen_job() -> None:   # jobs are immutable → delete before applying
    run(["kubectl", "delete", "job", "-n", ENVOY, "eg-gateway-helm-certgen", "--ignore-not-found"], timeout=60)


def _gateways() -> dict[tuple[str, str], str] | None:
    """{gateway: version of its Envoy} for all that work and are run by Envoy Gateway, None if that cannot be told, also
    if one of them says it works and its Envoy is not there.
    Envoy Gateway replaces their Envoy itself, a moment after its own start. Its second container has the version."""
    replies = [run(["kubectl", "get", *what, "-o", "json"], timeout=20, stderr=False) for what in (
        ("gatewayclasses.gateway.networking.k8s.io",), ("gateways.gateway.networking.k8s.io", "-A"), ("deploy", "-n", ENVOY, "-l", "app.kubernetes.io/managed-by=envoy-gateway"))]
    owner = "gateway.envoyproxy.io/owning-gateway-"
    try:
        classes, gateways, proxies = (json.loads(out)["items"] if rc == 0 else None for rc, out in replies)
        own = {c["metadata"]["name"] for c in classes if c["spec"]["controllerName"] == "gateway.envoyproxy.io/gatewayclass-controller"}
        working = {(g["metadata"]["namespace"], g["metadata"]["name"]) for g in gateways
                   if g["spec"]["gatewayClassName"] in own and any(c["type"] == "Programmed" and c["status"] == "True" for c in g.get("status", {}).get("conditions", []))}
        found = {}
        for p in proxies:
            name = (p["metadata"]["labels"].get(owner + "namespace"), p["metadata"]["labels"].get(owner + "name"))
            image = next((c["image"] for c in p["spec"]["template"]["spec"]["containers"] if c["name"] == "shutdown-manager"), "")
            if name in working:
                found[name] = image.split("@")[0].rsplit(":", 1)[-1]
        return found if found.keys() == working else None
    except (ValueError, KeyError, TypeError):
        return None


# Kubernetes components installed from upstream manifests (no Helm): update = new manifest
# apply, rollback = reapply the old manifest.
K8S = {
    "ArgoCD": {"ns": "argocd", "deploy": "argocd-server", "container": "argocd-server", "manifest": ARGOCD_MANIFEST,
               "repo": "argoproj/argo-cd", "tag_prefix": "", "prepare": None, "runs": None},
    "Envoy Gateway": {"ns": ENVOY, "deploy": "envoy-gateway", "container": "envoy-gateway", "manifest": ENVOY_MANIFEST,
                      "repo": "envoyproxy/gateway", "tag_prefix": "", "prepare": _delete_certgen_job, "runs": _gateways},
}


def k8s_versions(name: str) -> tuple[str, list[str]]:
    """(installed version, release tags newest first) of a component in K8S."""
    cfg = K8S[name]
    current = _image_tag(cfg["ns"], cfg["deploy"])
    pre = cfg["tag_prefix"]
    tags = [t.removeprefix(pre) for t in _gh_releases(cfg["repo"]) if t.startswith(pre + "v")]
    return current, sorted(tags, key=parse_version, reverse=True)       # GitHub: by date, a patch of an old version may be first


def newer_version(current: str, tags: list[str]) -> tuple[str, str] | None:
    """Newest minor/major version above `current`: (version, "minor"|"major") or None."""
    newer = [t for t in tags if version_kind(current, t) in ("minor", "major")]
    return (newer[0], version_kind(current, newer[0])) if newer else None


def rollout_ok(ns: str, kinds=("deployment", "statefulset"), timeout: int = 300) -> tuple[bool, str]:
    for kind in kinds:
        rc, names = run(["kubectl", "get", kind, "-n", ns, "-o", "name"], timeout=20)
        if rc != 0:
            return False, tr("{kind} in {ns} cannot be queried: {names}", kind=kind, ns=ns, names=names[-150:])
        for name in names.split():
            rc, out = run(["kubectl", "rollout", "status", name, "-n", ns, f"--timeout={timeout}s"], timeout=timeout + 30)
            if rc != 0:
                return False, f"{name}: {out[-200:]}"
    return True, ""


def download(url: str, dest: Path) -> bool:
    rc, _ = run(["curl", "-fsSL", "--retry", "2", "--max-time", "120", "-o", str(dest), url], timeout=400)
    return rc == 0 and dest.is_file() and dest.stat().st_size > 0


def usable(manifest: Path, deploy: str, container: str, version: str) -> bool:
    """Is it really the manifest of this version, complete and readable? An error page is a successful download too."""
    rc, out = run(["kubectl", "create", "--dry-run=client", "--validate=false", "-f", str(manifest), "-o",
                   f'jsonpath={{.kind}}|{{.metadata.name}}|{{.spec.template.spec.containers[?(@.name=="{container}")].image}}{{"\\n"}}'], timeout=120, stderr=False)
    found = [line.split("|")[2].split() for line in out.splitlines() if line.startswith(f"Deployment|{deploy}|")]
    return rc == 0 and len(found) == 1 and len(found[0]) == 1 and found[0][0].split("@")[0].endswith(f":{version}")


class Kubernetes(Component):
    def _forget_retired(self) -> None:
        """Queued updates of a component that is no longer part of the platform."""
        for name in [n for n in load_state("pending") if n not in K8S] if not self.dry_run else ():
            self._unqueue(name)

    def update(self) -> None:
        self._forget_retired()
        try:
            self._update()
        except StackLeft as e:      # raised at the very end: the updates themselves are done
            self.r.add(tr("Release scout"), tr("Model"), WARN, str(e))

    def _update(self) -> None:
        if not self.dry_run and not model_ready() and self.needs_model():
            self.act(tr("started the Daily model briefly so that the scout can read the release notes"))
            with ai_stack("ai-qwen-scout.log") as up:
                if not up:
                    self.r.add(tr("Release scout"), tr("Model"), WARN, tr("the Daily model did not start — minor/major versions are only "
                                                     "queued (log: ops/state/ai-qwen-scout.log)"))
                for name in K8S:
                    self.component(name)
            return
        for name in K8S:
            self.component(name)

    def needs_model(self) -> bool:
        """Is there a minor/major version whose release notes no model has read yet?"""
        for name in K8S:
            current, tags = k8s_versions(name)
            jump = current and tags and newer_version(current, tags)
            if jump and not cached(name, current, jump[0], setup_context(name))[1]:
                return True
        return False

    def component(self, name: str) -> None:
        current, tags = k8s_versions(name)
        if not current or not tags:
            return self.r.add(name, "Version", WARN, tr("version cannot be determined"))
        jump = newer_version(current, tags)
        if not jump:
            if not self.dry_run:
                self._unqueue(name)   # queue entry done (e.g. updated by hand)
        else:
            target, kind = jump
            label = tr("major version") if kind == "major" else tr("minor version")
            a = assess(Update(name, current, target, kind))
            before = load_state("pending").get(name, {})
            if before.get("failed") and before.get("target") == target:   # not the same failure every day
                self._queue(name, current, target, kind, before["reason"], a, failed=True)
            elif auto_ok(a):
                self.act(tr("{name} {current} → {target} ({label}; Scout: does not affect your setup; rollback to "
                            "{current} on failure)",
                            name=name, current=current, target=target, label=label))
                if self.dry_run:
                    return
                done = self.apply(name, current, target, "auto", a)
                if done:
                    self._unqueue(name)
                if done or done is None:      # None: nothing was tried, the next run does
                    return
                self._queue(name, current, target, kind, tr("the automatic attempt failed — whether it was rolled back is in the report"), a, failed=True)
                return
            else:
                if not a or a.get("source") != DAILY:
                    reason = tr("the release notes could not be read by the model")
                else:
                    reason = tr("Scout: affects your setup — {summary}", summary=a.get('summary', ''))
                self._queue(name, current, target, kind, reason, a)
        # patches within the installed minor version: always automatic
        minor = ".".join(current.split(".")[:2]) + "."
        same_minor = [t for t in tags if t.startswith(minor)]
        if not same_minor or not version_kind(current, same_minor[0]):
            return self.r.add(name, "Patch", OK, tr("current patch level ({current})", current=current))
        target = same_minor[0]
        self.act(tr("{name} {current} → {target} (patch; rollback to {current} on failure)",
                    name=name, current=current, target=target))
        if not self.dry_run:
            self.apply(name, current, target, "auto")

    def apply(self, name: str, current: str, target: str, trigger: str, assessment: dict | None = None) -> bool | None:
        """Apply the manifest of `target` → check rollout + image → otherwise reapply the manifest of `current`.
        Both are downloaded before the first change: the way back must not depend on the network. None: nothing changed."""
        with tempfile.TemporaryDirectory() as d:
            files = {v: Path(d) / f"{n}.yaml" for n, v in enumerate((current, target))}
            missing = [v for v, f in files.items() if not (download(K8S[name]["manifest"].format(v=v), f) and usable(f, K8S[name]["deploy"], K8S[name]["container"], v))]
            if missing:
                self.r.add(name, "Update", WARN, tr("{current} → {target} not started: manifest of {missing} not available or not usable",
                                                    current=current, target=target, missing=", ".join(missing)))
                return None
            runs = K8S[name]["runs"]
            if (before := runs() if runs else {}) is None:
                self.r.add(name, "Update", WARN, tr("{current} → {target} not started: what runs now cannot be determined", current=current, target=target))
                return None
            return self._apply(name, current, target, trigger, assessment, files, before)

    def _apply(self, name: str, current: str, target: str, trigger: str, assessment: dict | None, files: dict[str, Path],
               before: dict) -> bool:
        cfg = K8S[name]
        ns, prepare = cfg["ns"], cfg["prepare"]
        if prepare:
            prepare()
        rc, out = run(["kubectl", "apply", "-n", ns, "--server-side", "--force-conflicts", "-f",
                       str(files[target])], timeout=600)
        ok, detail = self._ready(cfg, target, before) if rc == 0 else (False, out[-200:])
        if ok and _image_tag(ns, cfg["deploy"]) == target:
            self.r.add(name, "Update", OK, tr("{current} → {target}, all pods ready", current=current, target=target))
            log_change(name, current, target, trigger, "ok", tr("all pods ready"), assessment)
            return True
        if prepare:
            prepare()
        rc, out = run(["kubectl", "apply", "-n", ns, "--server-side", "--force-conflicts", "-f",
                       str(files[current])], timeout=600)
        back, why = self._ready(cfg, current, before) if rc == 0 else (False, out[-150:])
        if back and (now := _image_tag(ns, cfg["deploy"])) != current:   # healthy, but is it the old version?
            back, why = False, tr("installed is {now}", now=now or tr("unknown"))
        self.r.add(name, "Update", FAIL, tr("{target} not healthy → ", target=target) + (tr("back to {current}", current=current) if back else
                   tr("rollback to {current} NOT confirmed ({why}) — please check", current=current, why=why)) + f". {detail}")
        log_change(name, current, target, trigger, "rolled back" if back else "failed", detail, assessment)
        return False

    @staticmethod
    def _ready(cfg: dict, version: str, before: dict) -> tuple[bool, str]:
        """All pods ready, and everything it ran before runs again, on this version."""
        ok, why = rollout_ok(cfg["ns"])
        if not ok or not before:
            return ok, why
        if not wait_until(lambda: (now := cfg["runs"]()) is not None and all(now.get(k) == version for k in before), 120, 3):
            return False, tr("what it runs is not on {version}", version=version)
        return rollout_ok(cfg["ns"])

    def pinned(self, pins: dict[str, str]) -> None:
        """Release channel: exactly these versions."""
        for name in K8S:
            current, target = _image_tag(K8S[name]["ns"], K8S[name]["deploy"]), pins.get(name.lower().replace(" ", "-"), "")
            if not current or not target:
                self.r.add(name, "Version", WARN, tr("version cannot be determined"))
            elif current == target:
                self.r.add(name, "Version", OK, tr("as in the release ({current})", current=current))
            elif not version_kind(current, target):
                self.r.add(name, "Version", INFO, tr("{current} is newer than in the release ({target}) — no downgrade",
                                                     current=current, target=target))
            else:
                self.act(tr("{name} {current} → {target} (release; rollback to {current} on failure)",
                            name=name, current=current, target=target))
                if not self.dry_run:
                    self.apply(name, current, target, "auto")

    def _queue(self, name: str, current: str, target: str, kind: str, reason: str, a: dict | None, failed: bool = False) -> None:
        """Queue for "ai ops approve" (replaces an older entry for the same component)."""
        if self.dry_run:
            return self.act(tr("queue {name} {current} → {target} for approval (ai ops approve) — {reason}",
                               name=name, current=current, target=target, reason=reason))
        self.r.add(name, tr("Approval needed"), WARN, tr("{current} → {target} is waiting for you: ai ops approve — {reason}",
                                                    current=current, target=target, reason=reason))
        pending = load_state("pending")
        old = pending.get(name, {})
        pending[name] = {"current": current, "target": target, "kind": kind, "reason": reason, "failed": failed,
                         "summary": (a or {}).get("summary", ""), "assessment": a,
                         "since": old.get("since") if old.get("target") == target else
                         datetime.now().isoformat(timespec="seconds")}
        save_state("pending", pending)

    @staticmethod
    def _unqueue(name: str) -> None:
        pending = load_state("pending")
        if pending.pop(name, None) is not None:
            save_state("pending", pending)

    def approve(self, name: str, target: str) -> bool:
        """Install an update approved by a human (ai ops approve): only the version that was shown."""
        item = load_state("pending").get(name)
        if not item or item["target"] != target:      # a run that finished meanwhile changed the queue
            self.r.add(name, "Update", WARN, tr("{target} is no longer the queued version — nothing installed, please look again: "
                                                "ai ops approve", target=target))
            return False
        current, _ = k8s_versions(name)
        if not current:
            self.r.add(name, "Version", FAIL, tr("installed version cannot be determined"))
            return False
        if not version_kind(current, item["target"]):
            if not self.dry_run:
                self._unqueue(name)
            self.r.add(name, "Update", OK, tr("already on {current}", current=current))
            return True
        self.act(tr("{name} {current} → {target} (approved; rollback to {current} on failure)",
                    name=name, current=current, target=item['target']))
        if self.dry_run:
            return True
        ok = self.apply(name, current, item["target"], "approved", item.get("assessment"))
        if ok:
            self._unqueue(name)
        return bool(ok)

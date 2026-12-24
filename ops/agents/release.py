"""Release channel (ai config updates release): run exactly what a release of this repo was tested with.

The newest tag vX.Y.Z is the target; its versions.json names the component versions. Steps:
  1. ArgoCD: DB backup, then all applications follow the approved commit of the tag → wait until synced, healthy and on
     the right version
  2. ArgoCD itself, ingress-nginx, mlx-lm, MemPalace: the versions from versions.json, each with its own rollback
  3. only if nothing failed: check out the tag here, so scripts and gateway match (active after the next ai start)
The tag is resolved to its commit once; from then on only that commit counts, also for the versions: a tag can be moved.
The way back is a commit too, the one all applications were running on before. Without such a common healthy start nothing
is changed.
If a step fails, ArgoCD goes back to that commit, and scheduled runs leave this release alone until a
newer one appears ("ai ops patch" by hand tries again). It is marked as failed before the first change and cleared at the
end, so an interrupted run or an error in this program leaves the mark too. Only a failed checkout in step 3 is repeated by
the next run: the cluster is healthy on the release then, and going back would cost the newest chats. A tag that was moved after it was fetched is refused.

Not covered: Homebrew packages and Docker Desktop have no fixed versions and are left alone; "ai ops versions" shows
differences. If the release brought another Open WebUI version, the rollback also restores its database
(agents/webui_db.py); what was written after the backup is lost then."""
from __future__ import annotations

import json
import os
import re

from lib import (ARGO_APPS, FAIL, INFO, OK, REPO_DIR, WARN, WEBUI_APP, WEBUI_NS, WEBUI_URL, argo_app, argo_refresh, git,
                 http_json, load_state, log_change, run, save_state, version_kind)
from i18n import tr  # noqa: E402
from agents.health import _image_tag
from agents.quality import approved

APPS = (*ARGO_APPS, "secrets")
STATE = "release"              # ops/state/release.json: {"failed": tag}
TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
NAME = "Release"
HEALTHY_S = int(os.environ.get("OPS_RELEASE_TIMEOUT_S", "600"))   # how long a release may take to become healthy


def newest(tags: list[str]) -> str:
    """Highest vX.Y.Z (numerically: v1.10.0 > v1.9.0); anything else, e.g. v2.0.0-rc1, is not a release."""
    found = [(tuple(map(int, m.groups())), t) for t in tags if (m := TAG.fullmatch(t))]
    return max(found)[1] if found else ""


def versions_at(commit: str) -> dict[str, str]:
    rc, out = git("show", f"{commit}:versions.json")
    try:
        return json.loads(out) if rc == 0 else {}
    except ValueError:
        return {}


def webui_at(commit: str) -> str:
    rc, out = git("show", f"{commit}:charts/open-webui/values.yaml")
    m = re.search(r"open-webui/open-webui:v?([0-9][\w.\-]*)", out) if rc == 0 else None
    return m.group(1) if m else ""


def argo_revision() -> str:
    """Commit, tag or branch the root application follows."""
    rc, out = run(["kubectl", "get", "application", "-n", "argocd", "root", "-o",
                   "jsonpath={.spec.source.targetRevision}"], timeout=15, stderr=False)
    return out if rc == 0 else ""


def set_argo_revision(revision: str) -> tuple[bool, str]:
    rc, out = run([str(REPO_DIR / "argocd/bootstrap.sh"), "--revision", revision], timeout=60)
    if rc == 0:
        argo_refresh("root")
    return rc == 0, out[-200:]


def apps_ready(commit: str, webui: str) -> bool:
    for name in APPS:
        a = argo_app(name)
        # settled: right after a switch the status is still the one from before
        if (a.get("revision"), a.get("sync"), a.get("health"), a.get("settled")) != (commit, "Synced", "Healthy", True):
            return False
    return (http_json(f"{WEBUI_URL}/api/version", timeout=5) or {}).get("version") == webui


class ReleaseSync:
    """Works on a PatchAgent: its result, dry-run flag and component methods."""

    def __init__(self, agent, retry_failed: bool = True):
        self.agent, self.r, self.dry_run, self.retry_failed = agent, agent.r, agent.dry_run, retry_failed
        self.backup = None

    def _failed(self) -> bool:
        return any(c.level == FAIL for c in self.r.checks)

    def target(self) -> str:
        """Tag to run, "" if there is nothing usable (reason is in the report)."""
        rc, out = git("fetch", "--quiet", "--tags", "origin")
        if rc != 0:   # offline, or a known tag now points elsewhere: git refuses to replace it
            self.r.add(NAME, tr("Fetch"), WARN, tr("git fetch failed: {out}", out=out[-150:]))
            return ""
        tag = newest(git("tag", "--list")[1].split())
        if not tag:
            self.r.add(NAME, "Version", INFO, tr("no release (tag vX.Y.Z) yet"))
            return ""
        rc, sha = git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}")
        pins = versions_at(sha) if rc == 0 else {}
        if not pins:
            self.r.add(NAME, "Version", WARN, tr("{tag} contains no versions.json — nothing changed", tag=tag))
            return ""
        if pins.get("open-webui") != webui_at(sha):
            self.r.add(NAME, "Version", FAIL, tr("{tag} contradicts itself: Open WebUI {open_webui} in versions.json, "
                                                 "{webui_at} in the chart — nothing changed",
                                                 tag=tag, open_webui=pins.get('open-webui'), webui_at=webui_at(sha)))
            return ""
        if load_state(STATE).get("failed") == tag and not self.retry_failed:
            self.r.add(NAME, "Version", WARN, tr("{tag} failed at the last attempt — waiting for a newer release (again "
                                                 "by hand: ai ops patch)",
                                                 tag=tag))
            return ""
        if git("status", "--porcelain", "--untracked-files=no")[1]:
            self.r.add(NAME, "Repo", WARN, tr("uncommitted changes — nothing changed"))
            return ""
        # ArgoCD resolves the remote tag. A local-only tag or a deleted remote must not qualify.
        remote_rc, refs = git("ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}")
        remote = {ref: oid for oid, ref in (line.split() for line in refs.splitlines())} if not remote_rc else {}
        if remote.get(f"refs/tags/{tag}^{{}}", remote.get(f"refs/tags/{tag}")) != sha:
            self.r.add(NAME, "Quality Gate", FAIL, tr("{tag} does not match origin", tag=tag))
            return ""
        if not approved(sha):
            self.r.add(NAME, "Quality Gate", FAIL, tr("{tag} ({sha}) not approved. Review the commit on the dev Mac with "
                                                     "ai quality --release.",
                                                     tag=tag, sha=sha[:12]))
            return ""
        self.commit, self.pins = sha, pins
        return tag

    def _apps(self, tag: str, previous: str, webui: str) -> bool:
        """Move all applications to the tag; False if they do not become healthy."""
        commit = self.commit
        ok, detail = set_argo_revision(commit)
        if ok and self.agent.wait(lambda: apps_ready(commit, webui), HEALTHY_S, 5):
            self.r.add(NAME, tr("ArgoCD apps"), OK, tr("{previous} → {tag}, in sync and healthy (backup: {name})", previous=previous, tag=tag, name=self.backup.name))
            return True
        self.r.add(NAME, tr("ArgoCD apps"), FAIL, tr("{tag} not healthy {detail}", tag=tag, detail=detail if not ok else '').strip()
                   + tr(". Database backup: {backup}", backup=self.backup))
        return False

    def _apps_back(self, previous: str, webui: str, migrated: bool) -> None:
        """Back to the commit from before (not to `previous`, which may be a tag moved meanwhile); with another Open WebUI
        version also its database."""
        def back() -> bool:
            return apps_ready(self.before, webui) and argo_revision() == self.before

        def webui_back() -> bool:
            return argo_app(WEBUI_APP).get("revision") == self.before and _image_tag(WEBUI_NS, WEBUI_APP) == webui
        started = self.agent.webui_started(self.pins["open-webui"]) if migrated else None   # before its pods are gone
        ok, detail = set_argo_revision(self.before)
        restored = True
        if migrated:
            restored, why = self.agent.webui_db_back(webui_back, webui, self.pins["open-webui"], self.backup,
                                                           self.rollout, started) \
                if ok else (False, tr("ArgoCD could not be switched back"))
            self.r.add(NAME, tr("Database"), WARN if restored else FAIL, why if restored else
                       tr("restore not confirmed: {why} — backup: {backup}", why=why, backup=self.backup))
        ok = ok and self.agent.wait(back, 600, 5)
        self.r.add(NAME, "Rollback", WARN if ok and restored else FAIL,
                   tr("ArgoCD rollback to {previous} ({before}) NOT confirmed — please check. {detail}",
                      previous=previous, before=self.before[:12], detail=detail) if not ok else
                   tr("ArgoCD back to {previous} ({before})", previous=previous, before=self.before[:12]) + ("" if restored else tr(", but the database is NOT confirmed — please check")))

    def run(self) -> None:
        tag = self.target()
        if not tag:
            return
        if not self.agent.k8s_ready():
            return self.r.add("Kubernetes", "API", INFO, tr("not ready — release sync skipped"))
        pins, previous = self.pins, argo_revision()
        if not previous:
            return self.r.add(NAME, tr("ArgoCD apps"), FAIL, tr("root application is missing (argocd/bootstrap.sh)"))
        current = _image_tag(WEBUI_NS, WEBUI_APP)
        if version_kind(pins["open-webui"], current):   # its database may already be migrated: never go back
            return self.r.add(NAME, "Version", WARN, tr("Open WebUI {current} is newer than in {tag} ({open_webui}) — "
                                                     "waiting for a newer release",
                                                     current=current or '?', tag=tag, open_webui=pins['open-webui']))
        moved = previous != self.commit
        if not moved and not self.dry_run and not self.agent.wait(lambda: apps_ready(self.commit, pins["open-webui"]), 120, 5):
            return self.r.add(NAME, tr("ArgoCD apps"), WARN, tr("not completely running on {tag} ({commit}) — nothing changed, "
                                                     "please check: ai ops status",
                                                     tag=tag, commit=self.commit[:12]))
        if moved:
            self.agent.act(tr("ArgoCD apps {previous} → {tag} (database backup, check, back on failure)",
                              previous=previous, tag=tag))
        switched = moved and not self.dry_run
        if switched:
            self.before, self.rollout = argo_app("root").get("revision", ""), self.agent.webui_rollout()
            # without a common healthy commit there is nothing a rollback could go back to
            if not self.before or not self.rollout or not self.agent.wait(lambda: apps_ready(self.before, current), 120, 5):
                return self.r.add(NAME, tr("ArgoCD apps"), WARN, tr("starting state not confirmed (all apps in sync and healthy on the "
                                                     "same commit, Open WebUI {current} reachable) — nothing changed, "
                                                     "please check: ai ops status",
                                                     current=current))
            self.backup = self.agent.backup_webui_db()
            if not self.backup:   # nothing changed yet, so the next run may try again
                return self.r.add(NAME, "Backup", FAIL, tr("database backup failed — nothing changed"))
            save_state(STATE, {"failed": tag})
        try:
            if not switched or self._apps(tag, previous, pins["open-webui"]):
                self.agent.pinned_components(pins)
        except Exception as e:           # whatever it is: the way back must not be skipped
            self.r.add(NAME, tr("Flow"), FAIL, tr("unexpected error: {type}: {e}", type=type(e).__name__, e=str(e)[:200]))
        if self.dry_run:
            return
        if self._failed():
            if switched:                 # first of all; the mark is there since before the switch
                try:
                    self._apps_back(previous, current, migrated=pins["open-webui"] != current)
                except Exception as e:
                    self.r.add(NAME, "Rollback", FAIL, tr("stopped ({type}: {e}) — please check. Database backup: {backup}",
                                                     type=type(e).__name__, e=str(e)[:200], backup=self.backup))
            else:
                save_state(STATE, {"failed": tag})
            log_change(NAME, previous, tag, "auto", "failed",
                       "; ".join(c.message for c in self.r.checks if c.level == FAIL))
            return
        if git("rev-parse", "HEAD")[1] != self.commit:
            rc, out = git("-c", "advice.detachedHead=false", "checkout", "--quiet", "--detach", self.commit)
            if rc != 0:
                why = tr("git checkout {tag} failed: {out}", tag=tag, out=out[-150:])
                save_state(STATE, {})    # the next run tries it again
                log_change(NAME, previous, tag, "auto", "incomplete", tr("cluster on {tag}, scripts and gateway not yet: {why}", tag=tag, why=why))
                return self.r.add(NAME, "Repo", FAIL, tr("{why}. The cluster runs on {tag}, scripts and gateway are still on "
                                                     "the old state; the next run catches up",
                                                     why=why, tag=tag))
            switched = True
        if switched:   # also when the checkout already was on that commit
            log_change(NAME, previous, tag, "auto", "ok", tr("scripts and gateway: active after the next ai start"))
        save_state(STATE, {})
        self.r.add(NAME, "Version", OK, tr("on {tag}", tag=tag))

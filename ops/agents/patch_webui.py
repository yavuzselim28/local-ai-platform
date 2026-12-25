"""Patch agent: Open WebUI through GitOps — database backup → commit → ArgoCD → check, else git revert and database back."""
from __future__ import annotations

import re
from pathlib import Path

from agents import webui_db
from agents.health import _gh_releases, _image_tag
from agents.patch_base import Component
from i18n import tr
from lib import (FAIL, OK, WARN, WEBUI_APP, WEBUI_NS, WEBUI_URL, WEBUI_VALUES, Unverified, argo_app, argo_refresh, gitops_push,
                 gitops_revert, http_json, log_change, version_kind)


def set_webui_image(text: str, version: str) -> str:
    return re.sub(r"(open-webui/open-webui:)v?[0-9][\w.\-]*", rf"\g<1>{version}", text)


def argo_deployed(app: str, commit: str) -> bool:
    a = argo_app(app)
    return a.get("revision") == commit and a.get("sync") == "Synced" and a.get("health") == "Healthy"


class OpenWebUI(Component):
    backup = staticmethod(lambda: webui_db.backup())
    restore = staticmethod(lambda path, version: webui_db.restore(path, version))
    rollout = staticmethod(lambda: webui_db.rollout())
    started = staticmethod(lambda version: webui_db.started(version))
    pulled = staticmethod(lambda version: webui_db.pulled(version))
    migrated = staticmethod(lambda backup: webui_db.migrated(backup))

    def db_back(self, switched_back, version: str, new: str, backup: Path, rollout: str,
                      started: bool | None) -> tuple[bool, str]:
        """Rollback of patch and release run: restore the database, but only once the old version is confirmed.
        Otherwise the new version could still start and migrate the restored file again.
        rollout: rollout() before the update. Still the same → the new version was never rolled out,
        unless `started` proves the opposite.
        started: started(new) before the switch back. Only a version that ran can have migrated the database;
        otherwise restoring would just lose the newest chats. Unknown → a human decides."""
        if not self.job.wait(switched_back, 300, 3):
            return False, tr("switch back to {version} not confirmed after 5 min, so the database was left alone",
                             version=version)
        now = self.rollout()
        if not rollout or not now:
            return False, tr("cannot be told whether the new version ran, so the database was left alone")
        if now == rollout and started is not True:
            return True, tr("unchanged, the new version never started")
        if started is False and self.pulled(new) is not False:   # its image arrived after we looked
            started = None
        if started is False:
            return True, tr("left alone, the container of the new version never started")
        if started is None:
            return False, (tr("cannot be told whether the new version ran, so the database was left alone (restoring "
                              "would delete chats since the backup)"))
        if self.migrated(backup) is False:
            return True, tr("left alone, the new version did not change its structure, so no chat is lost")
        ok, detail = self.restore(backup, version)
        return ok, tr("restored from {detail}; chats since that backup are in webui.db.failed on the volume", detail=detail) if ok else detail

    def update(self) -> None:
        current = _image_tag(WEBUI_NS, WEBUI_APP)
        tags = _gh_releases("open-webui/open-webui", 5)
        latest = tags[0].lstrip("v") if tags else ""
        if not current or not latest:
            return self.r.add("Open WebUI", "Version", WARN, tr("version cannot be determined"))
        if not version_kind(current, latest):
            return self.r.add("Open WebUI", "Version", OK, tr("up to date ({current})", current=current))
        self.act(tr("Open WebUI {current} → {latest} (database backup → commit → ArgoCD → version check; git revert on "
                    "failure)",
                    current=current, latest=latest))
        if self.dry_run:
            return
        rollout = self.rollout()
        if not rollout:   # a rollback could not tell later whether the new version ran
            return self.r.add("Open WebUI", "Update", WARN, tr("starting state not readable — update NOT installed"))
        backup = self.backup()
        if not backup:
            return self.r.add("Open WebUI", "Backup", FAIL, tr("database backup failed — update NOT installed"))
        ok, commit = gitops_push(WEBUI_VALUES, lambda t: set_webui_image(t, latest),
                                 f"chore: Open WebUI {current} → {latest} (Ops-Agent)\n\nDatabase backup: {backup.name}")
        if not ok and isinstance(commit, Unverified):   # it may be public, then ArgoCD is already rolling it out
            detail = tr("{current} → {latest}: unclear whether it was installed ({commit}). Please check GitHub and "
                        "ArgoCD. Database backup: {backup}",
                        current=current, latest=latest, commit=commit, backup=backup)
            log_change("Open WebUI", current, latest, "auto", "failed", detail)
            return self.r.add("Open WebUI", "Update", FAIL, detail)
        if not ok:
            return self.r.add("Open WebUI", "Update", WARN, tr("{current} → {latest} not installed: {commit}", current=current, latest=latest, commit=commit))
        self.act(tr("committed and pushed: Open WebUI {current} → {latest} ({commit}) — ArgoCD rolls it out",
                    current=current, latest=latest, commit=commit[:7]))

        def healthy() -> bool:
            v = http_json(f"{WEBUI_URL}/api/version", timeout=5)
            return argo_deployed(WEBUI_APP, commit) and bool(v) and v.get("version") == latest
        argo_refresh(WEBUI_APP)
        if self.job.wait(healthy, 600, 10):
            self.r.add("Open WebUI", "Update", OK, tr("{current} → {latest} through ArgoCD (commit {commit}, backup: "
                                                     "{name})",
                                                     current=current, latest=latest, commit=commit[:7], name=backup.name))
            log_change("Open WebUI", current, latest, "auto", "ok", tr("commit {commit}, database backup {name}", commit=commit[:7], name=backup.name))
            return
        started = self.started(latest)   # before its pods are gone
        # back: undo the commit, ArgoCD rolls the old state out
        ok, rev = gitops_revert(commit, f"revert: Open WebUI {latest} not healthy → back to {current} (Ops-Agent)")
        back, restored, why = False, False, tr("git revert failed")
        if ok:
            argo_refresh(WEBUI_APP)
            restored, why = self.db_back(lambda: argo_app(WEBUI_APP).get("revision") == rev
                                               and _image_tag(WEBUI_NS, WEBUI_APP) == current, current, latest, backup, rollout, started)
            back = restored and self.job.wait(lambda: argo_deployed(WEBUI_APP, rev) and
                              (http_json(f"{WEBUI_URL}/api/version", timeout=5) or {}).get("version")
                              == current, 600, 10)
        detail = (tr("{latest} not healthy → git revert ({rev}), ArgoCD back to {current}",
                     latest=latest, rev=rev[:7], current=current) if back else
                  tr("{latest} not healthy and rollback NOT confirmed ({rev}) — please check: argocd.local",
                     latest=latest, rev=rev))
        detail += (tr(". Database {why} (backup: {backup})", why=why, backup=backup) if restored else
                   tr(". Database: restore not confirmed ({why}) — backup: {backup}", why=why, backup=backup))
        self.r.add("Open WebUI", "Update", FAIL, detail)
        log_change("Open WebUI", current, latest, "auto", "rolled back" if back else "failed", detail)

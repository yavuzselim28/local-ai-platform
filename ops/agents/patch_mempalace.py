"""Patch agent: MemPalace — a backup on every run; an update is tested, otherwise version and data go back together."""
from __future__ import annotations

import os
import tarfile
import tempfile
import zlib
from datetime import datetime
from pathlib import Path

from agents.patch_base import Component, pipx_install
from i18n import tr
from lib import (BACKUP_DIR, FAIL, INFO, MEMPALACE_HOME, MEMPALACE_LABEL, MEMPALACE_PY, MEMPALACE_PYTHON, MEMPALACE_URL, OK,
                 http_json, http_status, load_state, log_change, new_backup, private_file, prune_backups, run, save_state, version_kind)

KEEP_BACKUPS = 14              # one per day, clearly longer than the week between two trials (agents/recovery.py)
LAUNCHD_UNKNOWN = 113          # exit code of "launchctl print" for a service that is not loaded


class MemPalace(Component):
    start = True      # start the service at the end of the run? Not while software and data may not fit together

    def _service(self, start: bool) -> bool:
        """Stop/start the launchd service; True if confirmed. bootout returns before the service is fully gone — an
        immediate bootstrap then fails (measured 2026-12-02); so wait for it to disappear and retry the start."""
        domain, service = f"gui/{os.getuid()}", f"gui/{os.getuid()}/{MEMPALACE_LABEL}"
        state = lambda: run(["launchctl", "print", service], timeout=10)[0]   # noqa: E731
        loaded = lambda: state() == 0   # noqa: E731
        if not start:
            run(["launchctl", "bootout", service], timeout=60)
            return self.job.wait(lambda: state() == LAUNCHD_UNKNOWN, 30, 1)   # a hanging launchctl is no proof
        plist = str(Path.home() / f"Library/LaunchAgents/{MEMPALACE_LABEL}.plist")
        return self.job.wait(lambda: loaded() or run(["launchctl", "bootstrap", domain, plist], timeout=30)[0] == 0, 30, 2)

    def _ok(self) -> tuple[bool, str]:
        """Service responds, database intact and a search works (read-only, writes nothing)."""
        if not self.job.wait(lambda: http_status(f"{MEMPALACE_URL}/healthz") == 200, 90, 3):
            return False, tr("service does not start (log: ~/Library/Logs/mempalace.log)")
        st = http_json(f"{MEMPALACE_URL}/statusz") or {}
        if not st.get("palace", {}).get("sqlite_integrity", {}).get("ok"):
            return False, tr("integrity check failed")
        reply = http_json(f"{MEMPALACE_URL}/mcp", timeout=60, data={
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "mempalace_search", "arguments": {"query": "ops test", "limit": 1}}})
        if not reply or "result" not in reply or reply["result"].get("isError"):
            return False, tr("search failed: {reply}", reply=str(reply)[:150])
        return True, st.get("server", {}).get("version", "?")

    def backup(self) -> Path | None:
        """Stopped service → consistent copy of ~/.mempalace (palace + configuration), keep the last KEEP_BACKUPS and the proven one."""
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        dest = new_backup(BACKUP_DIR, "mempalace", ".tar.gz")
        try:
            with private_file(dest) as part, tarfile.open(part, "w:gz") as tar:
                tar.add(MEMPALACE_HOME, arcname=".mempalace", filter=lambda t: None if "/locks" in t.name else t)
        except OSError:
            return None
        prune_backups(BACKUP_DIR, "mempalace", ".tar.gz", KEEP_BACKUPS)
        return dest

    @staticmethod
    def _restore(backup: Path) -> str:
        """Exchange the palace for the one in the backup, "" if done. Unpacked next to it first: whatever fails, the
        palace is a complete one, before or after."""
        broken = MEMPALACE_HOME.with_name(f".mempalace.broken-{datetime.now():%Y%m%d%H%M%S}")
        try:
            with tempfile.TemporaryDirectory(prefix=".mempalace.restore-", dir=MEMPALACE_HOME.parent) as d:
                with tarfile.open(backup) as tar:
                    tar.extractall(d, filter="data")
                new = Path(d) / ".mempalace"
                if not (new / "palace/chroma.sqlite3").is_file():
                    return tr("the archive contains no palace")
                MEMPALACE_HOME.rename(broken)
                try:
                    new.rename(MEMPALACE_HOME)
                except OSError:
                    broken.rename(MEMPALACE_HOME)
                    raise
        except (OSError, EOFError, tarfile.TarError, zlib.error) as e:
            return f"{type(e).__name__}: {e}"[:200]
        return ""

    def update(self) -> None:
        if not MEMPALACE_PY.exists():
            return self.r.add("MemPalace", "Installation", INFO, tr("not installed (memory/install.sh)"))
        rc, current = run([str(MEMPALACE_PY), "-c", "import mempalace; print(mempalace.__version__)"], timeout=60)
        latest = self.job.wanted("mempalace")
        update = rc == 0 and latest and version_kind(current, latest)
        self.act(tr("back up MemPalace (service stopped briefly)") + (tr(", then {current} → {latest} with a test, otherwise rollback",
                                                     current=current, latest=latest)
                                                              if update else ""))
        if self.dry_run:
            return
        if held := load_state("mempalace").get("held"):   # software and data of an earlier run may not fit together
            if run(["launchctl", "print", f"gui/{os.getuid()}/{MEMPALACE_LABEL}"], timeout=10)[0] != 0 or not self._ok()[0]:
                return self.r.add("MemPalace", tr("Service"), FAIL, tr("stays stopped, neither backup nor update. {held} Then start it by "
                                                     "hand (memory/install.sh); if it runs without errors, the next run "
                                                     "continues normally",
                                                     held=held))
            save_state("mempalace", {})
        self.start = True
        try:
            if not self._service(start=False):   # copying a palace in use gives an inconsistent backup
                return self.r.add("MemPalace", "Backup", FAIL, tr("service could not be stopped — neither backup nor update"))
            backup = self.backup()
            if not backup:
                return self.r.add("MemPalace", "Backup", FAIL, tr("backup failed — no update"))
            self.r.add("MemPalace", "Backup", OK, backup.name)
            if not update:
                return
            try:     # before the first change, for the next runs too: only a confirmed end takes it away again
                save_state("mempalace", {"held": tr("The update {current} → {latest} was not safely completed or taken "
                                                    "back. First install {current} and restore the palace from {backup}.",
                                                    current=current, latest=latest, backup=backup)})
            except OSError as e:
                return self.r.add("MemPalace", "Update", FAIL, tr("no update, state cannot be saved: {e}", e=e))
            self.start = False                           # until software and data are known to fit together
            self._install(current, latest, backup)
        finally:
            if self.start:
                self._service(start=True)
                ok, detail = self._ok()
                if not ok:
                    self.r.add("MemPalace", tr("Service"), FAIL, detail)
                elif load_state("mempalace"):            # only now it is proven that software and data fit together
                    save_state("mempalace", {})

    def _install(self, current: str, latest: str, backup: Path) -> None:
        """Service is stopped: install the new version and try it, otherwise back."""
        rc, out = run(pipx_install("mempalace", latest, MEMPALACE_PYTHON), timeout=900)
        if rc == 0:
            ok, detail = self._ok() if self._service(start=True) else (False, tr("the service could not be started"))
            if ok and detail != latest:      # e.g. another process answers on this port
                ok, detail = False, tr("version {detail} answers", detail=detail)
            if ok:
                self.start = True
                log_change("MemPalace", current, latest, "auto", "ok", f"backup {backup.name}")
                return self.r.add("MemPalace", "Update", OK, tr("{current} → {latest}, service and search ok", current=current, latest=latest))
            if not self._service(start=False):   # never exchange the palace under a running service
                detail = (tr("{latest} faulty ({detail}), rollback NOT possible: the service could not be stopped — "
                             "backup: {backup}",
                             latest=latest, detail=detail, backup=backup))
                log_change("MemPalace", current, latest, "auto", "failed", detail)
                return self.r.add("MemPalace", "Update", FAIL, detail)
        else:
            detail = out[-200:]
        self._roll_back(current, latest, backup, detail, ran=rc == 0)

    def _roll_back(self, current: str, latest: str, backup: Path, detail: str, ran: bool) -> None:
        """Old software, then old data. ran: the new version may have migrated the palace."""
        rc, out = run(pipx_install("mempalace", current, MEMPALACE_PYTHON), timeout=900)
        installed = run([str(MEMPALACE_PY), "-c", "import mempalace; print(mempalace.__version__)"], timeout=60)
        if rc != 0 or installed != (0, current):   # the old data under the new software would be migrated again
            self.start = not ran and installed == (0, current)   # e.g. no network: nothing was replaced, neither software nor data
            detail = (tr("{latest} faulty ({detail}), reinstalling {current} NOT confirmed: {out} — palace left "
                         "alone, service {state}, backup: {backup}",
                         latest=latest, detail=detail, current=current, out=out[-150:], state=tr("keeps running") if self.start else tr("stays stopped"), backup=backup))
            log_change("MemPalace", current, latest, "auto", "failed", detail)
            return self.r.add("MemPalace", "Update", FAIL, detail)
        if why := self._restore(backup):   # the new version may already have migrated the palace
            detail = (tr("{latest} faulty ({detail}), {current} is back, but the palace is not ({why}). The service "
                         "stays stopped, palace unchanged, backup: {backup}",
                         latest=latest, detail=detail, current=current, why=why, backup=backup))
            log_change("MemPalace", current, latest, "auto", "failed", detail)
            return self.r.add("MemPalace", "Update", FAIL, detail)
        self.start = True
        ok, now = self._ok() if self._service(start=True) else (False, tr("the service could not be started"))
        if ok and now != current:
            ok, now = False, tr("version {detail} answers", detail=now)
        # "rolled back" only if the old version really works again
        log_change("MemPalace", current, latest, "auto", "rolled back" if ok else "failed",
                   tr("palace from {name}; {detail}", name=backup.name, detail=detail) + ("" if ok else tr("; afterwards: {now}", now=now)))
        self.r.add("MemPalace", "Update", FAIL, tr("{latest} faulty → back to {current}, palace from {name}", latest=latest, current=current, name=backup.name)
                   + (tr(" restored. {detail}", detail=detail) if ok else tr(", but it does NOT run ({now}) — please check", now=now)))

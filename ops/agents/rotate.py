"""Rotation agent: replaces the gateway API key without downtime, every ROTATE_AFTER_DAYS or on demand (ai ops rotate).

The key is used in four places; the order below keeps every chat working at every moment, and each step that
fails undoes the ones before it:

  1. key file (~/Library/Application Support/ai-gateway/api-key): "new\\nold" — the gateway accepts both
     (re-read on change, scripts/gateway/auth.py), local clients already send the new one
  2. git: secrets/gateway-key.enc.yaml re-encrypted with SOPS (public keys only, no passphrase) → commit + push
  3. cluster: ArgoCD app "secrets" syncs the secret (checked; Open WebUI only reads it on a fresh database)
  4. Open WebUI: connection to the gateway + OCR token via its admin API (both live in its database)
     → checked with a real chat through Open WebUI
  5. key file: only "new" — the old key is rejected from now on (checked)

Secrets never appear in logs, reports, the change history or process arguments — only short fingerprints
(sha256, 8 hex digits). The Open WebUI admin API key is read from the macOS keychain (see docs/runbooks).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

from lib import (ENV, FAIL, INFO, OK, REPO_DIR, WARN, WEBUI_URL, Result, Unverified, argo_refresh, gitops_push,
                 gitops_revert, load_state, log_change, run, save_state)
from i18n import N_, tr  # noqa: E402

sys.path.insert(0, str(REPO_DIR / "scripts"))
from settings import updates  # noqa: E402

COMPONENT = N_("Gateway key")     # stored like this in the change log, translated where it is shown
ROTATE_AFTER_DAYS = int(os.environ.get("OPS_ROTATE_AFTER_DAYS", "90"))
SECRET_FILE = REPO_DIR / "secrets" / "gateway-key.enc.yaml"
SECRET_NAME, SECRET_NAMESPACE = "gateway-key", "ai"
GATEWAY_URL = "http://127.0.0.1:8083"
GATEWAY_CONNECTION = ":8083"            # Open WebUI connection that points to the gateway (by its base URL)
WEBUI_TOKEN_SERVICE = "ai-ops-openwebui-admin"   # macOS keychain item with the Open WebUI admin API key
WEBUI_CHECK_MODEL = "qwen-fast"
STATE = "rotation"                      # ops/state/rotation.json: {"gateway-key": {"rotated": iso, "commit": …}}
SYNC_TIMEOUT_S = 180

SECRET_TEMPLATE = """\
# Gateway API key (scripts/gateway/config.py, key_ring) — rotated by the ops agent (ops/agents/rotate.py),
# see docs/runbooks/secret-rotation.md. On a new Mac:
#   sops -d --extract '["stringData"]["api-key"]' secrets/gateway-key.enc.yaml > ~/Library/Application\\ Support/ai-gateway/api-key
# Open WebUI reads it via openWebui.gatewayKeySecret: gateway-key in charts/open-webui/values.yaml.
apiVersion: v1
kind: Secret
metadata:
  name: {name}
  namespace: {namespace}
type: Opaque
stringData:
  api-key: {value}
"""


def fingerprint(secret: str) -> str:
    """Short, non-reversible label for a secret in logs and reports."""
    return hashlib.sha256(secret.encode()).hexdigest()[:8] if secret else "—"


# ── Building blocks (each replaceable in tests) ─────────────────
class KeyFile:
    """The gateway's key file: one key per line, first = current. Written atomically, readable by the owner only."""

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def read(self) -> list[str]:
        try:
            text = self.path.read_text()
        except FileNotFoundError:
            return []
        return [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]

    def write(self, keys: list[str]) -> None:
        tmp = self.path.with_name(f".{self.path.name}.tmp{os.getpid()}")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write("".join(f"{k}\n" for k in keys))
        os.replace(tmp, self.path)

    def age_days(self) -> float | None:
        try:
            return (time.time() - self.path.stat().st_mtime) / 86400
        except FileNotFoundError:
            return None


class WebUI(Protocol):
    def gateway_key(self) -> str: ...
    def ocr_token(self) -> str: ...
    def set_gateway_key(self, key: str) -> None: ...
    def set_ocr_token(self, key: str) -> None: ...
    def chat_ok(self) -> bool: ...


class WebUIError(RuntimeError):
    pass


class OpenWebUI:
    """Minimal client for the Open WebUI admin API (0.14): the gateway connection's key and the OCR token."""

    def __init__(self, url: str, token: str, timeout: float = 20, chat_timeout: float = 180):
        self.url, self.token, self.timeout, self.chat_timeout = url.rstrip("/"), token, timeout, chat_timeout

    def _call(self, path: str, data: dict | None = None, timeout: float | None = None) -> dict:
        req = urllib.request.Request(
            self.url + path, data=json.dumps(data).encode() if data is not None else None,
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise WebUIError(f"{path}: HTTP {e.code}") from None
        except (OSError, ValueError) as e:
            raise WebUIError(f"{path}: {e}") from None

    def _openai(self) -> tuple[dict, int]:
        cfg = self._call("/openai/config")
        urls = cfg.get("OPENAI_API_BASE_URLS") or []
        idx = [i for i, u in enumerate(urls) if GATEWAY_CONNECTION in u]
        if len(idx) != 1:
            raise WebUIError(tr("the connection to the gateway ({gateway_connection}) was not found unambiguously",
                                gateway_connection=GATEWAY_CONNECTION))
        return cfg, idx[0]

    def gateway_key(self) -> str:
        cfg, i = self._openai()
        keys = cfg.get("OPENAI_API_KEYS") or []
        return keys[i] if i < len(keys) else ""

    def set_gateway_key(self, key: str) -> None:
        cfg, i = self._openai()
        keys = list(cfg.get("OPENAI_API_KEYS") or [])
        keys += [""] * (len(cfg["OPENAI_API_BASE_URLS"]) - len(keys))
        keys[i] = key
        self._call("/openai/config/update", {   # the endpoint replaces the whole list → send everything back
            "ENABLE_OPENAI_API": cfg.get("ENABLE_OPENAI_API"), "OPENAI_API_BASE_URLS": cfg["OPENAI_API_BASE_URLS"],
            "OPENAI_API_KEYS": keys, "OPENAI_API_CONFIGS": cfg.get("OPENAI_API_CONFIGS") or {}})

    def ocr_token(self) -> str:
        return self._call("/api/v1/retrieval/config").get("PADDLEOCR_VL_TOKEN") or ""

    def set_ocr_token(self, key: str) -> None:
        self._call("/api/v1/retrieval/config/update", {"PADDLEOCR_VL_TOKEN": key})   # partial update

    def chat_ok(self) -> bool:
        """A real chat through Open WebUI → gateway → model. "ping" is too short to be filed in memory."""
        try:
            r = self._call("/api/chat/completions", {"model": WEBUI_CHECK_MODEL, "stream": False, "max_tokens": 5,
                                                     "messages": [{"role": "user", "content": "ping"}]},
                           timeout=self.chat_timeout)
        except WebUIError:
            return False
        return bool(r.get("choices"))


def keychain_get(service: str) -> str:
    """Secret from the login keychain ("" if missing). Runs as the logged-in user, also under launchd."""
    rc, out = run(["security", "find-generic-password", "-s", service, "-w"], timeout=10, stderr=False)
    return out.strip() if rc == 0 else ""


def keychain_set(service: str, secret: str) -> bool:
    """Store/replace a secret in the login keychain. Passed via stdin (security -w without a value prompts),
    so it never shows up in the process list."""
    p = subprocess.run(["security", "add-generic-password", "-U", "-a", "ops", "-s", service, "-w"],
                       input=f"{secret}\n{secret}\n", capture_output=True, text=True, timeout=10, env=ENV)
    return p.returncode == 0


def clipboard_get() -> str:
    return subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5).stdout


def clipboard_clear() -> None:
    subprocess.run(["pbcopy"], input="", text=True, timeout=5)


ADMIN_KEY_FORMAT = re.compile(r"sk-[A-Za-z0-9]{20,}")


def store_admin_key(paste: Callable[[], str] = clipboard_get, store: Callable[[str, str], bool] = keychain_set,
                    clear: Callable[[], None] = clipboard_clear,
                    check: Callable[[str], str] | None = None) -> tuple[bool, str]:
    """ai ops admin-key: Open WebUI admin key from the clipboard → validated → tested → keychain → clipboard cleared.
    Never overwrites a working key with something that is not a valid, accepted admin key."""
    key = "".join(paste().split())
    if not ADMIN_KEY_FORMAT.fullmatch(key):
        what = (tr("hidden dots (•••) — use the copy icon next to the key in Open WebUI")
                if "•" in key else tr("empty") if not key else tr("{count} characters, does not start with sk-", count=len(key)))
        return False, tr("There is no Open WebUI key on the clipboard ({what}). Keychain unchanged.", what=what)
    check = check or (lambda k: _admin_key_problem(OpenWebUI(WEBUI_URL, k)))
    problem = check(key)
    if problem:
        return False, tr("Open WebUI does not accept the key ({problem}). Keychain unchanged.", problem=problem)
    if not store(WEBUI_TOKEN_SERVICE, key):
        return False, tr("Saving to the keychain failed.")
    clear()
    return True, tr("Admin key checked and saved to the keychain, clipboard cleared.")


def _admin_key_problem(webui: OpenWebUI) -> str:
    try:
        webui.gateway_key()
        return ""
    except WebUIError as e:
        return str(e)


def secret_yaml(value: str) -> str:
    return SECRET_TEMPLATE.format(name=SECRET_NAME, namespace=SECRET_NAMESPACE, value=value)


def sops_encrypt(value: str) -> str:
    """Encrypted secret file for the new value, by the rules in .sops.yaml (public keys only, no passphrase).
    The plaintext goes through stdin — never onto disk or into process arguments."""
    p = subprocess.run(["sops", "--encrypt", "--filename-override", str(SECRET_FILE.relative_to(REPO_DIR)),
                        "--input-type", "yaml", "--output-type", "yaml", "/dev/stdin"],
                       input=secret_yaml(value), capture_output=True, text=True, timeout=60, cwd=REPO_DIR, env=ENV)
    if p.returncode != 0 or "ENC[" not in p.stdout:
        # Never stdout, and nothing in stderr that could be a key: this text ends up in reports and the change log
        why = re.sub(r"[0-9A-Za-z+/=_-]{16,}", "***", p.stderr.replace(value, "***")).strip()
        raise RuntimeError(tr("sops: exit {returncode} {why}", returncode=p.returncode, why=why[-200:]).strip())
    return p.stdout


def gateway_status(key: str) -> int | None:
    """HTTP status of an authenticated gateway request with this key (None = gateway unreachable)."""
    req = urllib.request.Request(f"{GATEWAY_URL}/v1/models", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return None


def cluster_secret_fingerprint() -> str:
    rc, out = run(["kubectl", "-n", SECRET_NAMESPACE, "get", "secret", SECRET_NAME, "-o",
                   "jsonpath={.data.api-key}"], timeout=20, stderr=False)
    if rc != 0 or not out:
        return ""
    return fingerprint(base64.b64decode(out).decode())


def wait_for_cluster(expected_fp: str, timeout: float = SYNC_TIMEOUT_S) -> bool:
    argo_refresh("secrets")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cluster_secret_fingerprint() == expected_fp:
            return True
        time.sleep(5)
    return False


def wait_for_gateway(key: str, expected: int, timeout: float = 10) -> bool:
    deadline = time.time() + timeout
    while True:
        if gateway_status(key) == expected:
            return True
        if time.time() > deadline:
            return False
        time.sleep(0.5)


def key_is_shared() -> bool:
    """Do several clusters use this key? .sops.yaml names my own key + one per cluster. Not readable: assume so.
    All rules count: with a rule for something else it may say yes for nothing, but never no by mistake.
    Expects what scripts/sops-setup.sh sets up: every cluster has a key of its own."""
    try:
        rules = [line for line in (REPO_DIR / ".sops.yaml").read_text().splitlines() if not line.lstrip().startswith("#")]
    except OSError:
        return True
    return len({f.upper() for f in re.findall(r"\b[0-9A-Fa-f]{40}\b", "\n".join(rules))}) != 2


# ── Rotation ────────────────────────────────────────────────────
@dataclass
class Deps:
    """Everything the rotation touches outside its own logic — real implementations by default."""
    key_file: KeyFile
    webui: Callable[[], WebUI | None]                  # None = no admin API key available
    encrypt: Callable[[str], str] = sops_encrypt
    push: Callable[[Path, Callable[[str], str], str], tuple[bool, str]] = gitops_push
    revert: Callable[[str, str], tuple[bool, str]] = gitops_revert
    cluster_synced: Callable[[str], bool] = wait_for_cluster
    gateway_accepts: Callable[[str, int], bool] = wait_for_gateway
    new_key: Callable[[], str] = field(default=lambda: secrets.token_hex(32))
    secret_file: Path = SECRET_FILE
    shared: Callable[[], bool] = key_is_shared


def default_deps() -> Deps:
    sys.path.insert(0, str(REPO_DIR / "scripts"))
    from gateway import config
    token = keychain_get(WEBUI_TOKEN_SERVICE)
    return Deps(key_file=KeyFile(config.GATEWAY_KEY_FILE), webui=lambda: OpenWebUI(WEBUI_URL, token) if token else None)


def readiness(deps: Deps, key: str, also: list[str] | None = None) -> tuple[str, WebUI | None]:
    """Can a rotation run right now? Read-only: "" = ready (with the Open WebUI client), else the reason.
    also: further keys the gateway accepts, left by an interrupted rotation; Open WebUI may use any of them.
    Shared by the rotation's precondition and the daily health check, so both always agree."""
    webui = deps.webui()
    if webui is None:
        return (tr("no Open WebUI admin key in the keychain ({webui_token_service}) — copy the key, then: ai ops admin-key "
                   "(setup: docs/runbooks/secret-rotation.md)",
                   webui_token_service=WEBUI_TOKEN_SERVICE)), None
    try:   # everything must use the same key, otherwise a rotation would break something
        in_sync = {webui.gateway_key(), webui.ocr_token()} <= {key, *(also or [])}
    except WebUIError as e:
        hint = (tr(" — copy a new admin key, then: ai ops admin-key")
                if any(c in str(e) for c in ("HTTP 401", "HTTP 403")) else "")
        return tr("Open WebUI not reachable or admin key invalid ({e}){hint}", e=e, hint=hint), None
    if not in_sync:
        return tr("Open WebUI uses another key than the gateway — align them first"), None
    if not deps.gateway_accepts(key, 200):
        return tr("the gateway does not accept the current key (is it running? ai start)"), None
    return "", webui


def check_rotation_ready(r: Result, deps: Deps | None = None) -> None:
    """Daily health check: is the next rotation (90-day or emergency "ai ops rotate") able to run?
    Finds a deleted/replaced admin key or a hand-edited Open WebUI the next day, not after 90 days."""
    deps = deps or default_deps()
    keys = deps.key_file.read()
    if not keys:
        r.add("Secrets", "Rotation", INFO, tr("gateway without a key — nothing to rotate"))
        return
    why, _ = readiness(deps, keys[0], keys)
    if why:
        r.add("Secrets", "Rotation", WARN, tr("not ready: {why}", why=why))
        return
    probe = Rotator(Result(agent="probe"), deps)
    shared = tr(" — several clusters use the key, so only by hand: ai ops rotate") if deps.shared() else ""
    if open_case := probe.unfinished():
        r.add("Secrets", "Rotation", WARN, f"{open_case}{shared or tr(' — the next patch run rotates again')}")
        return
    age = probe.age_days() or 0
    r.add("Secrets", "Rotation", OK, tr("ready (admin key valid, Open WebUI in sync) — gateway key {age:.0f} days old, "
                                        "next rotation in {rotate_after_days:.0f} days{shared}",
                                        age=age, rotate_after_days=max(ROTATE_AFTER_DAYS - age, 0), shared=shared))


@dataclass
class Change:
    """One rotation on its way."""
    old: str = field(repr=False)          # the key Open WebUI really uses, what the way back leads to
    new: str = field(repr=False)
    keys: list[str] = field(repr=False)   # what the gateway accepted before; more than one: left by an interrupted rotation
    webui: WebUI
    trigger: str
    reason: str
    shared: bool                          # other clusters use the key too

    @property
    def label(self) -> str:
        return f"{fingerprint(self.old)} → {fingerprint(self.new)}"


class Rotator:
    def __init__(self, r: Result, deps: Deps | None = None, dry_run: bool = False,
                 after_days: int = ROTATE_AFTER_DAYS):
        self.r, self.deps, self.dry_run, self.after_days = r, deps or default_deps(), dry_run, after_days

    def act(self, text: str) -> None:
        self.r.actions.append((tr("[dry run] would: ") if self.dry_run else "") + text)

    # ── when ──────────────────────────────────────────────────
    def age_days(self) -> float | None:
        """Days since the last rotation (state), else since the key file was written; None = no key."""
        if not self.deps.key_file.read():
            return None
        rotated = load_state(STATE).get(SECRET_NAME, {}).get("rotated")
        if rotated:
            return (datetime.now() - datetime.fromisoformat(rotated)).total_seconds() / 86400
        return self.deps.key_file.age_days()

    def unfinished(self) -> str:
        """Why the last rotation is not complete, "" if it is."""
        if len(self.deps.key_file.read()) > 1:      # interrupted, or its way back was incomplete
            return tr("previous rotation not completed, the gateway accepts several keys")
        if load_state(STATE).get(SECRET_NAME, {}).get("unconfirmed"):
            return tr("not confirmed that the previous key is blocked")
        return ""

    def run_if_due(self) -> bool:
        age = self.age_days()
        if age is None:
            self.r.add("Secrets", tr(COMPONENT), INFO, tr("gateway without a key — nothing to rotate"))
            return True
        if why := self.unfinished():
            return self.rotate("auto", reason=why)
        if age < self.after_days:
            self.r.add("Secrets", tr(COMPONENT), OK, tr("{age:.0f} days old, rotation in {after_days:.0f} days", age=age, after_days=self.after_days - age))
            return True
        return self.rotate("auto", reason=tr("{age:.0f} days old (limit {after_days})", age=age, after_days=self.after_days))

    # ── how ───────────────────────────────────────────────────
    def rotate(self, trigger: str, reason: str = tr("started by hand")) -> bool:
        """Full rotation with rollback. True = rotated (or dry run passed its checks)."""
        c = self._prepare(trigger, reason)
        if not c:
            return False
        self.act(tr("rotate {component} ({reason}): {fingerprint} → new, without downtime",
                    component=tr(COMPONENT), reason=reason, fingerprint=fingerprint(c.old)))
        if self.dry_run:
            self.r.add("Secrets", tr(COMPONENT), OK, tr("dry run: requirements met, rotation possible"))
            return True
        c.new = self.deps.new_key()
        if not self._gateway_takes_both(c):
            return False
        commit = self._publish(c)
        if commit is None:
            return False
        # informational: Open WebUI reads the secret in the cluster only on a fresh database
        synced = self.deps.cluster_synced(fingerprint(c.new))
        if problem := self._switch_webui(c):
            return self._undo_webui(c, commit, problem)
        return self._finish(c, commit, synced)

    def _prepare(self, trigger: str, reason: str) -> Change | None:
        """Changes nothing. None: not possible, the reason is in the report."""
        d = self.deps
        keys = d.key_file.read()        # all of them stay valid until this rotation is through
        if not keys:
            self.r.add("Secrets", tr(COMPONENT), INFO, tr("gateway without a key — nothing to rotate"))
            return None
        if updates() == "release":   # the checkout sits on a tag, a rotated key could not be committed
            return self._skip(tr("in release mode the key comes from the release ({reason})", reason=reason))
        shared = d.shared()
        if shared and trigger == "auto":
            return self._skip(tr("several clusters use this key, Open WebUI of the others would lose its connection "
                                 "({reason}). By hand: ai ops rotate, then enter the new key there "
                                 "(docs/runbooks/secret-rotation.md)",
                                 reason=reason))
        why, webui = readiness(d, keys[0], keys)
        if why or webui is None:
            return self._skip(f"{why} ({reason})")
        try:
            old = webui.gateway_key()
        except WebUIError as e:
            return self._skip(f"{e} ({reason})")
        return Change(old=old, new="", keys=keys, webui=webui, trigger=trigger, reason=reason, shared=shared)

    def _gateway_takes_both(self, c: Change) -> bool:
        self.deps.key_file.write([c.new, *c.keys])
        if self.deps.gateway_accepts(c.new, 200):
            return True
        self.deps.key_file.write(c.keys)
        return self._failed(c, tr("the gateway does not accept the new key — the old one stays"), back=True)

    def _publish(self, c: Change) -> str | None:
        """Encrypted into git, the source of truth. The commit, None if that failed."""
        d = self.deps
        try:
            encrypted = d.encrypt(c.new)
        except (RuntimeError, OSError, subprocess.SubprocessError) as e:
            d.key_file.write(c.keys)
            self._failed(c, tr("encryption failed ({e}) — the old key stays", e=e), back=True)
            return None
        ok, commit = d.push(d.secret_file, lambda _old_text: encrypted,
                            f"chore(secrets): rotate gateway key {c.label} (Ops-Agent)")
        if ok:
            return commit
        if isinstance(commit, Unverified):   # the new key may be public already: throwing it away would lock us out
            self._failed(c, tr("{commit} — the gateway accepts both keys for now, Open WebUI uses the "
                               "old one. Please check the state on GitHub",
                               commit=commit), back=False)
        else:
            d.key_file.write(c.keys)
            self._failed(c, tr("{commit} — the old key stays", commit=commit), back=True)
        return None

    @staticmethod
    def _switch_webui(c: Change) -> str:
        """Both settings and a real chat; "" if everything uses the new key."""
        try:
            c.webui.set_gateway_key(c.new)
            c.webui.set_ocr_token(c.new)
            if c.webui.gateway_key() == c.new and c.webui.ocr_token() == c.new and c.webui.chat_ok():
                return ""
            return tr("a chat through Open WebUI with the new key failed")
        except WebUIError as e:
            return f"Open WebUI: {e}"

    def _finish(self, c: Change, commit: str, synced: bool) -> bool:
        """Only the new key from now on. True if the old one is proven to be refused."""
        d = self.deps
        d.key_file.write([c.new])
        old_rejected = all([d.gateway_accepts(k, 401) for k in c.keys])
        # Not confirmed = not finished: the old key is not kept anywhere to ask again later, so the next run rotates once more
        save_state(STATE, {**load_state(STATE), SECRET_NAME: {"rotated": datetime.now().isoformat(timespec="seconds"),
                                                              "commit": commit[:12], "fingerprint": fingerprint(c.new),
                                                              **({} if old_rejected else {"unconfirmed": True})}})
        notes = [] if synced else [tr("secret in the cluster not in sync yet (check the ArgoCD app secrets)")]
        if not old_rejected:
            notes.append(tr("NOT confirmed that the old key is blocked — check the gateway, the next run rotates again"))
        if c.shared:
            notes.append(tr("Open WebUI of the other clusters still needs the new key by hand "
                            "(docs/runbooks/secret-rotation.md)"))
        level = FAIL if not old_rejected else WARN if notes else OK
        self.r.add("Secrets", tr(COMPONENT), level, tr("rotated {label} (commit {commit}), Open WebUI switched", label=c.label, commit=commit[:7])
                   + (f" — {'; '.join(notes)}" if notes else ""))
        log_change(COMPONENT, fingerprint(c.old), fingerprint(c.new), c.trigger, "ok" if old_rejected else "unconfirmed",
                   f"Commit {commit[:7]}; {c.reason}" + (f"; {'; '.join(notes)}" if notes else ""))
        return old_rejected

    # ── outcomes ──────────────────────────────────────────────
    def _skip(self, why: str) -> None:
        self.r.add("Secrets", tr(COMPONENT), WARN, tr("rotation not possible: {why}", why=why))

    def _failed(self, c: Change, why: str, back: bool) -> bool:
        self.r.add("Secrets", tr(COMPONENT), WARN if back else FAIL, tr("rotation {label} stopped: {why}", label=c.label, why=why))
        log_change(COMPONENT, fingerprint(c.old), fingerprint(c.new), c.trigger,
                   "rolled back" if back else "failed", why)
        return False

    def _undo_webui(self, c: Change, commit: str, problem: str) -> bool:
        """Open WebUI did not take the new key: put everything back on the old one (both are still accepted).
        All keys from before stay: git may hold another one than Open WebUI."""
        webui, old = c.webui, c.old

        def restore(get: Callable[[], str], put: Callable[[str], None]) -> None:
            try:   # only what really changed — a setting that failed to change needs no reset
                if get() == old:
                    return
            except WebUIError:
                pass
            put(old)
            if get() != old:
                raise WebUIError(tr("old key not taken over"))

        undone = []
        for name, step in (("Open WebUI", lambda: (restore(webui.gateway_key, webui.set_gateway_key),
                                                   restore(webui.ocr_token, webui.set_ocr_token))),
                           ("Commit", lambda: self._revert(commit, c.label))):
            try:
                step()
                undone.append(name)
            except (WebUIError, RuntimeError) as e:
                problem += tr("; {name} NOT reset ({e})", name=name, e=e)
        back = undone == ["Open WebUI", "Commit"]
        if back:   # otherwise somebody may still use the new key: the gateway keeps accepting both
            self.deps.key_file.write(c.keys)
        return self._failed(c, f"{problem} — " + (tr("back to the old key") if back else
                            tr("clean-up incomplete, the gateway accepts both keys for now, please check!")), back=back)

    def _revert(self, commit: str, label: str) -> None:
        ok, out = self.deps.revert(commit, f"revert: gateway key rotation {label} (Ops-Agent, Rollback)")
        if not ok:
            raise RuntimeError(out)


def run_rotation(force: bool = False, dry_run: bool = False) -> Result:
    """Entry point for ops.py: due check (or forced rotation) as its own report section."""
    r = Result(agent="rotation" + (tr(" (dry run)") if dry_run else ""))
    rot = Rotator(r, dry_run=dry_run)
    rot.rotate("manual") if force else rot.run_if_due()
    return r

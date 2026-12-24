#!/usr/bin/env python3
"""ai-remote — Open WebUI vom iPhone/iPad/anderen Geräten nutzen, über Tailscale (privat, mit HTTPS).

  ai-remote          Zustand: Tailscale, Freigabe, Adresse fürs Handy, Sicherheitsprüfung
  ai-remote on       Freigabe einschalten: https://<mac>.<tailnet>.ts.net:8443 → Open WebUI (localhost:3000)
  ai-remote off      Freigabe ausschalten

Nur deine eigenen Tailscale-Geräte erreichen die Adresse ("tailscale serve"), nicht das Internet
("tailscale funnel" wird bewusst nicht benutzt). Die Freigabe bleibt über Neustarts bestehen; sie
funktioniert, solange der Mac wach ist und ai-start lief (Open WebUI auf localhost:3000).
Voraussetzungen: Tailscale-App angemeldet, HTTPS-Zertifikate im Tailnet erlaubt, Open-WebUI-Anmeldung an.
Auf dem iPhone: Tailscale-App (gleiches Konto) → Adresse in Safari öffnen → Teilen → "Zum Home-Bildschirm".
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

from settings import ENVIRONMENT

WEBUI_PORT = ENVIRONMENT.webui_port          # Open WebUI of this checkout
WEBUI = TARGET = f"http://localhost:{WEBUI_PORT}"
PORT = 8443   # not 443: Docker Desktop holds *:443 (ingress-nginx LoadBalancer) and intercepts the connections
APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"   # belongs to the running app service
DEFAULT_LOGIN = ("admin@localhost", "admin")                       # creates Open WebUI in no-login mode
GREEN, YELLOW, RED, DIM, BOLD, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"


def cli() -> str | None:
    import os
    return APP_CLI if os.path.exists(APP_CLI) else shutil.which("tailscale")


def ts(*args: str, timeout: float = 20) -> tuple[int, str]:
    exe = cli()
    if not exe:
        return 127, "Tailscale nicht installiert (brew install --cask tailscale-app)"
    try:
        p = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "Zeitüberschreitung"
    return p.returncode, (p.stdout + p.stderr).strip()


def status() -> dict:
    rc, out = ts("status", "--json")
    try:
        return json.loads(out) if rc == 0 or out.startswith("{") else {}
    except ValueError:
        return {}


def hostname(st: dict) -> str:
    return (st.get("Self") or {}).get("DNSName", "").rstrip(".")


def url(st: dict) -> str:
    return f"https://{hostname(st)}:{PORT}"


def serving(st: dict) -> bool | None:
    """True if a serve share points to Open WebUI, None if Tailscale doesn't answer (e.g. right after wake-up)."""
    rc, out = ts("serve", "status", "--json")
    if rc != 0 or not out.startswith("{"):
        return None
    return f":{PORT}" in out and (TARGET in out or f"127.0.0.1:{WEBUI_PORT}" in out)


def webui_auth() -> bool | None:
    try:
        with urllib.request.urlopen(f"{WEBUI}/api/config", timeout=5) as r:
            return bool(json.load(r)["features"]["auth"])
    except Exception:
        return None


def default_password_works() -> bool | None:
    """Is the initial password admin/admin still valid? (then change it before sharing) None = no clear answer."""
    data = json.dumps({"email": DEFAULT_LOGIN[0], "password": DEFAULT_LOGIN[1]}).encode()
    req = urllib.request.Request(f"{WEBUI}/api/v1/auths/signin", data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return True if r.status == 200 else None
    except urllib.error.HTTPError as e:
        return False if e.code in (400, 401, 403) else None      # Open WebUI answers 400 to a wrong password
    except Exception:
        return None


def problems(st: dict, en: bool = False) -> list[str]:
    """What stands in the way of safe sharing (empty = all good). en=True: English (ai-start output)."""
    out = []
    if st.get("BackendState") != "Running":
        state = st.get("BackendState") or ("off" if en else "aus")
        out.append(f"Tailscale not connected ({state}) — open the Tailscale app and sign in" if en else
                   f"Tailscale ist nicht verbunden ({state}) — Tailscale-App öffnen und anmelden")
    elif not st.get("CertDomains"):
        out.append("HTTPS certificates are off in the tailnet — https://login.tailscale.com/admin/dns → "
                   "enable “HTTPS Certificates”" if en else
                   "HTTPS-Zertifikate sind im Tailnet aus — https://login.tailscale.com/admin/dns → "
                   "„HTTPS Certificates“ aktivieren")
    auth = webui_auth()
    if auth is None:
        out.append(f"Open WebUI not reachable (localhost:{WEBUI_PORT}) — ai-start" if en else
                   f"Open WebUI nicht erreichbar (localhost:{WEBUI_PORT}) — ai-start")
    elif not auth:
        out.append("Open WebUI runs without login — set auth: \"True\" in charts/open-webui/values.yaml, then git commit + push"
                   if en else
                   "Open WebUI läuft ohne Anmeldung — in charts/open-webui/values.yaml auth: \"True\", dann git commit + push (ArgoCD rollt aus)")
    elif (works := default_password_works()) is None:
        out.append("Could not check whether Open WebUI still has the initial password — try again" if en else
                   "Nicht prüfbar, ob Open WebUI noch das Startpasswort hat — bitte erneut versuchen")
    elif works:
        out.append(f"Open WebUI still has the initial password (admin@localhost / admin) — change it at {WEBUI}"
                   if en else
                   "Open WebUI hat noch das Startpasswort (admin@localhost / admin) — "
                   f"unter {WEBUI} → Einstellungen → Konto ändern")
    return out


def show() -> int:
    st = status()
    on = serving(st)
    host = hostname(st)
    print(f"{BOLD}Handy-Zugriff (Tailscale){RESET}")
    print(f"  Tailscale:  {st.get('BackendState') or 'nicht erreichbar'}" + (f"  {DIM}({host}){RESET}" if host else ""))
    state = GREEN + 'an' if on else (YELLOW + 'unklar (Tailscale antwortet nicht)' if on is None else DIM + 'aus')
    print(f"  Freigabe:   {state}{RESET}")
    if on and host:
        print(f"  Adresse:    {BOLD}{url(st)}{RESET}")
    issues = problems(st)
    for p in issues:
        print(f"  {YELLOW}!{RESET} {p}")
    if on is False and not issues:
        print(f"  {DIM}bereit — einschalten mit: ai-remote on{RESET}")
    return 0


def brief(en: bool = False) -> int:
    """One line for ai-start (en=True: English); nothing if sharing was never set up."""
    st = status()
    if not serving(st):
        return 0
    issues = problems(st, en)
    label = "Phone access" if en else "Handy-Zugriff"
    if issues:
        print(f"{YELLOW}!{RESET} {label}: {issues[0]}")
    else:
        print(f"{GREEN}✓{RESET} {label} → {url(st)}")
    return 0


def turn_on() -> int:
    st = status()
    issues = problems(st)
    if issues:
        print(f"{RED}Nicht eingeschaltet:{RESET}")
        for p in issues:
            print(f"  - {p}")
        return 1
    rc, out = ts("serve", "--bg", f"--https={PORT}", TARGET, timeout=60)
    if rc != 0:
        print(f"{RED}tailscale serve fehlgeschlagen:{RESET}\n{out}")
        return 1
    print(f"{GREEN}Freigabe an:{RESET} {url(st)}  {DIM}(nur deine Tailscale-Geräte){RESET}")
    print("iPhone: Tailscale-App verbinden → Adresse in Safari öffnen → Teilen → „Zum Home-Bildschirm“")
    return 0


def turn_off() -> int:
    rc, out = ts("serve", f"--https={PORT}", "off")
    seen, state = ts("serve", "status", "--json")          # what counts is that nothing is shared any more
    if seen != 0 or not state.startswith("{") or f":{PORT}" in state:
        print(f"{RED}Abschalten nicht bestätigt, die Freigabe kann noch an sein:{RESET} {out if rc else state[-200:]}")
        return 1
    print("Freigabe aus.")
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd in ("-h", "--help"):
        print(__doc__.strip())
    elif cmd == "status":
        sys.exit(show())
    elif cmd in ("brief", "brief-en"):
        sys.exit(brief(en=cmd == "brief-en"))
    elif cmd == "on":
        sys.exit(turn_on())
    elif cmd == "off":
        sys.exit(turn_off())
    else:
        sys.exit(f"Unbekannt: {cmd} — ai-remote -h")

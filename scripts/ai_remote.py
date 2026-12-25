#!/usr/bin/env python3
"""ai remote — use Open WebUI from an iPhone/iPad/other devices, through Tailscale (private, with HTTPS).

  ai remote          state: Tailscale, access, address for the phone, security check
  ai remote on       turn access on: https://<mac>.<tailnet>.ts.net:8443 → Open WebUI (localhost:3000)
  ai remote off      turn access off

Only devices in your Tailscale network reach the address ("tailscale serve"), not the internet
("tailscale funnel" is deliberately not used). Access survives restarts; it works while the
Mac is awake and ai start has run (Open WebUI on localhost:3000).
Requirements: Tailscale app signed in, HTTPS certificates allowed in the tailnet, Open WebUI login on.
On the iPhone: Tailscale app (same account) → open the address in Safari → Share → "Add to Home Screen".
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.request

from i18n import tr
from settings import ENVIRONMENT

WEBUI_PORT = ENVIRONMENT.webui_port          # Open WebUI of this checkout
WEBUI = TARGET = f"http://localhost:{WEBUI_PORT}"
PORT = 8443   # not 443: Docker Desktop holds *:443 (LoadBalancer of the gateway) and intercepts the connections
APP_CLI = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"   # belongs to the running app service
DEFAULT_LOGIN = ("admin@localhost", "admin")                       # creates Open WebUI in no-login mode
GREEN, YELLOW, RED, DIM, BOLD, RESET = "\033[32m", "\033[33m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"


def cli() -> str | None:
    import os
    return APP_CLI if os.path.exists(APP_CLI) else shutil.which("tailscale")


def ts(*args: str, timeout: float = 20) -> tuple[int, str]:
    exe = cli()
    if not exe:
        return 127, tr("Tailscale not installed (brew install --cask tailscale-app)")
    try:
        p = subprocess.run([exe, *args], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, tr("timed out")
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


def problems(st: dict) -> list[str]:
    """What stands in the way of safe sharing (empty = all good)."""
    out = []
    if st.get("BackendState") != "Running":
        out.append(tr("Tailscale not connected ({state}) — open the Tailscale app and sign in", state=st.get("BackendState") or tr("off")))
    elif not st.get("CertDomains"):
        out.append(tr("HTTPS certificates are off in the tailnet — https://login.tailscale.com/admin/dns → enable “HTTPS Certificates”"))
    auth = webui_auth()
    if auth is None:
        out.append(tr("Open WebUI not reachable (localhost:{port}) — ai start", port=WEBUI_PORT))
    elif not auth:
        out.append(tr("Open WebUI runs without login — set auth: \"True\" in charts/open-webui/values.yaml, then git commit + push"))
    elif (works := default_password_works()) is None:
        out.append(tr("Could not check whether Open WebUI still has the initial password — try again"))
    elif works:
        out.append(tr("Open WebUI still has the initial password (admin@localhost / admin) — change it at {url}", url=WEBUI))
    return out


def show() -> int:
    st = status()
    on = serving(st)
    host = hostname(st)
    print(f"{BOLD}{tr('Phone access')} (Tailscale){RESET}")
    print(f"  Tailscale:  {st.get('BackendState') or tr('not reachable')}" + (f"  {DIM}({host}){RESET}" if host else ""))
    state = GREEN + tr('on') if on else (YELLOW + tr('unclear (Tailscale does not answer)') if on is None else DIM + tr('off'))
    print(tr("  Access:     {state}", state=state) + RESET)
    if on and host:
        print(tr("  Address:    {url}", url=f"{BOLD}{url(st)}{RESET}"))
    issues = problems(st)
    for p in issues:
        print(f"  {YELLOW}!{RESET} {p}")
    if on is False and not issues:
        print(f"  {DIM}{tr('ready — turn it on with: ai remote on')}{RESET}")
    return 0


def brief() -> int:
    """One line for ai start (state, name, text — tab separated, see ui.sh); nothing if sharing was never set up."""
    st = status()
    if not serving(st):
        return 0
    issues, label = problems(st), tr("Phone access")
    if issues:
        print(f"warn\t{label}\t{issues[0]}")
    else:
        print(f"ok\t{label}\t{url(st)}")
    return 0


def turn_on() -> int:
    st = status()
    issues = problems(st)
    if issues:
        print(f"{RED}{tr('Not turned on:')}{RESET}")
        for p in issues:
            print(f"  - {p}")
        return 1
    rc, out = ts("serve", "--bg", f"--https={PORT}", TARGET, timeout=60)
    if rc != 0:
        print(f"{RED}{tr('tailscale serve failed:')}{RESET}\n{out}")
        return 1
    print(f"{GREEN}{tr('Access on:')}{RESET} {url(st)}  {DIM}{tr('(only devices in your Tailscale network)')}{RESET}")
    print(tr("iPhone: connect the Tailscale app → open the address in Safari → Share → “Add to Home Screen”"))
    return 0


def turn_off() -> int:
    rc, out = ts("serve", f"--https={PORT}", "off")
    seen, state = ts("serve", "status", "--json")          # what counts is that nothing is shared any more
    if seen != 0 or not state.startswith("{") or f":{PORT}" in state:
        print(f"{RED}{tr('Turning off is not confirmed, access may still be on:')}{RESET} {out if rc else state[-200:]}")
        return 1
    print(tr("Access off."))
    return 0


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd in ("-h", "--help"):
        print(__doc__.strip())
    elif cmd == "status":
        sys.exit(show())
    elif cmd in ("brief", "brief-en"):
        if cmd == "brief-en":        # ai start speaks English only
            os.environ["AI_LANG"] = "en"
        sys.exit(brief())
    elif cmd == "on":
        sys.exit(turn_on())
    elif cmd == "off":
        sys.exit(turn_off())
    else:
        sys.exit(tr("Unknown: {cmd} — ai remote -h", cmd=cmd))

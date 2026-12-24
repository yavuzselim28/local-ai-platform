"""Settings beyond the language (standard library only).

Per user, saved with "ai config …" in ~/.config/ai/config.json: updates.
Per checkout, in environment.json next to README.md (not in git): which cluster this checkout manages. Without the
file it is "dev", the everyday one (docker-desktop, port 3000). Example for a second cluster (kind, terraform/bootstrap):

  {"name": "prod", "context": "kind-prod", "kubeconfig": "/path/to/terraform/bootstrap/kubeconfig",
   "webui_port": 3001, "webui_service": "NodePort", "ingress": "kind", "host": false, "updates": "release"}

  python3 scripts/settings.py kubectl         kubectl options for shell scripts, one per line
  python3 scripts/settings.py webui-service   service type for Open WebUI
  python3 scripts/settings.py webui-port      port of Open WebUI on this Mac
  python3 scripts/settings.py daily-job       launchd name of the daily run (daily-at: its time, host: yes | no)
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from i18n import _config, save_config

CHANNELS = ("latest", "release")
ENVIRONMENT_FILE = Path(__file__).resolve().parent.parent / "environment.json"


@dataclass(frozen=True)
class Environment:
    name: str = "dev"                     # shown in reports; others than dev get the backup folder ~/Backups/<name>
    context: str = "docker-desktop"       # kubectl context: always passed, never "whatever is active right now"
    kubeconfig: str = ""                  # "" = kubectl's default; a relative path starts at the checkout
    webui_port: int = 3000                # Open WebUI on this Mac
    webui_service: str = "LoadBalancer"   # NodePort where nothing provides load balancers (kind)
    ingress: str = "cloud"                # ingress-nginx manifest: deploy/static/provider/<ingress>
    host: bool = True                     # manages Homebrew, Docker Desktop, mlx-lm, MemPalace on this Mac
    daily_at: str = ""                    # HH:MM of the daily run, "" = 09:30, without host 10:30 (after the Mac's own)
    updates: str = ""                     # latest | release, "" = the user's setting

    @property
    def kubectl(self) -> list[str]:
        return (["--kubeconfig", os.path.expanduser(self.kubeconfig)] if self.kubeconfig else []) + \
            ["--context", self.context]

    @property
    def daily_job(self) -> str:
        return "ops-daily" if self.name == Environment.name else f"ops-daily-{self.name}"

    @property
    def daily_time(self) -> str:
        return self.daily_at or ("09:30" if self.host else "10:30")


def load_environment(path: Path = ENVIRONMENT_FILE) -> Environment:
    """A broken or unknown setting is an error: falling back to the defaults would hit the wrong cluster."""
    if not path.exists():
        return Environment()
    try:
        env = Environment(**json.loads(path.read_text()))
    except (ValueError, TypeError) as e:
        raise SystemExit(f"{path}: {e}") from None
    if env.updates not in ("", *CHANNELS) or (env.context != Environment.context and env.name in ("", Environment.name)):
        raise SystemExit(f"{path}: updates must be one of {', '.join(CHANNELS)}; another context needs its own name")
    if not re.fullmatch(r"[a-z0-9-]+", env.name) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", env.daily_time):
        raise SystemExit(f"{path}: name may contain a-z, 0-9 and -, daily_at must be HH:MM")
    if type(env.webui_port) is not int or not 0 < env.webui_port < 65536 or not env.context:
        raise SystemExit(f"{path}: webui_port must be a port number, context must not be empty")
    if not isinstance(env.kubeconfig, str):
        raise SystemExit(f"{path}: kubeconfig must be a path")
    if env.kubeconfig:   # absolute from here on: the scripts are called from any folder
        env = replace(env, kubeconfig=str(path.resolve().parent / os.path.expanduser(env.kubeconfig)))
    return env


ENVIRONMENT = load_environment()


def updates() -> str:
    """Where the daily patch run takes versions from: "latest" = newest upstream versions (default),
    "release" = newest release tag of this repo with its versions.json.
    First match: AI_UPDATES (one call), environment.json (this checkout), ai config updates (user)."""
    for value in (os.environ.get("AI_UPDATES", ""), ENVIRONMENT.updates, str(_config().get("updates", ""))):
        if value.strip().lower() in CHANNELS:
            return value.strip().lower()
    return CHANNELS[0]


def set_updates(value: str) -> None:
    if value not in CHANNELS:
        raise ValueError(value)
    save_config(updates=value)


if __name__ == "__main__":
    what = {"kubectl": ENVIRONMENT.kubectl, "webui-service": [ENVIRONMENT.webui_service],
            "webui-port": [str(ENVIRONMENT.webui_port)],
            "daily-job": [ENVIRONMENT.daily_job], "daily-at": [ENVIRONMENT.daily_time],
            "host": ["yes" if ENVIRONMENT.host else "no"]}
    if len(sys.argv) != 2 or sys.argv[1] not in what:
        sys.exit(f"usage: settings.py {'|'.join(what)}")
    print("\n".join(what[sys.argv[1]]))

"""Tested version set: versions.json in the repo root says which component versions a release was tested with.

  ai ops versions           installed versions next to versions.json, exit code 1 if they differ
  ai ops versions --write   record the installed versions (before tagging a release)

The daily patch run does not touch the file: it describes the last recorded state, not the newest one."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from lib import MEMPALACE_PY, REPO_DIR, WEBUI_APP, WEBUI_NS, docker_desktop_update, run
from agents.health import _image_tag

sys.path.insert(0, str(REPO_DIR / "scripts"))
from i18n import _  # noqa: E402

VERSIONS_FILE = REPO_DIR / "versions.json"
PIPX_VENVS = Path.home() / ".local/pipx/venvs"


def _package(python: Path, name: str) -> str:
    rc, out = run([str(python), "-c", f"from importlib.metadata import version; print(version('{name}'))"],
                  timeout=60, stderr=False)
    return out.strip() if rc == 0 else ""


def installed() -> dict[str, str]:
    """Installed version per component, "" if it cannot be determined."""
    return {
        "open-webui": _image_tag(WEBUI_NS, WEBUI_APP),
        "searxng": _image_tag("search", "searxng"),
        "argocd": _image_tag("argocd", "argocd-server"),
        "ingress-nginx": _image_tag("ingress-nginx", "ingress-nginx-controller"),
        "docker-desktop": docker_desktop_update()[0],
        "mlx-lm": _package(PIPX_VENVS / "mlx-lm/bin/python", "mlx-lm"),
        "mlx-vlm": _package(PIPX_VENVS / "mlx-vlm/bin/python", "mlx-vlm"),
        "mempalace": _package(MEMPALACE_PY, "mempalace"),
    }


def recorded(path: Path = VERSIONS_FILE) -> dict[str, str]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def compare(now: dict[str, str], tested: dict[str, str]) -> list[tuple[str, str, str, bool]]:
    """(component, installed, recorded, same) for every component in either set."""
    names = list(now) + [n for n in tested if n not in now]
    return [(n, now.get(n, ""), tested.get(n, ""), bool(now.get(n)) and now.get(n) == tested.get(n)) for n in names]


def unfit(now: dict[str, str]) -> list[str]:
    """Components without a fixed version (unknown or a moving tag): not recorded, the set would not be repeatable."""
    return [n for n, v in now.items() if not v or v == "latest"]


def main(write: bool = False, path: Path = VERSIONS_FILE) -> int:
    now = installed()
    if write:
        bad = unfit(now)
        if bad:
            print("❌ " + _("Not written, no fixed version for: {names}").format(names=", ".join(bad)))
            return 1
        path.write_text(json.dumps(now, indent=2) + "\n")
        print("✅ " + _("Recorded in {file}").format(file=path.name))
    rows = compare(now, recorded(path))
    print(f"  {_('Component'):<16}{_('installed'):<28}{_('recorded')}")
    for name, cur, tested, same in rows:
        print(f"{'✅' if same else '⚠️ '} {name:<15}{cur or '?':<28}{tested or '–'}")
    return 0 if all(r[3] for r in rows) else 1

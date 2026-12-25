"""docs/third-party.md names everything that is fetched from somebody else."""
import json
import re
import unittest
from pathlib import Path

from gateway import config

ROOT = Path(__file__).resolve().parents[1]


def used() -> set[str]:
    names = {t.hf_id for t in config.TARGETS.values()}
    for folder in ("k8s", "charts", "argocd"):
        for path in (ROOT / folder).rglob("*"):
            if path.is_file():
                names |= {m.split("@")[0].rsplit(":", 1)[0] for m in re.findall(r"^\s*(?:- )?image:\s*[\"']?([\w./-]+:[\w.@:-]+)", path.read_text(), re.M)}
    for line in re.findall(r"^brew install (.*)$", (ROOT / "setup-mac.sh").read_text(), re.M):
        names |= {w for w in line.split() if not w.startswith("-")}
    covered = {"open-webui", "searxng", "argocd", "docker-desktop"}      # in the list under the name of the image or cask
    return names | (set(json.loads((ROOT / "versions.json").read_text())) - covered)


class TestThirdParty(unittest.TestCase):
    def test_everything_is_listed_with_a_license(self):
        listed = set()
        for line in (ROOT / "docs/third-party.md").read_text().splitlines():
            cells = [c.strip() for c in line.strip("|").split("|")]
            if line.startswith("| `") and len(cells) == 3 and all(cells):
                listed |= set(re.findall(r"`([^`]+)`", cells[0]))
        names = used()
        for expected in ("ghcr.io/open-webui/open-webui", "docker.io/searxng/searxng", "quay.io/argoproj/argocd", "kubectl",
                         "mlx-lm", config.DAILY.hf_id):
            self.assertIn(expected, names)                 # the search itself still works
        self.assertEqual(names - listed, set(), "missing in docs/third-party.md")


if __name__ == "__main__":
    unittest.main()

"""docs/third-party.md names everything that is fetched from somebody else."""
import json
import re
import shlex
import unittest
from pathlib import Path

from gateway import config

ROOT = Path(__file__).resolve().parents[1]


def images(text: str) -> set[str]:
    found = {m.split("@")[0] for m in re.findall(r"^\s*(?:- )?image:[ \t]*[\"']?([\w./:@-]+)", text, re.M)}
    found |= {m.split("@")[0] for m in re.findall(r"^\s*(?:- )?image:[ \t]*\n[ \t]+[\"']?([\w./:@-]*\w)[\"']?[ \t]*(?:#.*)?$", text, re.M)}   # on the next line
    return {i.rsplit(":", 1)[0] if ":" in i.rsplit("/", 1)[-1] else i for i in found}      # a colon before the last / is a port


def brewed(script: str) -> set[str]:
    names = set()
    for line in script.replace("\\\n", " ").splitlines():
        for part in re.split(r"&&|\|\||;|\bthen\b", line):
            words = shlex.split(part, comments=True) if "brew install" in part else []
            if words[:2] == ["brew", "install"]:
                names |= {w for w in words[2:] if not w.startswith("-")}
    return names


def used() -> set[str]:
    names = {t.hf_id for t in config.TARGETS.values()}
    for folder in ("k8s", "charts", "argocd"):
        for path in (ROOT / folder).rglob("*"):
            if path.suffix in (".yaml", ".yml", ".tpl"):
                names |= images(path.read_text(encoding="utf-8"))
    names |= brewed((ROOT / "setup-mac.sh").read_text(encoding="utf-8"))
    covered = {"open-webui", "searxng", "argocd", "docker-desktop"}      # in the list under the name of the image or cask
    return names | (set(json.loads((ROOT / "versions.json").read_text())) - covered)


class TestThirdParty(unittest.TestCase):
    def test_search(self):
        self.assertEqual(images("image: a/b\n  - image: 'r:5000/c/d:1'\nimage: e/f@sha256:0\nimage: g/h:1@sha256:0\nimage: r:5000/i\nimage: {{ .Values.x }}\nimage:\n  repository: x\nimage:\n  repository:\n    y\nimage:\n  j/k:1  # c"),
                         {"a/b", "r:5000/c/d", "e/f", "g/h", "r:5000/i", "j/k"})
        self.assertEqual(brewed('brew install a b   # c\n  [ -x d ] || brew install --cask \\\n    e\nif x; then brew install f; fi\necho "brew install g"'),
                         {"a", "b", "e", "f"})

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

#!/usr/bin/env python3
"""Tests for the rendered manifests ("helm lint" does not notice a value that no template uses).
python3 scripts/test_charts.py   (needs helm, no cluster)"""
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def render(chart: str, *args: str) -> str:
    p = subprocess.run(["helm", "template", "open-webui", str(REPO / chart), *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise AssertionError(p.stderr)
    return p.stdout


def container_resources(manifests: str) -> str:
    """The resources block of the container in the Deployment (the PVC has one of its own)."""
    deployment = next(d for d in manifests.split("\n---\n") if re.search(r"^kind: Deployment$", d, re.M))
    m = re.search(r"^ {10}resources:\n((?: {12,}.*\n)+)", deployment, re.M)
    return m.group(1) if m else ""


@unittest.skipUnless(shutil.which("helm") or os.environ.get("CI"), "helm nicht installiert")
class TestOpenWebuiChart(unittest.TestCase):
    def test_container_gets_the_resources_from_the_values(self):
        block = container_resources(render("charts/open-webui"))
        self.assertRegex(block, r"requests:\n\s+cpu: 100m\n\s+memory: 768Mi")
        self.assertRegex(block, r"limits:\n\s+memory: 3Gi")

    def test_resources_can_be_overridden(self):
        self.assertIn("cpu: 987m", container_resources(render("charts/open-webui", "--set", "openWebui.resources.limits.cpu=987m")))

    def test_no_resources_is_valid(self):
        self.assertEqual(container_resources(render("charts/open-webui", "--set", "openWebui.resources=null")), "")

    def test_applications_need_a_repo_url(self):
        self.assertIn("https://example.org/repo.git", render("argocd/apps", "--set", "repoURL=https://example.org/repo.git"))
        with self.assertRaises(AssertionError):
            render("argocd/apps")


if __name__ == "__main__":
    unittest.main(verbosity=1)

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

    def test_service_type_reaches_open_webui_and_the_gateway(self):
        repo = ("--set", "repoURL=https://example.org/repo.git")
        self.assertNotIn("serviceType", render("argocd/apps", *repo))
        apps = render("argocd/apps", *repo, "--set", "webuiService=NodePort")
        self.assertEqual(re.findall(r"name: (\S*serviceType)\n\s+value: NodePort", apps), ["serviceType", "openWebui.serviceType"])
        self.assertRegex(render("charts/gateway", "--set", "serviceType=NodePort"), r"envoyService:\n\s+name: gateway.*\n\s+type: NodePort")

    def test_monitoring_only_where_it_is_switched_on(self):
        repo = ("--set", "repoURL=https://example.org/repo.git")
        self.assertNotIn("monitoring", render("argocd/apps", *repo))
        for how in ("--set", "--set-string"):               # ArgoCD hands parameters over as text
            apps = render("argocd/apps", *repo, how, "monitoring=true").split("\n---\n")
            found = {re.search(r"^  name: (\S+)", a, re.M)[1]: a for a in apps if "namespace: monitoring" in a}
            self.assertEqual(sorted(found), ["monitoring", "monitoring-key"])
            for app in found.values():                      # switched off again, they must really stop
                self.assertIn("finalizers: [resources-finalizer.argocd.argoproj.io]", app)
            self.assertNotIn("monitoring", render("argocd/apps", *repo, how, "monitoring=false"))

    def test_routes_contain_the_defaults(self):
        """Without them ArgoCD never reports the application as in sync."""
        parent = r"parentRefs: \[\{group: gateway.networking.k8s.io, kind: Gateway, name: main, namespace: \S+, sectionName: \S+\}\]\n"
        everything = r"matches: \[\{path: \{type: PathPrefix, value: /\}\}\]\n"
        backend = r'backendRefs: \[\{group: "", kind: Service, name: %s, port: \d+, weight: 1\}\]\n'
        found = [(re.search(r"^kind: (\w+)", d, re.M)[1], re.search(r"^  name: (\S+)", d, re.M)[1], d)
                 for d in render("charts/gateway").split("\n---\n") if re.search(r"^kind: \w+Route$", d, re.M)]
        self.assertEqual(sorted(f[:2] for f in found), [("HTTPRoute", "argocd-to-https"), ("HTTPRoute", "open-webui"), ("TLSRoute", "argocd")])
        routes = {name: d for _, name, d in found}
        self.assertIn("requestRedirect: {scheme: https, port: 443,", routes["argocd-to-https"])
        for name, needs in (("argocd", (parent, backend % "argocd-server")), ("argocd-to-https", (parent, everything)),
                            ("open-webui", (parent, everything, backend % "open-webui"))):
            for need in needs:
                self.assertRegex(routes[name], need)

    def test_names_chat_local_relies_on(self):
        self.assertRegex(render("charts/gateway"), r"envoyDeployment:\n\s+name: gateway\n")


if __name__ == "__main__":
    unittest.main(verbosity=1)

"""Security scan: what deserves a warning, and that nothing left out looks like a clean result."""
import json
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: no real state)
import lib
from agents import scan as s
from agents.patch_base import Job


def match(name, severity="Critical", epss=0.0, exploited=False, fixed=(), related=None, package="nginx"):
    v = {"id": name, "severity": severity, "fix": {"versions": list(fixed)}, "epss": [{"epss": epss}]}
    if exploited:
        v["knownExploited"] = [{"cve": name}]
    return {"vulnerability": v, "relatedVulnerabilities": related or [], "artifact": {"name": package, "version": "1.0"}}


class TestScan(unittest.TestCase):
    def result(self, *matches, rc=0, out=None):
        with mock.patch.object(s, "run", return_value=(rc, out if out is not None else json.dumps({"matches": list(matches)}))):
            return s.scan("dir:/x")

    def test_only_what_matters_is_urgent(self):
        r = self.result(match("CVE-1", exploited=True, fixed=["1.1"]), match("CVE-2", epss=.5), match("CVE-3", epss=.01),
                        match("CVE-4", "Medium", epss=.02), match("CVE-5", "Medium", epss=.9),
                        match("CVE-6", "Negligible", epss=.9))
        self.assertEqual((sorted(r["urgent"]), r["total"]), (["CVE-1", "CVE-2", "CVE-5"], 3))
        self.assertIn("1.1", r["urgent"]["CVE-1"])

    def test_one_vulnerability_counts_once(self):
        cve = match("CVE-1", epss=.4)["vulnerability"]
        r = self.result(match("CVE-1", epss=.4), match("CVE-1", epss=.4, package="nginx-module"), match("GHSA-x", related=[cve]))
        self.assertEqual((list(r["urgent"]), r["total"]), (["CVE-1"], 1))

    def test_no_result_is_no_clean_result(self):
        for rc, out in ((1, ""), (0, ""), (0, "{}"), (1, '{"matches": []}')):
            with self.subTest(out), self.assertRaises(ValueError):
                self.result(rc=rc, out=out)

    def test_images_by_digest_without_the_system(self):
        def pod(namespace, phase="Running", init=(), **images):
            spec = [{"name": n} for n in images]
            return {"metadata": {"namespace": namespace, "name": "pod"}, "spec": {"containers": spec, "initContainers": [{"name": n} for n, _ in init]},
                    "status": {"phase": phase, "containerStatuses": [{"name": n, "imageID": r} for n, r in images.items() if r is not None],
                               "initContainerStatuses": [{"name": n, "imageID": r} for n, r in init]}}
        pods = [pod("ai", web="ghcr.io/a/webui@sha256:1", local="sha256:9", waiting=None, init=[("copy", "x.io/b/init@sha256:4")]),
                pod("kube-system", etcd="registry.k8s.io/etcd@sha256:2"), pod("ai", phase="Succeeded", job="x.io/b/job@sha256:5"),
                pod("ingress-nginx", c="registry.k8s.io/ingress-nginx/controller@sha256:3")]
        with mock.patch.object(s, "run", return_value=(0, json.dumps({"items": pods}))):
            self.assertEqual(s.images(), ({"ghcr.io/a/webui@sha256:1": "a/webui", "x.io/b/init@sha256:4": "b/init",
                                           "registry.k8s.io/ingress-nginx/controller@sha256:3": "controller"}, ["pod/local", "pod/waiting"]))
        for reply, error in (((1, ""), OSError), ((0, '{"items": []}'), ValueError)):
            with mock.patch.object(s, "run", return_value=reply), self.assertRaises(error):
                s.images()

    def check(self, results, images=None, database=0):
        job = Job(lib.Result(agent="scan"))
        with mock.patch.multiple(s, programs=lambda: {k: k for k in results}, images=images or (lambda: ({}, [])), run=lambda *a, **k: (database, ""),
                                 scan=mock.Mock(side_effect=lambda source: results[source]() if callable(results[source]) else results[source])), \
                mock.patch.object(s.shutil, "which", return_value="/x/grype"):
            return s.Scan(job).check(), [(c.name, c.level) for c in job.r.checks]

    def test_report(self):
        clean, bad = {"urgent": {}, "total": 9}, {"urgent": {f"CVE-{n}": f"CVE-{n}" for n in range(8)}, "total": 9}
        self.assertEqual(self.check({"a": clean, "b": bad}), (True, [("a", lib.OK), ("b", lib.WARN)]))

        def broken():
            raise ValueError("no result")

        def down():
            raise OSError("Kubernetes does not answer")
        self.assertEqual(self.check({"a": broken}), (False, [("a", lib.WARN)]))
        self.assertEqual(self.check({"a": clean}, images=down), (False, [("Images", lib.WARN), ("a", lib.OK)]))
        self.assertEqual(self.check({"a": clean}, images=lambda: ({}, ["pod/x"])), (False, [("Images", lib.WARN), ("a", lib.OK)]))
        self.assertEqual(self.check({"a": clean}, database=1), (False, [("grype", lib.INFO), ("a", lib.OK)]))

    def test_once_a_week_and_again_if_incomplete(self):
        agent = s.Scan(Job(lib.Result(agent="scan")))
        for last, complete, runs, saves in ((0, True, 1, 1), (0, False, 1, 0), (s.time.time() - 86400, True, 0, 0)):
            with self.subTest(last=last, complete=complete), mock.patch.object(s, "load_state", return_value={"time": last}), \
                    mock.patch.object(s, "save_state") as save, mock.patch.object(agent, "check", return_value=complete) as check, \
                    mock.patch.object(s.shutil, "which", return_value="/x/grype"):
                agent.update()
                self.assertEqual((check.call_count, save.call_count), (runs, saves))

    def test_exceptions_end_with_the_version(self):
        files = [f for f in s.CONFIGS.glob("*.yaml") if f.name != "base.yaml"]
        self.assertTrue(files)
        self.assertNotIn("ignore", (s.CONFIGS / "base.yaml").read_text())
        for f in files:
            for entry in f.read_text().split("- vulnerability:")[1:]:
                self.assertRegex(entry, r"package: \{name: \S+, version: \S+\}\n +reason: \".{20,}\"")

    def test_exceptions_only_for_what_was_looked_at(self):
        self.assertEqual(sorted(s.EXCEPTIONS.values()), sorted(f.name for f in s.CONFIGS.glob("*.yaml") if f.name != "base.yaml"))
        for host in (True, False):
            with mock.patch.object(Path, "is_dir", return_value=True), mock.patch.object(s, "ENVIRONMENT", mock.Mock(host=host)):
                self.assertEqual(next(k for k in s.EXCEPTIONS if k.startswith("dir:")) in s.programs(), host)
        for source, more in (*s.EXCEPTIONS.items(), ("ghcr.io/open-webui/open-webui@sha256:1", "open-webui.yaml"),
                             ("evil.io/x/open-webui@sha256:1", None), ("dir:/x/mempalace", None), ("x.io/mempalace", None)):
            with self.subTest(source), mock.patch.object(s, "run", return_value=(0, '{"matches": []}')) as run:
                s.scan(source)
                self.assertEqual([Path(a).name for a in run.call_args[0][0] if a.endswith(".yaml")], ["base.yaml", *filter(None, [more])])

    def test_missing_grype_is_no_clean_result(self):
        job = Job(lib.Result(agent="scan"))
        with mock.patch.object(s.shutil, "which", return_value=None):
            self.assertFalse(s.Scan(job).check())
        self.assertEqual(job.r.level, lib.WARN)         # exit code 1 of ai ops scan


if __name__ == "__main__":
    unittest.main()

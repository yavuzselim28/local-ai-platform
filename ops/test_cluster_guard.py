"""Tests that ops/cluster_test.py only touches its own cluster."""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import lib


class TestClusterTestOwner(unittest.TestCase):
    """ops/cluster_test.py empties, stops and deletes a cluster: only the one it made itself."""
    def run_main(self, clusters, marked, *args):
        environment = lib.ENVIRONMENT                   # the module selects the test cluster on import
        self.addCleanup(setattr, lib, "ENVIRONMENT", environment)
        import cluster_test as c
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calls = []

        def sh(*cmd, **k):
            calls.append(" ".join(cmd))
            if "create cluster" in calls[-1]:
                clusters.append("test")
            if "exec" in cmd and "touch" in cmd:
                raise SystemExit("broken off")          # far enough: the cluster is there
            return " ".join(clusters) if "get clusters" in calls[-1] else ""
        with mock.patch.object(c, "sh", sh), mock.patch.object(c, "tests", lambda: calls.append("tests")), \
                mock.patch.object(c, "KUBECONFIG", Path(tmp.name) / "x/kubeconfig"), \
                mock.patch.object(c.lib, "run", lambda *a, **k: (calls.append(f"run {a[0]}"), (0, ""))[1]), mock.patch.object(sys, "argv", ["x", *args]), \
                mock.patch.object(c.subprocess, "run", lambda *a, **k: (calls.append(f"subprocess {' '.join(a[0])}"), mock.Mock(returncode=0 if marked else 1))[1]), \
                contextlib.redirect_stdout(io.StringIO()):
            try:
                c.main()
            except SystemExit as e:
                calls.append(f"exit {e}")
        return calls

    def test_foreign_cluster_is_left_alone(self):
        for args in ((), ("--delete",), ("--keep",)):
            calls = self.run_main(["test"], False, *args)
            self.assertEqual(calls[:2], ["kind get clusters", "subprocess docker cp test-control-plane:/etc/local-ai-platform-test-cluster -"])
            self.assertEqual(len(calls), 3, calls)            # looked for its own mark, nothing else
            self.assertIn("nothing touched", calls[2])

    def test_own_cluster(self):
        calls = self.run_main(["test"], True)
        self.assertLess(calls.index("tests"), calls.index("docker stop test-control-plane"))
        self.assertTrue([c for c in self.run_main(["test"], True, "--delete") if "delete cluster" in c])
        self.assertEqual(self.run_main(["other"], False, "--delete"), ["kind get clusters"])

    def test_stopped_after_a_broken_setup(self):
        self.assertIn("docker stop test-control-plane", self.run_main([], True))

"""Tests for the report."""
import unittest

import testing  # noqa: F401  (first: language, state folder)
from agents.reporter import to_markdown
from lib import FAIL, OK, Result, Update


class TestReporter(unittest.TestCase):
    def test_markdown_orders_by_severity(self):
        r = Result("health")
        r.add("A", "gut", OK, "ok")
        r.add("B", "schlecht", FAIL, "kaputt | mit Pipe")
        r.updates.append(Update("ArgoCD", "v3.3.8", "v3.3.19", "patch"))
        md = to_markdown([r], summary=None)
        self.assertIn("FAIL", md.splitlines()[0])
        self.assertLess(md.index("schlecht"), md.index("gut"))
        self.assertIn("kaputt / mit Pipe", md)          # a pipe would break the table
        self.assertIn("| ArgoCD | v3.3.8 | v3.3.19 | Patch |", md)

"""Tests for the watcher."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import testing  # noqa: F401  (first: language, state folder)
import lib


class TestWatch(unittest.TestCase):
    """ops-watch: missed runs are reported, a Mac that was off is not."""
    def setUp(self):
        import plistlib
        import watch
        self.watch, self.at = watch, datetime.fromisoformat
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.agents, self.repo = root / "agents", root / "repo"
        self.agents.mkdir()
        (self.repo / "ops/state").mkdir(parents=True)
        (self.repo / "environment.json").write_text('{"name": "prod"}')
        (self.agents / "local-ai-platform.ops-daily-prod.plist").write_bytes(plistlib.dumps(
            {"WorkingDirectory": str(self.repo), "StartCalendarInterval": {"Hour": 10, "Minute": 30}}))
        self.state = {}

    def tearDown(self):
        self.tmp.cleanup()

    def ran(self, when):
        (self.repo / "ops/state/lastrun.json").write_text(json.dumps({"daily": self.at(when).timestamp()}))

    def ticks(self, *times):
        sent = []
        for t in times:
            found, broken = self.watch.dailies(self.at(t), self.agents)
            messages, self.state = self.watch.check(found, self.state, broken, t[:10])
            sent += messages
        return sent

    def test_quiet_while_runs_happen(self):
        self.ran("2026-12-20T10:31")
        self.assertEqual(self.ticks(*[f"2026-12-21T{h:02}:00" for h in range(0, 11)]), [])   # next slot is 10:30
        self.assertEqual(self.state, {})

    def test_missed_run_is_reported_once_per_day(self):
        self.ran("2026-12-20T10:31")
        self.assertEqual(self.ticks("2026-12-21T10:45", "2026-12-21T11:15", "2026-12-21T11:45"), [])
        sent = self.ticks("2026-12-21T12:15", "2026-12-21T12:45", "2026-12-21T13:15")
        self.assertEqual(len(sent), 1)
        self.assertIn("prod: seit 20.12. 10:31", sent[0])
        self.assertEqual(len(self.ticks("2026-12-22T09:00", "2026-12-22T10:45", "2026-12-22T11:15")), 1)

    def test_mac_was_off_for_days(self):
        self.ran("2026-12-10T10:31")
        self.assertEqual(self.ticks("2026-12-21T08:30"), [])   # first tick after login, the catch-up is still running
        self.ran("2026-12-21T08:40")
        self.assertEqual(self.ticks("2026-12-21T09:00", "2026-12-21T10:00"), [])
        self.assertEqual(self.state, {})

    def test_never_run_and_broken_state(self):
        (self.repo / "ops/state/lastrun.json").write_text("{")
        sent = self.ticks(*["2026-12-21T12:00"] * 4)
        self.assertIn("noch nie", sent[0])

    def test_broken_plist_does_not_hide_the_others(self):
        import plistlib
        import status
        for name, content in (("a", b"garbage"), ("b", b'<?xml version="1.0"?><plist><dict>'), ("c", plistlib.dumps({})), ("d", b"")):
            with self.subTest(name):
                file = self.agents / f"local-ai-platform.ops-daily-{name}.plist"      # sorted before "prod"
                file.write_bytes(content)
                self.state = {}
                self.ran("2026-12-20T10:31")
                sent = self.ticks(*[f"2026-12-21T{t}" for t in ("10:45", "11:15", "11:45", "12:15", "12:45")])
                self.assertEqual(len([m for m in sent if file.name in m]), 1, sent)   # once per day
                self.assertEqual(len([m for m in sent if m.startswith("prod:")]), 1, sent)
                saved, self.watch.AGENTS = self.watch.AGENTS, self.agents
                try:
                    lines = "\n".join(status.environments(self.at("2026-12-21T12:45")))
                finally:
                    self.watch.AGENTS = saved
                self.assertIn(file.name, lines)
                self.assertIn("prod", lines.replace(file.name, ""))
                file.unlink()

    def test_runs_on_the_system_python_without_the_agents(self):
        """/usr/bin/python3 is older; it must neither need newer syntax nor import the agents."""
        import ast
        tree = ast.parse(Path(self.watch.__file__).read_text(), feature_version=(3, 9))
        names = {n.module if isinstance(n, ast.ImportFrom) else a.name for n in ast.walk(tree)
                 if isinstance(n, (ast.Import, ast.ImportFrom)) for a in n.names}
        self.assertEqual(names - {"__future__", "json", "plistlib", "subprocess", "sys", "dataclasses", "datetime", "pathlib", "i18n"}, set())
        ast.parse((lib.OPS_DIR.parent / "scripts/i18n.py").read_text(), feature_version=(3, 9))

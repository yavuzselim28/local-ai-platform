"""Tests for the command line and the schedule of the ops agents. All offline tests: python3 -m unittest discover -s ops"""
import contextlib
import io
import os
import unittest
from datetime import datetime
from unittest import mock

import testing  # noqa: F401  (first: language, state folder)
import lib


class TestAutoSchedule(unittest.TestCase):
    """--auto: due if no run since the most recent scheduled time (minus 1 h lead)."""
    WEEKLY = {"Hour": 10, "Minute": 0, "Weekday": 0}   # Sunday 10:00, as in the launchd plist
    DAILY = {"Hour": 9, "Minute": 30}

    def due(self, cal, last, now):
        import ops as ops_main
        ts = datetime.fromisoformat(last).timestamp() if last else None
        return ops_main.is_due(cal, ts, datetime.fromisoformat(now))[0]

    def test_manual_midweek_run_does_not_skip_sunday(self):   # the bug of 06.12.2026
        self.assertTrue(self.due(self.WEEKLY, "2026-12-02T20:31", "2026-12-06T10:00"))

    def test_weekly_not_repeated_at_login_after_sunday_run(self):
        self.assertFalse(self.due(self.WEEKLY, "2026-12-06T10:05", "2026-12-08T08:00"))

    def test_weekly_missed_sunday_caught_up_at_login(self):
        self.assertTrue(self.due(self.WEEKLY, "2026-11-29T10:00", "2026-12-07T08:00"))

    def test_sunday_before_slot_refers_to_last_week(self):
        self.assertFalse(self.due(self.WEEKLY, "2026-11-29T10:00", "2026-12-06T08:00"))

    def test_daily_login_catch_up_skips_930(self):
        self.assertFalse(self.due(self.DAILY, "2026-12-08T09:00", "2026-12-08T09:30"))

    def test_late_catch_up_does_not_skip_next_morning(self):
        self.assertTrue(self.due(self.DAILY, "2026-12-07T22:00", "2026-12-08T09:30"))

    def test_never_run(self):
        self.assertTrue(self.due(self.DAILY, None, "2026-12-08T09:30"))

    def test_only_a_scheduled_run_that_is_due_keeps_the_mac_awake(self):
        import ops
        for args, due, awake in ((["patch", "--auto"], True, 1), (["patch", "--auto"], False, 0), (["patch"], True, 0)):
            with self.subTest(args, due=due), mock.patch.object(ops, "stay_awake") as stay, mock.patch.object(ops.sys, "argv", ["ops.py", *args]), \
                    mock.patch.object(ops, "is_due", lambda *a, due=due: (due, datetime(2026, 12, 26, 9, 30))), mock.patch.object(ops, "load_state", lambda name: {"daily": 1.0}), \
                    mock.patch.object(ops, "Lock", side_effect=SystemExit), contextlib.redirect_stdout(io.StringIO()), contextlib.suppress(SystemExit):
                ops.main()
            self.assertEqual(stay.call_count, awake)

    def test_plists_have_schedules(self):
        from status import schedule
        self.assertEqual(schedule("daily"), self.DAILY)


class TestLateImports(unittest.TestCase):
    def test_all_are_loaded_before_a_release_run_exchanges_the_files(self):
        import ast
        import ops
        own = {p.stem for d in ("scripts", "ops") for p in (lib.OPS_DIR.parent / d).glob("*.py")} | {"gateway", "agents"}
        late = set()
        for name in ("health", "patch", "patch_base", "patch_host", "patch_k8s", "patch_mempalace", "patch_webui", "release", "rotate", "scout",
                     "reporter", "webui_db"):
            for f in ast.walk(ast.parse((lib.OPS_DIR / f"agents/{name}.py").read_text())):
                for n in ast.walk(f) if isinstance(f, ast.FunctionDef) else ():
                    if isinstance(n, ast.ImportFrom) and n.module.split(".")[0] in own:
                        late |= {f"{n.module}.{a.name}" for a in n.names} if n.module in ("gateway", "agents") else {n.module}
                    elif isinstance(n, ast.Import):
                        late |= {a.name for a in n.names if a.name.split(".")[0] in own}
        self.assertTrue(late)
        self.assertEqual(late - set(ops.LATE), set())
        for name in ops.LATE:
            __import__(name)

    def test_the_run_loads_them_first(self):
        import ops
        seen = []

        class Agent:
            def __init__(self, *a, **k): pass

            def run(self):
                seen.append("run")
                raise SystemExit
        with mock.patch.object(ops.importlib, "import_module", seen.append), mock.patch.object(ops, "PatchAgent", Agent), \
                mock.patch.object(ops, "Lock", lambda *a: contextlib.nullcontext()), mock.patch.object(ops, "update_channel", lambda: "release"), \
                mock.patch.object(ops.sys, "argv", ["ops.py", "patch"]), self.assertRaises(SystemExit):
            ops.main()
        self.assertEqual(seen, [*ops.LATE, "run"])


class TestCli(unittest.TestCase):
    """ops CLI: same calls as before (launchd: "patch --auto"), German per-command help and errors."""
    def setUp(self):
        env = mock.patch.dict(os.environ, {"AI_LANG": "en"})
        env.start()
        self.addCleanup(env.stop)

    def parse(self, *args):
        from ops import parse_args
        return parse_args(list(args))

    def test_calls_and_defaults(self):
        self.assertEqual(self.parse().command, "status")
        a = self.parse("patch", "--auto")
        self.assertEqual((a.command, a.auto, a.dry_run, a.no_ai), ("patch", True, False, False))
        a = self.parse("report", "--changes", "--days", "7")
        self.assertEqual((a.changes, a.days), (True, 7))
        self.assertEqual(self.parse("health").no_updates, False)   # dispatch reads options of other commands too

    def test_each_command_has_its_own_help(self):
        from ops import COMMANDS, build_parser
        for name in COMMANDS:
            out = io.StringIO()
            with self.subTest(name=name), contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
                build_parser().parse_args([name, "--help"])
            self.assertEqual(e.exception.code, 0)
            self.assertIn(f"usage: ai ops {name}", out.getvalue())

    def test_options_belong_to_their_command(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
            self.parse("report", "--yes")
        self.assertIn("unrecognized arguments: --yes", err.getvalue())
        os.environ["AI_LANG"] = "de"
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit):
                self.parse("report", "--yes")
            self.assertIn("unbekannte Option: --yes", err.getvalue())
        finally:
            os.environ["AI_LANG"] = "en"


if __name__ == "__main__":        # as before the tests were split: this command runs all of them
    unittest.main(module=None, argv=["test_ops.py", "discover", "-s", str(lib.OPS_DIR), "-p", "test_*.py"])

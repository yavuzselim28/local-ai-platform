"""Gateway phase tracking uses labels only, including for overlapping requests."""
import threading
import unittest
from unittest.mock import patch

from gateway.stats import Activity, activity_name


class TestActivity(unittest.TestCase):
    def test_only_known_ops_tasks_override_routing(self):
        for task in ("scout", "report", "eval", "review"):
            self.assertEqual(activity_name(task, "daily", "auto"), task)
        for target, kind in (("vision", "vision"), ("daily", "chat"), ("coder", "coder")):
            self.assertEqual(activity_name("private header", target, "auto"), kind)
        self.assertEqual(activity_name(None, "daily", "aufgabe"), "background")

    def test_parallel_requests_and_disconnect(self):
        tracker = Activity()
        with tracker.track("chat"):
            with self.assertRaises(BrokenPipeError), tracker.track("chat"), tracker.track("eval"):
                self.assertEqual(tracker.snapshot()["active"], {"chat": 2, "eval": 1})
                raise BrokenPipeError
            self.assertEqual(tracker.snapshot(), {"active": {"chat": 1}, "recent": ["eval"]})
        self.assertFalse(tracker.snapshot()["active"])

    def test_requests_of_several_threads(self):
        tracker, together, done = Activity(), threading.Barrier(9, timeout=10), threading.Barrier(9, timeout=10)

        def request():
            for _ in range(200):
                with tracker.track("chat"):
                    pass
            with tracker.track("chat"):
                together.wait()
                done.wait()
        threads = [threading.Thread(target=request, daemon=True) for _ in range(8)]
        for t in threads:
            t.start()
        together.wait()
        self.assertEqual(tracker.snapshot()["active"], {"chat": 8})
        done.wait()
        for t in threads:
            t.join(10)
        self.assertEqual((tracker.snapshot()["active"], [t for t in threads if t.is_alive()]), ({}, []))

    def test_short_phases_expire(self):
        tracker = Activity()
        with patch("gateway.stats.time.monotonic", side_effect=[100, 109, 110]):
            with tracker.track("memory"):
                pass
            self.assertEqual(tracker.snapshot()["recent"], ["memory"])
            self.assertEqual(tracker.snapshot()["recent"], [])


if __name__ == "__main__":
    unittest.main()

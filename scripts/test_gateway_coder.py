"""Gateway tests: models started on demand, with a simulated process."""
import subprocess
import threading
import time
import unittest
from unittest import mock

import gateway_fakes  # noqa: F401  (first: language)
from gateway.coder import CoderManager, make_rivals
from gateway_fakes import FakeClock, FakeProc


class TestRivals(unittest.TestCase):
    """Coder and Vision are never loaded together (Daily + both do not fit into 64GB)."""
    WAIT = 0.3      # limit for waiting on a busy rival; tests that must not reach it use a longer one

    def make(self, label, wait):
        procs = []

        def start():
            procs.append(FakeProc())
            self.both_loaded = self.both_loaded or all(m._proc and m._proc.alive for m in self.models if m.label != label)
            return procs[-1]
        m = CoderManager(start_process=start, is_up=lambda: bool(procs) and procs[-1].alive, idle_seconds=600,
                         clock=FakeClock(), start_timeout=5, poll_interval=0, label=label, event=label.lower(),
                         rival_wait=wait)
        return m, procs

    def setUp(self):
        self.pair()

    def pair(self, wait=WAIT):
        self.models, self.both_loaded = [], False
        (self.coder, self.cp), (self.vision, self.vp) = self.make("Coder", wait), self.make("Vision", wait)
        self.models = [self.coder, self.vision]
        make_rivals(self.coder, self.vision)

    def in_background(self, m):
        """A request for m in its own thread; returns (thread, results)."""
        results = []

        def request():
            m.begin()
            try:
                up = m.ensure_up()
            finally:
                m.end()
            results.append(up)                   # only after end(): a request that hangs there has no result
        t = threading.Thread(target=request, daemon=True)
        t.start()
        return t, results

    def test_idle_rival_is_stopped_before_start(self):
        self.coder.ensure_up()
        self.vision.ensure_up()
        self.assertFalse(self.cp[0].alive)
        self.assertTrue(self.vp[0].alive)
        self.coder.ensure_up()          # and back again
        self.assertFalse(self.vp[0].alive)
        self.assertEqual(len(self.cp), 2)
        self.assertFalse(self.both_loaded)

    def test_waits_for_the_running_request_of_the_rival(self):
        self.pair(wait=10)
        self.coder.begin()
        self.coder.ensure_up()
        t, results = self.in_background(self.vision)
        time.sleep(0.1)
        self.assertEqual((self.cp[0].alive, self.vp), (True, []), "Vision darf neben dem rechnenden Coder nicht starten")
        self.coder.end()
        t.join(5)
        self.assertEqual((results, self.cp[0].alive, len(self.vp)), ([True], False, 1))
        self.assertFalse(self.both_loaded)

    def test_waiting_is_limited_and_starts_nothing(self):
        self.coder.begin()
        self.coder.ensure_up()
        self.vision.begin()
        t0 = time.monotonic()
        with self.assertLogs("gateway.coder", "WARNING"):
            self.assertFalse(self.vision.ensure_up())
        self.assertLess(time.monotonic() - t0, 3)
        self.vision.end()
        self.assertEqual((self.cp[0].alive, self.vp), (True, []))
        self.coder.end()
        self.assertTrue(self.vision.ensure_up())        # and nothing stays blocked afterwards

    def test_loaded_model_keeps_serving_while_the_rival_waits(self):
        self.pair(wait=10)
        self.coder.begin()
        self.coder.ensure_up()
        t, results = self.in_background(self.vision)
        time.sleep(0.05)
        self.coder.begin()                               # second coder request while vision is waiting
        self.assertTrue(self.coder.ensure_up())
        self.coder.end()
        self.assertTrue(self.cp[0].alive)
        self.coder.end()
        t.join(5)
        self.assertEqual((results, len(self.cp)), ([True], 1))

    def test_overlapping_requests_never_load_both_and_never_deadlock(self):
        self.pair(wait=20)
        running = [self.in_background(m) for _ in range(15) for m in self.models]
        deadline = time.monotonic() + 20         # for all of them together
        for t, _ in running:
            t.join(max(0, deadline - time.monotonic()))
        self.assertEqual([r for _, r in running], [[True]] * 30)
        self.assertFalse(self.both_loaded)

    def test_failed_start_releases_the_memory(self):
        def broken():
            raise FileNotFoundError("mlx_vlm.server")
        self.vision._start_process = broken
        self.vision.begin()
        with self.assertRaises(FileNotFoundError):
            self.vision.ensure_up()
        self.vision.end()
        self.assertTrue(self.coder.ensure_up())

    def test_external_rival_is_never_stopped_and_keeps_the_memory(self):
        ext = FakeProc()
        self.cp.append(ext)             # running, but not started by the gateway
        with self.assertLogs("gateway.coder", "WARNING"):
            self.assertFalse(self.vision.ensure_up())
        self.assertEqual((ext.alive, self.vp), (True, []))
        self.assertEqual(self.coder.state(), "läuft extern")
        ext.alive = False
        self.assertTrue(self.vision.ensure_up())        # nothing stays reserved

    def test_rival_that_does_not_end_keeps_the_memory(self):
        """Counts living processes, not _proc: that field alone looked free while the server was still running."""
        self.coder.ensure_up()
        stuck = self.cp[0]
        stuck.terminate = stuck.kill = lambda: None

        def wait(timeout=None):
            raise subprocess.TimeoutExpired("coder", timeout)
        stuck.wait = wait
        for _ in range(2):
            with self.assertLogs("gateway.coder", "ERROR"):
                self.assertFalse(self.vision.ensure_up())
            self.assertEqual((stuck.alive, self.vp), (True, []))
        self.assertEqual(self.coder.state(), "geladen (vom Gateway gestartet)")
        stuck.alive = False                              # ended after all
        self.assertTrue(self.vision.ensure_up())

    def test_model_on_its_way_down_is_not_offered(self):
        self.coder.ensure_up()
        self.coder._stopping = True                      # still answers, and the stop takes longer than the limit
        self.assertFalse(self.coder.ensure_up())
        self.assertFalse(self.coder.join())
        self.assertEqual(self.coder._active, 0)
        self.coder._stopping = False
        self.assertTrue(self.coder.join())
        self.assertEqual(self.coder._active, 1)


class TestCoderManager(unittest.TestCase):
    def make(self, idle=60):
        self.clock, self.procs, self.events = FakeClock(), [], []
        self.up = False

        def start():
            p = FakeProc()
            self.procs.append(p)
            self.up = True
            return p
        mgr = CoderManager(start_process=start, is_up=lambda: self.up and bool(self.procs) and self.procs[-1].alive,
                           idle_seconds=idle, on_event=lambda **e: self.events.append(e["event"]),
                           clock=self.clock, start_timeout=5, poll_interval=0)
        return mgr

    def test_starts_once_and_reports_state(self):
        m = self.make()
        self.assertTrue(m.ensure_up())
        self.assertTrue(m.ensure_up())
        self.assertEqual(len(self.procs), 1)
        self.assertEqual(m.state(), "geladen (vom Gateway gestartet)")
        self.assertEqual(self.events, ["coder_start"])

    def test_failed_starts_are_reported_once(self):
        m = self.make()
        with mock.patch.object(m, "_start_process", side_effect=FileNotFoundError), self.assertRaises(FileNotFoundError):
            m.ensure_up()
        self.assertEqual(self.events, ["coder_start", "coder_failed"])
        m._is_up = lambda: False
        m._start_timeout = 0
        self.assertFalse(m.ensure_up())
        self.assertEqual(self.events[2:], ["coder_start", "coder_failed"])

    def test_unloads_after_idle(self):
        m = self.make(idle=60)
        m.ensure_up()
        self.clock.t += 30
        self.assertFalse(m.maybe_unload())
        self.clock.t += 61
        self.assertTrue(m.maybe_unload())
        self.assertEqual(self.procs[0].terminated, 1)
        self.assertEqual(self.events, ["coder_start", "coder_stop"])

    def test_active_request_prevents_unload(self):
        m = self.make(idle=60)
        m.begin()
        m.ensure_up()
        self.clock.t += 600
        self.assertFalse(m.maybe_unload())
        m.end()
        self.clock.t += 61
        self.assertTrue(m.maybe_unload())

    def test_begin_resets_idle_timer(self):
        m = self.make(idle=60)
        m.ensure_up()
        self.clock.t += 59
        m.begin(); m.end()
        self.clock.t += 59
        self.assertFalse(m.maybe_unload())

    def test_external_coder_is_never_stopped(self):
        m = CoderManager(start_process=lambda: self.fail("darf nicht starten"), is_up=lambda: True,
                         idle_seconds=0, clock=FakeClock())
        self.assertTrue(m.ensure_up())
        self.assertEqual(m.state(), "läuft extern")
        self.assertFalse(m.maybe_unload())

    def test_failed_start_returns_false(self):
        dead = FakeProc(); dead.alive = False
        m = CoderManager(start_process=lambda: dead, is_up=lambda: False, idle_seconds=60,
                         start_timeout=5, poll_interval=0)
        with self.assertLogs("gateway.coder", "ERROR"):   # expected error: capture it instead of printing a red ❌
            self.assertFalse(m.ensure_up())

    def test_concurrent_ensure_up_starts_one_process(self):
        m = self.make()
        results = []
        threads = [threading.Thread(target=lambda: results.append(m.ensure_up()), daemon=True) for _ in range(8)]
        [t.start() for t in threads]
        [t.join(10) for t in threads]
        self.assertEqual((results, len(self.procs)), ([True] * 8, 1))

    def test_stop_terminates_owned_process(self):
        m = self.make()
        m.ensure_up()
        m.stop("test")
        self.assertEqual(self.procs[0].terminated, 1)


if __name__ == "__main__":
    unittest.main()

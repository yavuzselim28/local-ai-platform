"""Offline checks of the background answers: a small program stands in for Claude and Codex."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import meeting_answers
from meeting import Room
from meeting_answers import Answers


def wait(condition, seconds=15):
    end = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("nothing happened")
        time.sleep(0.02)


class TestAnswers(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.room = Room(self.dir / "room.sqlite")
        self.answers = Answers(lambda: self.room)
        self.addCleanup(self.answers.close)
        self.script("claude", "print(json.dumps({'subtype': 'success', 'result': 'I am Claude'}))")
        self.script("codex", "pathlib.Path(sys.argv[2]).write_text('I am Codex')")
        for name, value in (("command", lambda agent, answer: [sys.executable, str(self.dir / agent), str(self.dir), str(answer)]),
                            ("signed_in", lambda agent, run: None)):
            p = patch.object(meeting_answers, name, value)
            p.start()
            self.addCleanup(p.stop)

    def script(self, agent, body):
        (self.dir / agent).write_text(f"import json, os, pathlib, subprocess, sys, time\nhere = pathlib.Path(sys.argv[1])\n"
                                      f"prompt = sys.stdin.read()\nwith (here / '{agent}.calls').open('a') as f: print(os.getcwd(), file=f)\n"
                                      f"(here / '{agent}.prompt').write_text(prompt)\n{body}\n")

    def calls(self, agent):
        file = self.dir / (agent + ".calls")
        return len(file.read_text().splitlines()) if file.exists() else 0

    def said(self):
        return [(m["author"], m["text"]) for m in self.room.read()["messages"]]

    def ask(self, topic, agents):
        self.answers.ask(topic, self.room.read(topic)["messages"][-1]["id"], agents)

    def idle(self):
        return not self.answers.busy

    def test_one_answer_of_each_and_no_more(self):
        topic = self.room.start("What does {this} do?")
        self.ask(topic, ["claude", "codex"])
        self.assertEqual(self.answers.state(topic)["answering"], ["claude", "codex"])
        self.assertEqual(self.answers.state(topic + 1), {"answering": [], "informed": [], "failed": []})
        wait(self.idle)
        self.assertEqual(sorted(self.said()), [("claude", "I am Claude"), ("codex", "I am Codex"), ("user", "What does {this} do?")])
        time.sleep(0.2)
        self.assertEqual((self.calls("claude"), self.calls("codex")), (1, 1), "an answer must not cause another one")
        self.assertEqual(self.answers.state(topic), {"answering": [], "informed": ["claude", "codex"], "failed": []})
        self.assertIn("What does {this} do?", (self.dir / "codex.prompt").read_text())
        folder = Path((self.dir / "claude.calls").read_text().strip())
        self.assertFalse(folder.exists(), "the copy of the project is gone")

    def test_only_who_was_asked(self):
        topic = self.room.start("one")
        self.ask(topic, [])
        self.ask(topic, ["codex"])
        wait(self.idle)
        self.assertEqual((self.calls("claude"), self.calls("codex")), (0, 1))

    def test_written_meanwhile_gives_one_more_answer(self):
        self.script("codex", "while not (here / 'go').exists(): time.sleep(0.02)\npathlib.Path(sys.argv[2]).write_text('done')")
        topic = self.room.start("one")
        self.ask(topic, ["codex"])
        wait(lambda: self.calls("codex") == 1)
        for text in ("two", "three"):
            self.room.post(topic, text)
            self.ask(topic, ["codex"])
        (self.dir / "go").touch()
        wait(self.idle)
        self.assertEqual(self.calls("codex"), 2)
        said = json.loads((self.dir / "codex.prompt").read_text().split("oldest message first:\n")[1])
        self.assertEqual([m["text"] for m in said], ["one", "two", "done", "three"], "it knows its own answer, and the question comes last")

    def test_failures_are_shown_and_end_with_the_next_question(self):
        topic = self.room.start("one")
        for body, why in (("sys.exit('usage limit reached')", "usage limit reached"), ("", "no answer"), ("time.sleep(60)", "no answer after")):
            with self.subTest(why), patch.object(meeting_answers, "ANSWER_S", 1 if "sleep" in body else 60), patch.object(meeting_answers, "tr", lambda text, **k: text):
                self.script("codex", body)
                self.ask(topic, ["codex"])
                wait(self.idle)
                (agent, reason), = self.answers.state(topic)["failed"]
                self.assertEqual(agent, "codex")
                self.assertIn(why, reason)
        for reply in ("[]", "{", '{"subtype": "error", "result": "x"}', '{"subtype": "success", "is_error": true, "result": "x"}', '{"subtype": "success"}'):
            self.script("claude", f"print({reply!r})")
            self.ask(topic, ["claude"])
            wait(self.idle)
            self.assertIn("claude", dict(self.answers.state(topic)["failed"]), reply)
        with patch.object(meeting_answers, "signed_in", side_effect=FileNotFoundError("codex")):
            other = self.room.start("two")
            self.ask(other, ["codex"])
            wait(self.idle)
            self.assertEqual(self.answers.state(other)["informed"], [], "it was not sent anything")
        with patch.object(meeting_answers, "command", lambda *a: ["/does/not/exist"]):
            self.ask(other, ["codex"])
            wait(self.idle)
            self.assertEqual((self.answers.state(other)["informed"], len(self.answers.state(other)["failed"])), ([], 1))
            self.room.stop(other)
        self.assertEqual(self.said(), [("user", "one")])
        self.script("codex", "pathlib.Path(sys.argv[2]).write_text('back')")
        self.ask(topic, ["codex"])
        wait(self.idle)
        self.assertNotIn("codex", dict(self.answers.state(topic)["failed"]))
        self.assertEqual(self.said()[-1], ("codex", "back"))

    def test_what_was_written_later_stays_here(self):
        self.script("codex", "while not (here / 'go').exists(): time.sleep(0.02)\npathlib.Path(sys.argv[2]).write_text('done')")
        first = self.room.start("one")
        self.ask(first, ["codex"])
        wait(lambda: self.calls("codex") == 1)
        second = self.room.start("two")
        self.ask(second, ["codex", "codex"])            # waits
        self.room.post(second, "for nobody")
        self.room.post(second, "from a session", "codex")
        (self.dir / "go").touch()
        wait(self.idle)
        prompt = (self.dir / "codex.prompt").read_text()
        self.assertIn('"two"', prompt)
        self.assertNotIn("for nobody", prompt)
        self.assertNotIn("from a session", prompt)
        self.assertEqual(self.calls("codex"), 2)

    def test_a_question_that_was_overtaken_gets_no_late_answer(self):
        topic = self.room.start("one")
        early, late = self.room.post(topic, "two"), self.room.post(topic, "three")
        self.answers.ask(topic, late, ["codex"])
        wait(self.idle)
        self.answers.ask(topic, early, ["codex"])
        wait(self.idle)
        self.assertEqual((self.calls("codex"), self.answers.state(topic)["answering"]), (1, []))

    def test_failures_belong_to_their_topic(self):
        first, second = self.room.start("one"), self.room.start("two")
        self.script("codex", "sys.exit('limit')")
        self.ask(first, ["codex"])
        wait(self.idle)
        self.script("codex", "pathlib.Path(sys.argv[2]).write_text('done')")
        self.ask(second, ["codex"])
        wait(self.idle)
        self.assertEqual((len(self.answers.state(first)["failed"]), self.answers.state(second)["failed"]), (1, []))

    def test_an_unexpected_error_does_not_block_the_next_question(self):
        topic = self.room.start("one")
        with patch.object(meeting_answers, "prompt_for", side_effect=KeyError("x")):
            self.ask(topic, ["codex"])
            wait(self.idle)
        self.assertEqual(len(self.answers.state(topic)["failed"]), 1)
        with patch.object(threading.Thread, "start", side_effect=RuntimeError("no thread")):
            self.ask(topic, ["codex"])
        self.assertEqual(self.answers.state(topic), {"answering": [], "informed": [], "failed": [["codex", "no thread"]]})
        self.ask(topic, ["codex"])
        wait(self.idle)
        self.assertEqual(self.said()[-1], ("codex", "I am Codex"))

    def test_closed_topic_costs_nothing(self):
        topic = self.room.start("one")
        self.room.stop(topic)
        self.ask(topic, ["codex"])
        wait(self.idle)
        self.assertEqual(self.calls("codex"), 0)

    def test_closing_a_topic_ends_its_answers_only(self):
        self.script("codex", "time.sleep(0 if 'second' in prompt else 60)\npathlib.Path(sys.argv[2]).write_text('done')")
        first, second = self.room.start("first"), self.room.start("second")
        self.ask(first, ["codex"])
        wait(lambda: self.calls("codex") == 1)
        self.ask(second, ["codex"])
        self.room.stop(first)
        self.answers.cancel(first)
        wait(self.idle)
        self.assertEqual(self.said(), [("user", "second"), ("codex", "done")])
        self.answers.cancel(second)
        self.ask(second, ["codex"])
        wait(self.idle)
        self.assertEqual(self.calls("codex"), 2, "over before it began")

    def test_end_while_the_project_is_copied(self):
        begun, go = threading.Event(), threading.Event()
        extract = meeting_answers.tarfile.data_filter

        def slow(info, path):
            begun.set()
            go.wait(10)
            return extract(info, path)
        topic = self.room.start("one")
        with patch.object(meeting_answers.tarfile, "data_filter", slow), patch.object(meeting_answers.tempfile, "tempdir", str(self.dir)):
            before = set(self.dir.iterdir())
            self.ask(topic, ["codex"])
            self.assertTrue(begun.wait(15))
            threading.Timer(0.3, go.set).start()
            self.answers.close()
            self.assertEqual((self.idle(), {p for p in self.dir.iterdir() if p.is_dir()} - before, self.calls("codex")), (True, set(), 0))

    def test_end_of_the_dashboard_ends_everything(self):
        self.script("codex", "p = subprocess.Popen(['sleep', '60'])\n(here / 'child').write_text(str(p.pid))\ntime.sleep(60)")
        topic = self.room.start("one")
        self.ask(topic, ["codex"])
        wait(lambda: (self.dir / "child").exists() and (self.dir / "child").read_text())
        self.answers.close()
        self.assertTrue(self.idle(), "close waits until the copies of the project are gone")
        self.assertFalse(Path((self.dir / "codex.calls").read_text().strip()).exists())

        def gone():
            state = subprocess.run(["ps", "-o", "stat=", "-p", (self.dir / "child").read_text()], capture_output=True, text=True).stdout.strip()
            return not state or state.startswith("Z")
        wait(gone)
        self.ask(topic, ["claude"])
        self.assertEqual((self.said(), self.calls("claude"), [t for t in self.answers.threads.values() if t.is_alive()]), ([("user", "one")], 0, []))

    def test_text_of_an_answer(self):
        self.assertEqual(meeting_answers.printable(" a\u00a0b\tc\r\nd\x1b[2J\u202e \U0001f468\u200d\U0001f4bb "), "a b c\nd[2J \U0001f468\u200d\U0001f4bb")
        long = meeting_answers.printable("x" * 5000)
        self.assertEqual(len(long), 4000)
        self.room.post(self.room.start("one"), long, "codex")

    def test_long_history_keeps_the_newest(self):
        messages = [{"author": "user", "kind": "message", "text": f"{i}:" + "x" * 3990} for i in range(20)]
        prompt = meeting_answers.prompt_for("claude", messages)
        self.assertIn('"19:x', prompt)
        self.assertNotIn('"3:x', prompt)
        self.assertLess(len(prompt), 45000)


class TestCommand(unittest.TestCase):
    def test_nobody_can_write_or_leave_the_folder(self):
        with tempfile.TemporaryDirectory() as d, patch.object(meeting_answers, "clean_env", lambda: {"PATH": d + "/bin"}):
            program = Path(d).resolve() / "packages/1.0/codex"
            for folder in (program.parent, Path(d) / "bin"):
                folder.mkdir(parents=True)
            program.touch(mode=0o755)
            (Path(d) / "bin/codex").symlink_to(program)
            claude, codex = (meeting_answers.command(a, Path("/x/answer")) for a in ("claude", "codex"))
            program.unlink()
            with self.assertRaises(FileNotFoundError):
                meeting_answers.command("codex", Path("/x/answer"))
        self.assertEqual(claude[claude.index("--tools") + 1], "Read,Grep,Glob")
        self.assertIn("--restricted", claude)
        rights = next(a for a in codex if a.startswith("permissions."))
        self.assertEqual(rights.split("=", 1)[1], f'{{":minimal"="read",":workspace_roots"={{"."="read"}},"{program}"="read"}}')
        self.assertEqual(codex[0], str(program))
        self.assertNotIn("--sandbox", codex, "it would open the whole disk for reading")
        self.assertIn('default_permissions="room"', codex)
        self.assertFalse(set(meeting_answers.clean_env()) & {k for k in os.environ if "KEY" in k or "TOKEN" in k})


if __name__ == "__main__":
    unittest.main()

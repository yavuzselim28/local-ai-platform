"""ai eval without a model: the tasks can be solved, the sandbox holds, and only clear differences are a warning."""
import copy
import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import testing  # noqa: F401 — first: no real state
from agents import evaluation as ev
from agents.evaluation_tasks import CODE, TASKS, Task, matches

SOLUTIONS = {
    "roman": '''
def to_roman(n):
    if not 1 <= n <= 3999: raise ValueError(n)
    out = ""
    for v, s in ((1000,"M"),(900,"CM"),(500,"D"),(400,"CD"),(100,"C"),(90,"XC"),(50,"L"),(40,"XL"),(10,"X"),(9,"IX"),(5,"V"),(4,"IV"),(1,"I")):
        while n >= v: out += s; n -= v
    return out''',
    "intervals": '''
def merge_intervals(intervals):
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]: out[-1] = (out[-1][0], max(b, out[-1][1]))
        else: out.append((a, b))
    return out''',
    "lru": '''
class LRUCache:
    def __init__(self, capacity): self.n, self.d = capacity, {}
    def get(self, k):
        if k not in self.d: return None
        self.d[k] = v = self.d.pop(k); return v
    def put(self, k, v):
        self.d.pop(k, None); self.d[k] = v
        if len(self.d) > self.n: del self.d[next(iter(self.d))]''',
    "duration": '''
import re
def parse_duration(t):
    m = re.fullmatch(r"(?:(\\d+)h)?(?:(\\d+)m)?(?:(\\d+)s)?", t)
    if not t or not m: raise ValueError(t)
    h, mi, s = (int(x or 0) for x in m.groups()); return h*3600 + mi*60 + s''',
    "levenshtein": '''
def levenshtein(a, b):
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        new = [i]
        for j, y in enumerate(b, 1): new.append(min(new[-1] + 1, row[j] + 1, row[j-1] + (x != y)))
        row = new
    return row[-1]''',
    "order": '''
def build_order(deps):
    out, state = [], {}
    def visit(p):
        if state.get(p) == 1: raise ValueError(p)
        if p in state: return
        state[p] = 1
        for q in deps.get(p, []): visit(q)
        state[p] = 2; out.append(p)
    for p in deps: visit(p)
    return out''',
    "workdays": '''
from datetime import timedelta
def add_workdays(day, n, holidays):
    while n:
        day += timedelta(1)
        n -= day.weekday() < 5 and day not in holidays
    return day''',
    "flatten": '''
def flatten(data):
    out = {}
    for k, v in data.items():
        if isinstance(v, dict) and v: out.update({f"{k}.{x}": y for x, y in flatten(v).items()})
        else: out[k] = v
    return out''',
    "iban": '''
import re
def is_iban(text):
    t = text.replace(" ", "").upper()
    if not re.fullmatch(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}", t): return False
    return int("".join(str(int(c, 36)) for c in t[4:] + t[:4])) % 97 == 1''',
    "words": '''
import re
from collections import Counter
def top_words(text, n):
    return sorted(Counter(re.findall(r"[^\\W\\d_]+", text.lower())).items(), key=lambda x: (-x[1], x[0]))[:n]''',
    "bugfix": '''
def lower_bound(a, x):
    lo, hi = 0, len(a)
    while lo < hi:
        mid = (lo + hi) // 2
        if a[mid] < x: lo = mid + 1
        else: hi = mid
    return lo''',
    "csv": '''
def split_csv(line):
    out, cur, q, i = [], "", False, 0
    while i < len(line):
        c = line[i]
        if q:
            if c == '"' and line[i+1:i+2] == '"': cur += c; i += 1
            elif c == '"': q = False
            else: cur += c
        elif c == '"': q = True
        elif c == ",": out.append(cur); cur = ""
        else: cur += c
        i += 1
    return out + [cur]''',
    "spiral": '''
def spiral(m):
    out, m = [], [list(r) for r in m]
    while m:
        out += m.pop(0)
        m = [list(r) for r in zip(*m)][::-1]
    return out''',
    "calc": '''
import re
def calc(text):
    t = re.findall(r"\\d+\\.?\\d*|[-+*/()]", text)
    def atom():
        x = t.pop(0)
        if x == "-": return -atom()
        if x == "(":
            v = add(); t.pop(0); return v
        return float(x)
    def mul():
        v = atom()
        while t and t[0] in "*/":
            v = v * atom() if t.pop(0) == "*" else v / atom()
        return v
    def add():
        v = mul()
        while t and t[0] in "+-":
            v = v + mul() if t.pop(0) == "+" else v - mul()
        return v
    return add()''',
}
ANSWERS = {"dativ": "Kindern.", "genitiv": "des starken Regens", "capital": "Canberra", "percent": "57,8", "youngest": "**Clara**",
           "json": '{"name": "Mira Holt", "city": "Porto", "age": 42}', "sort": "88, 42, 21, 19, 7, 3", "swim": "Swum",
           "bullets": "- a\n- b\n- c", "primes": "23, 29, 31, 37", "translate": "The contract was terminated yesterday.", "unknown": "not stated",
           "context": "KIESEL-427", "train": "Er kommt an um\n**12:25 Uhr**", "handwriting": "237,50 € von Frau Müller"}
WRONG = {"dativ": "Kinder", "percent": "57,9", "youngest": "Clara oder David", "bullets": "Hier:\n- a\n- b\n- c", "sort": "3, 7, 19, 21, 42, 88",
         "train": "12:35", "json": '{"name": "Mira Holt", "city": "Leeds", "age": 42}', "unknown": "Mira. not stated", "handwriting": "237,50 €"}


def result(**wrong):
    """Everything solved except what is named."""
    return {"time": 1_798_000_000, "seconds": 200, "versions": {"mlx-lm": "1.0"}, "models": {"daily": "m"},
            "speed": {"qwen-fast": {"tokens_s": 17.0, "first_s": 0.5, "memory_gb": 16.0}},
            "tasks": {t.id: {"ok": t.id not in wrong, "print": t.fingerprint, "group": t.group, "seconds": 1.0} for t in TASKS}}


class TestTasks(unittest.TestCase):
    def test_sample_solutions_pass_and_nothing_else_does(self):
        self.assertEqual(set(SOLUTIONS), {t.id for t in CODE})
        for task in CODE:
            with self.subTest(task.id):
                self.assertTrue(ev.judge(task, {"text": f"Sure:\n```python\n{SOLUTIONS[task.id]}\n```\nDone."}))
                name = SOLUTIONS[task.id].split("def ")[1].split("(")[0]
                self.assertFalse(ev.run_code(f"def {name}(*a): return None", task.tests))
        self.assertFalse(ev.run_code("import sys; sys.exit(0)", CODE[0].tests), "ending early is no success")
        self.assertFalse(ev.run_code("this is no code", CODE[0].tests))

    def test_answers(self):
        self.assertEqual(set(ANSWERS), {t.id for t in TASKS if t.expect or t.data})
        for task in TASKS:
            if task.expect or task.data:
                with self.subTest(task.id):
                    self.assertTrue(matches(task, ANSWERS[task.id]))
                    self.assertFalse(matches(task, WRONG.get(task.id, "I do not know")))
        self.assertEqual(len({t.id for t in TASKS}), len(TASKS))
        self.assertTrue(all((ev.ROOT / "scripts/testdata" / t.image).is_file() for t in TASKS if t.image))

    def test_json_is_compared_as_data(self):
        task = next(t for t in TASKS if t.data)
        for answer, ok in (('{"age": 42,\n "city": "Porto", "name": "Mira Holt"}', True), ('{"Name": "Mira Holt", "city": "Porto", "age": 42}', False),
                           ('{"name": "Mira Holt", "city": "Porto", "age": "42"}', False), ('{"name": "Mira Holt"', False)):
            self.assertIs(matches(task, answer), ok, answer)

    def test_tool(self):
        task = next(t for t in TASKS if t.tool)
        for calls, ok in (([{"name": "lookup", "arguments": '{"id": 17}'}], True), ([{"name": "lookup", "arguments": '{"id": "17"}'}], False),
                          ([], False), ([{"name": "lookup", "arguments": "{"}], False), ([{"name": "lookup", "arguments": '{"id": 17}'}] * 2, False)):
            self.assertIs(ev.judge(task, {"text": "", "calls": calls}), ok)


class TestSandbox(unittest.TestCase):
    def test_code_of_the_model_reaches_nothing(self):
        other = subprocess.Popen(["sleep", "30"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        with tempfile.NamedTemporaryFile(dir=Path.home(), prefix=".ai-eval-test-") as secret, tempfile.NamedTemporaryFile() as outside, \
                socket_server() as port:
            for name, code in {"write": "open('/tmp/ai-eval-test', 'w')", "home": f"open({secret.name!r}).read()",
                               "outside the home folder": f"open({outside.name!r}).read()", "kill": f"import os; os.kill({other.pid}, 9)",
                               "network": f"import socket; socket.create_connection(('127.0.0.1', {port}), 2)",
                               "process": "import os; os.fork()", "environment": "import os; assert os.environ.get('HOME')"}.items():
                with self.subTest(name):
                    self.assertFalse(ev.run_code(code, ""))
        self.assertFalse(Path("/tmp/ai-eval-test").exists())
        self.assertIsNone(other.poll())
        self.assertTrue(ev.run_code("import re, json, heapq, datetime", ""))      # what is needed works

    def test_endless_code_ends(self):
        with mock.patch.object(ev, "CODE_S", 1):
            self.assertFalse(ev.run_code("while True: pass", ""))

    def test_memory_and_output_are_limited(self):
        with mock.patch.object(ev, "CODE_MB", 150):
            self.assertFalse(ev.run_code("import time; x = bytearray(300_000_000); time.sleep(3)", ""))
            self.assertTrue(ev.run_code("x = bytearray(1_000_000)", ""))
        with mock.patch.object(ev, "CODE_OUTPUT", 10_000):
            self.assertFalse(ev.run_code("print('x' * 100_000, flush=True)", ""))

    def test_below_a_shared_prefix_only_python_is_open(self):
        with tempfile.TemporaryDirectory() as d:
            prefix = Path(d).resolve()
            (prefix / "lib/python3").mkdir(parents=True)
            (prefix / "etc").mkdir()
            with mock.patch.object(ev.sys, "base_prefix", str(prefix)), \
                    mock.patch.object(ev.sysconfig, "get_path", lambda name: str(prefix / "lib/python3")):
                rules = ev.sandbox()
        self.assertIn(f'(subpath "{prefix}/lib/python3")', rules)
        self.assertNotIn(f'"{prefix}")', rules)

    def test_awake_only_during_the_block(self):
        with mock.patch.object(ev.subprocess, "Popen") as popen, self.assertRaises(KeyError), ev.awake():
            popen.return_value.kill.assert_not_called()
            raise KeyError
        popen.return_value.kill.assert_called_once()
        with mock.patch.object(ev.subprocess, "Popen", side_effect=OSError), ev.awake():
            pass

    def test_missing_sandbox_is_no_wrong_answer(self):
        with mock.patch.object(ev, "SANDBOX", "(broken"), self.assertRaises(ev.NotReady):
            ev.run_code("x = 1", "")


class socket_server:
    """A gateway that answers with prepared events."""
    def __init__(self, *events, route="daily", status=200, seen=None):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if seen is not None:
                    seen.append((body, dict(self.headers)))
                self.send_response(status)
                self.send_header("X-Qwen-Route", route)
                self.end_headers()
                for e in events:
                    if callable(e):
                        e = e()
                    self.wfile.write(f"data: {e if isinstance(e, str) else json.dumps(e)}\n\n".encode())

            def log_message(self, *a):
                pass
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.handle_error = lambda *a: None        # the client hangs up on purpose

    def __enter__(self):
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.server.server_address[1]

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


def delta(**fields):
    return {"choices": [{"delta": fields}]}


class TestAsking(unittest.TestCase):
    BODY = {"model": "qwen-fast", "messages": [{"role": "user", "content": "x"}]}

    def test_answer_and_tool_calls_are_put_together(self):
        call = lambda **f: delta(tool_calls=[{"index": 0, "function": f}])  # noqa: E731
        seen = []
        with socket_server(delta(reasoning="hm"), delta(content="Can"), delta(content="berra"), call(name="lookup", arguments='{"id"'),
                           call(arguments=": 17}"), "[DONE]", seen=seen) as port:
            reply = ev.ask(self.BODY, port, 5)
        self.assertEqual((reply["text"], reply["calls"]), ("Canberra", [{"name": "lookup", "arguments": '{"id": 17}'}]))
        body, headers = seen[0]
        self.assertEqual((body["temperature"], headers["X-Qwen-Memory"]), (0, "off"))       # repeatable, and not into the memory

    def test_what_is_no_answer_is_no_result(self):
        for events, more in (((delta(content="half"),), {}), (("[DONE]",), {"route": "coder"}), (("[DONE]",), {"status": 503}),
                             (({"error": "x"}, "[DONE]"), {})):
            with self.subTest(events=events, **more), socket_server(*events, **more) as port, self.assertRaises(ev.NotReady):
                ev.ask(self.BODY, port, 5)

    def test_an_answer_that_never_ends(self):
        def slow():
            time.sleep(0.1)
            return delta(content="x")
        with socket_server(*[slow] * 40) as port, self.assertRaises(ev.NotReady):
            start = time.monotonic()                    # not before: the name lookup of the server can take half a minute
            ev.ask(self.BODY, port, 0.5)            # something arrives all the time, still it is over after half a second
        self.assertLess(time.monotonic() - start, 3)
        with mock.patch.object(ev, "ALL_S", 0), mock.patch.object(ev.versions, "_package", return_value="1.0"), self.assertRaises(ev.NotReady):
            ev.evaluate(1)

    def test_speed_counts_tokens_not_events(self):
        def pause(text):
            return lambda: time.sleep(0.05) or delta(content=text)
        usage = {"choices": [], "usage": {"completion_tokens": 101}}
        for parts in (["a"] * 9, ["aaa"] * 3):
            with self.subTest(len(parts)), socket_server(*map(pause, parts), usage, "[DONE]") as port:
                speed, span = ev.ask(self.BODY, port, 5)["tokens_s"], 0.05 * (len(parts) - 1)
                self.assertTrue(100 / span / 3 < speed <= 100 / span * 1.05, speed)
        with socket_server(pause("a"), pause("b"), "[DONE]") as port:
            self.assertIsNone(ev.ask(self.BODY, port, 5)["tokens_s"])       # not known is not zero

    def test_memory_that_cannot_be_read(self):
        for text in ("", "other format"):
            with mock.patch.object(ev.subprocess, "run", return_value=mock.Mock(stdout="17\n" + text)):
                self.assertIsNone(ev.memory_gb(1))

    def test_all_tasks_in_one_run(self):
        def ask(body, port, timeout=0):
            task = next((t for t in TASKS if ev.request(t)["messages"] == body["messages"]), None)
            text = "" if task is None or task.tool else SOLUTIONS.get(task.id) or ANSWERS[task.id]
            if task and task.id == "capital":
                text = "Sydney"
            return {"text": text, "calls": [{"name": "lookup", "arguments": task.tool}] if task and task.tool else [], "seconds": 1, "first": .5, "tokens_s": 17}
        with mock.patch.multiple(ev, ask=ask, memory_gb=lambda port: 16.0), mock.patch.object(ev.versions, "_package", return_value="1.0"):
            r = ev.evaluate()
        self.assertEqual({i for i, t in r["tasks"].items() if not t["ok"]}, {"capital"})
        self.assertEqual(r["tasks"]["capital"]["answer"], "Sydney")
        self.assertEqual(set(r["speed"]), {"qwen-fast", "qwen-coder"})


class TestComparing(unittest.TestCase):
    def test_only_clear_differences_are_a_warning(self):
        same = result()
        self.assertEqual(ev.compare(same, same), ([], []))
        self.assertEqual([len(x) for x in ev.compare(same, result(capital=1))], [0, 1])           # one: mentioned
        self.assertEqual([len(x) for x in ev.compare(same, result(capital=1, lru=1))], [1, 0])
        self.assertEqual([len(x) for x in ev.compare(result(sort=1), result(capital=1, lru=1))], [0, 1])      # one won, too

    def test_speed_and_memory(self):
        for key, small, big in (("tokens_s", 13.5, 12.0), ("memory_gb", 18.0, 20.0)):
            for value, warnings in ((small, 0), (big, 1), (None, 0)):
                new = copy.deepcopy(result())
                new["speed"]["qwen-fast"][key] = value
                with self.subTest(key=key, value=value):
                    self.assertEqual(len(ev.compare(result(), new)[0]), warnings)

    def test_changed_task_is_not_compared(self):
        old = result()
        for i in ("capital", "lru"):
            old["tasks"][i]["print"] = "other"
        worse, other = ev.compare(old, result(capital=1, lru=1))
        self.assertEqual((worse, len(other)), ([], 1))
        self.assertIn("28 von 30", other[0])
        for t in old["tasks"].values():
            t["print"] = "other"
        self.assertEqual(len(ev.compare(old, result())[0]), 1)         # nothing compared is not "no difference"
        self.assertNotEqual(Task("a", "m", "x").fingerprint, Task("a", "m", "y").fingerprint)


class TestCommand(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = mock.patch.object(ev, "STORE", Path(tmp.name) / "eval")
        p.start()
        self.addCleanup(p.stop)

    def call(self, *args, **evaluate):
        out = io.StringIO()
        with mock.patch.object(ev, "evaluate", **evaluate), redirect_stdout(out), redirect_stderr(out):
            return ev.main(list(args)), out.getvalue()

    def test_run_compare_and_show_again(self):
        self.assertEqual(self.call("--last")[0], 1)
        self.assertIn("zum Vergleichen", self.call(return_value=result())[1])
        later = dict(result(capital=1, lru=1), time=1_798_000_100)
        for args in ((), ("--last",)):
            code, text = self.call(*args, return_value=later)
            self.assertEqual(code, 0)                       # advice, no failure
            self.assertIn("⚠️", text)
            self.assertIn("capital, lru", text)

    def test_not_ready_leaves_nothing(self):
        code, text = self.call(side_effect=ev.NotReady("HTTP 503"))
        self.assertEqual((code, ev.saved()), (2, []))
        self.assertIn("ai start", text)

    def test_store_is_bounded_and_survives_a_broken_file(self):
        with mock.patch.object(ev, "KEEP", 3):
            for n in range(5):
                ev.save(dict(result(), time=1_798_000_000 + n))
        self.assertEqual(len(ev.saved()), 3)
        (ev.STORE / "0.json").write_text("{broken")
        self.assertEqual(len(ev.saved()), 3)
        for n, change in enumerate(({"tasks": {"a": {}}}, {"speed": {"qwen-fast": None}}, {"time": None}, {"models": []}, {"versions": None})):
            (ev.STORE / f"{n}.json").write_text(json.dumps({**result(), **change}))        # readable, but not complete
        self.assertEqual(len(ev.saved()), 3)
        with mock.patch.object(os, "replace", side_effect=OSError("full")), self.assertRaises(OSError):
            ev.save(result())
        self.assertEqual(list(ev.STORE.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()

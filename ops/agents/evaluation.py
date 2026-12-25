"""ai eval: does the model still answer as well and as fast as before? Fixed questions, judged by a program, not by a model.

  ai eval            ask all questions (some minutes, the stack has to run) and compare with the last results
  ai eval --last     show the last results again

Meant for before and after an update of mlx-lm or another model. It only reports, it never blocks or changes anything.
Do not chat meanwhile, that makes the times worse. Code written by the model runs in the sandbox of macOS: it can read Python
itself and nothing else, not write, not reach the network or other processes, and time, memory and output are limited.
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import http.client
import json
import os
import re
import secrets
import statistics
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "ops"), str(ROOT / "scripts")]
from agents import versions  # noqa: E402
from agents.evaluation_tasks import TASKS, Task, matches  # noqa: E402
from gateway import config  # noqa: E402
from gateway.memory import OFF_HEADER  # noqa: E402
from i18n import N_, moment, tr  # noqa: E402

STORE = Path.home() / "Library/Application Support/local-ai-platform/eval"
KEEP = 60
SPEED = "Describe in detail how a bicycle works, from the pedals to the wheels."
SPEED_TOKENS, SPEED_RUNS = 150, 3
LOST, SLOWER, BIGGER = 2, 0.25, 0.20        # what is worth a warning, see ops/README.md for the measured noise
CODE_S, CODE_MB, CODE_OUTPUT = 10, 1000, 1_000_000
ASK_S, ALL_S = 300, 1200                    # for one answer and for everything: the daily run must not wait for ever
GROUPS = {"answers": N_("questions"), "code": N_("programming"), "image": N_("image task")}
LOOKUP = {"type": "function", "function": {"name": "lookup", "description": "Look up a book by number", "parameters": {
    "type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}}}
SANDBOX = """(version 1)(deny default)(allow sysctl-read)(allow file-read-metadata)
(allow file-read* (literal "/") (subpath "/System") (subpath "/usr/lib") (subpath "/usr/share") (literal "/dev/null")
 (literal "/dev/urandom") (literal "/dev/random"))"""


class NotReady(RuntimeError):
    """The questions could not be asked. That says nothing about the model."""


# ── Asking ─────────────────────────────────────────────────────
def ask(body: dict, port: int, timeout: float = ASK_S) -> dict:
    """One streamed request: content, tool calls, tokens and times. timeout: for the whole answer."""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    text, calls, stamps, done, tokens = "", {}, [], False, None
    start = time.monotonic()
    end = None
    try:
        conn.connect()
        end = threading.Timer(timeout, _hang_up, [conn.sock])       # the timeout of the socket starts again with every byte
        end.daemon = True
        end.start()
        conn.request("POST", "/v1/chat/completions",
                     json.dumps({"stream": True, "stream_options": {"include_usage": True}, "temperature": 0, **body}),
                     {"Content-Type": "application/json", OFF_HEADER: "off", "X-Qwen-Activity": "eval", **config.auth_headers()})
        response = conn.getresponse()
        if response.status != 200:
            raise NotReady(f"HTTP {response.status}")
        route = response.getheader("X-Qwen-Route")
        wanted = config.PUBLIC_MODELS[body["model"]][0]
        if route != wanted:                     # e.g. Daily steps in while the Coder cannot start
            raise NotReady(tr("{wanted} was asked, {route} answered", wanted=wanted, route=route))
        for raw in response:
            line = raw.decode("utf-8", "replace").strip()
            if line == "data: [DONE]":
                done = True
                break
            if not line.startswith("data:"):
                continue
            event = json.loads(line[5:])
            if event.get("error"):
                raise NotReady(str(event["error"])[:200])
            tokens = (event.get("usage") or {}).get("completion_tokens") or tokens
            delta = ((event.get("choices") or [{}])[0]).get("delta") or {}
            if any(delta.get(k) for k in ("content", "reasoning", "reasoning_content", "tool_calls")):
                stamps.append(time.monotonic())
            text += delta.get("content") or ""
            for call in delta.get("tool_calls") or []:
                entry = calls.setdefault(call.get("index", 0), {"name": "", "arguments": ""})
                for key in entry:
                    entry[key] += (call.get("function") or {}).get(key) or ""
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise NotReady(f"{type(e).__name__}: {e}"[:200]) from e
    finally:
        if end:
            end.cancel()
        conn.close()
    if not done:
        raise NotReady(tr("the answer broke off"))
    span = stamps[-1] - stamps[0] if len(stamps) > 1 else 0
    return {"text": text, "calls": list(calls.values()), "seconds": time.monotonic() - start,
            "first": stamps[0] - start if stamps else None, "tokens_s": (tokens - 1) / span if span and tokens else None}


def _hang_up(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)


def request(task: Task) -> dict:
    content: str | list = task.prompt
    if task.image:
        data = base64.b64encode((ROOT / "scripts/testdata" / task.image).read_bytes()).decode()
        content = [{"type": "text", "text": task.prompt}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + data}}]
    return {"model": task.model, "max_tokens": task.max_tokens, "messages": [{"role": "user", "content": content}],
            **({"tools": [LOOKUP]} if task.tool else {})}


# ── Judging ────────────────────────────────────────────────────
def code_of(answer: str) -> str:
    blocks = re.findall(r"```[\w+-]*[ \t]*\n(.*?)```", answer, re.S)
    return max(blocks, key=len) if blocks else answer


def sandbox() -> str:
    """SANDBOX and what Python itself needs. Below a prefix like /usr/local there is more than Python."""
    exe, base = Path(sys.executable).resolve(), Path(sys.base_prefix).resolve()
    if ".framework" in base.as_posix():
        parts = [f"(subpath {json.dumps(str(base))})"]
    else:
        parts = [f"(subpath {json.dumps(str(Path(p).resolve()))})" for p in {sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib")}]
        parts += [f"(literal {json.dumps(str(p))})" for p in (exe, *base.glob("lib/libpython*"))]
    return f"{SANDBOX}(allow process-exec {' '.join(parts)})(allow file-read* {' '.join(parts)})"


def run_code(code: str, tests: str) -> bool:
    """Does the code pass? A secret word at the very end: ending early with exit code 0 is no success."""
    word = secrets.token_hex(16)
    limit = (f"import resource; resource.setrlimit(resource.RLIMIT_CPU, ({CODE_S}, {CODE_S}))\n"
             f"resource.setrlimit(resource.RLIMIT_FSIZE, ({CODE_OUTPUT}, {CODE_OUTPUT}))\n")
    program = f"{limit}exec(compile({code!r}, 'answer', 'exec'), globals())\n{tests}\nprint({word!r})\n"
    cmd = ["/usr/bin/sandbox-exec", "-p", sandbox(),
           str(Path(sys.executable).resolve()), "-I", "-S", "-c", program]
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:        # a file: the system limits its size
        p = subprocess.Popen(cmd, cwd="/", env={}, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        try:
            deadline = time.monotonic() + CODE_S + 5
            while p.poll() is None and time.monotonic() < deadline and _megabytes(p.pid) < CODE_MB:
                time.sleep(0.05)
        finally:
            if stopped := p.poll() is None:
                p.kill()
            p.wait()
        out.seek(0)
        err.seek(0)
        output, error = out.read().decode("utf-8", "replace"), err.read().decode("utf-8", "replace")
    if "sandbox-exec:" in error or "sandbox_apply" in error:
        raise NotReady(tr("the sandbox for the code does not work: {error}", error=error[-200:]))
    return not stopped and p.returncode == 0 and output.strip().endswith(word)


def _megabytes(pid: int) -> float:
    out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=10).stdout.strip()
    return int(out) / 1024 if out else 0


def judge(task: Task, reply: dict) -> bool:
    if task.tests:
        return run_code(code_of(reply["text"]), task.tests)
    if task.tool:
        with contextlib.suppress(ValueError):
            return [(c["name"], json.loads(c["arguments"])) for c in reply["calls"]] == [("lookup", json.loads(task.tool))]
        return False
    return matches(task, reply["text"])


# ── Measuring ──────────────────────────────────────────────────
def memory_gb(port: int) -> float | None:
    """Memory of a model server including what the GPU uses of it."""
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError, IndexError, TypeError):
        pid = subprocess.run(["lsof", "-nP", f"-tiTCP:{port}", "-sTCP:LISTEN"], capture_output=True, text=True, timeout=10).stdout.split()[0]
        out = subprocess.run(["footprint", "-f", "bytes", "-p", pid], capture_output=True, text=True, timeout=30).stdout
        return round(int(re.search(r"phys_footprint: (\d+) B", out)[1]) / 1e9, 1)
    return None


def _median(values: list, digits: int) -> float | None:
    return round(statistics.median(values), digits) if None not in values else None


def measure(model: str, port: int, left=lambda: ASK_S) -> dict:
    """The first request loads and warms up and is not counted."""
    body = {"model": model, "max_tokens": SPEED_TOKENS, "messages": [{"role": "user", "content": SPEED}]}
    ask({**body, "max_tokens": 5}, port, left())
    runs = [ask(body, port, left()) for _ in range(SPEED_RUNS)]
    return {"tokens_s": _median([r["tokens_s"] for r in runs], 1), "first_s": _median([r["first"] for r in runs], 2),
            "memory_gb": memory_gb(config.TARGETS[config.PUBLIC_MODELS[model][0]].port)}


def evaluate(port: int = config.GATEWAY_PORT, tasks=TASKS, say=lambda text: None, extra: dict | None = None) -> dict:
    """Ask everything. extra: fields for every request, to try other settings."""
    with awake():
        return _evaluate(port, tasks, say, extra)


@contextlib.contextmanager
def awake():
    """The Mac does not fall asleep during the block."""
    try:
        proc = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL)
    except OSError:         # not worth giving up for
        proc = None
    try:
        yield
    finally:
        if proc:
            proc.kill()             # it has nothing to finish
            proc.wait()


def _evaluate(port: int, tasks, say, extra: dict | None) -> dict:
    begin = time.monotonic()            # stands still while the Mac sleeps
    deadline = begin + ALL_S

    def left() -> float:
        if (rest := deadline - time.monotonic()) <= 0:
            raise NotReady(tr("it takes longer than {n} minutes", n=ALL_S // 60))
        return min(ASK_S, rest)
    result = {"time": round(time.time()), "versions": {p: versions._package(versions.PIPX_VENVS / p / "bin/python", p) for p in ("mlx-lm", "mlx-vlm")},
              "models": {name: t.hf_id for name, t in config.TARGETS.items()}, "tasks": {}, "speed": {}}
    for n, task in enumerate(tasks, 1):
        if task.model in ("qwen-fast", "qwen-coder") and task.model not in result["speed"]:
            say(tr("measuring the speed of {model} …", model=task.model))
            result["speed"][task.model] = measure(task.model, port, left)
        reply = ask({**request(task), **(extra or {})}, port, left())
        ok = judge(task, reply)
        result["tasks"][task.id] = {"ok": ok, "print": task.fingerprint, "group": task.group, "seconds": round(reply["seconds"], 1),
                                    **({} if ok else {"answer": reply["text"][-3000:] or json.dumps(reply["calls"])})}
        say(f"{'✓' if ok else '✗'} {n:2}/{len(tasks)}  {tr(GROUPS[task.group]):14} {task.id:12} {reply['seconds']:5.1f} s")
    result["seconds"] = round(time.monotonic() - begin)
    return result


# ── Comparing ──────────────────────────────────────────────────
def compare(old: dict, new: dict) -> tuple[list[str], list[str]]:
    """(what got clearly worse, what else is different)"""
    both = [i for i, t in new["tasks"].items() if old["tasks"].get(i, {}).get("print") == t["print"]]
    lost = [i for i in both if old["tasks"][i]["ok"] and not new["tasks"][i]["ok"]]
    won = [i for i in both if new["tasks"][i]["ok"] and not old["tasks"][i]["ok"]]
    worse, other = [], []
    if not both:
        worse.append(tr("nothing can be compared: all tasks are other ones"))
    elif len(both) < len(new["tasks"]):
        other.append(tr("compared: {n} of {all} tasks, the others were changed", n=len(both), all=len(new["tasks"])))
    if lost or won:
        text = tr("no longer solved: {lost} · newly solved: {won}", lost=", ".join(lost) or "–", won=", ".join(won) or "–")
        (worse if len(lost) - len(won) >= LOST else other).append(text)
    for model, now in new["speed"].items():
        before = old["speed"].get(model) or {}
        for key, label, unit, bad in (("tokens_s", tr("speed"), tr("tokens/s"), lambda a, b: b < a * (1 - SLOWER)),
                                      ("memory_gb", tr("memory"), "GB", lambda a, b: b > a * (1 + BIGGER))):
            a, b = before.get(key), now.get(key)
            if a and b and bad(a, b):
                worse.append(f"{model}: {label} {a} → {b} {unit}")
    return worse, other


def load(path: Path) -> dict | None:
    with contextlib.suppress(OSError, ValueError):
        data = json.loads(path.read_text())
        with contextlib.suppress(KeyError, TypeError, AttributeError):       # of an older version or cut by hand
            data["seconds"] + data["time"], data["versions"].get("mlx-lm"), set(data["models"].values()), summary(data), compare(data, data)
            return data
    return None


def saved() -> list[dict]:
    """All results that can be read, the oldest first."""
    return [r for r in map(load, sorted(STORE.glob("*.json"))) if r]


def save(result: dict) -> None:
    STORE.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = STORE / f"{time.strftime('%Y-%m-%d_%H%M%S', time.localtime(result['time']))}.json"
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2))
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    for old in sorted(STORE.glob("*.json"))[:-KEEP]:
        old.unlink()


def summary(result: dict) -> str:
    groups: dict[str, list[bool]] = {}
    for t in result["tasks"].values():
        groups.setdefault(t["group"], []).append(t["ok"])
    parts = [f"{tr(GROUPS[name])} {sum(oks)}/{len(oks)}" for name, oks in groups.items()]
    speed = [f"{m.removeprefix('qwen-')} {s['tokens_s'] or '?'} {tr('tokens/s')}" + (f", {s['memory_gb']} GB" if s.get("memory_gb") else "")
             for m, s in result["speed"].items()]
    return " · ".join(parts + speed)


def show(result: dict, old: dict | None) -> None:
    print("\n" + tr("Evaluation of {when} (mlx-lm {version}, {seconds} s)", when=moment(result["time"]), version=result["versions"].get("mlx-lm") or "?",
                    seconds=result["seconds"]))
    print("  " + summary(result))
    if failed := [i for i, t in result["tasks"].items() if not t["ok"]]:
        print("  " + tr("not solved: {names}", names=", ".join(failed)))
    if not old:
        print("  " + tr("nothing to compare with yet"))
        return
    print("\n" + tr("Compared with {when} (mlx-lm {version})", when=moment(old["time"]), version=old["versions"].get("mlx-lm") or "?"))
    worse, other = compare(old, result)
    if old["models"] != result["models"]:
        print("  " + tr("other models: {models}", models=", ".join(sorted(set(result["models"].values())))))
    for line in worse:
        print("  ⚠️  " + line)
    for line in other:
        print("  ℹ️  " + line)
    if not worse:
        print("  ✓ " + tr("no clear difference"))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai eval", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--last", action="store_true", help=tr("show the last results again"))
    return p


def main(argv=None) -> int:
    a = build_parser().parse_args(argv)
    before = saved()
    if a.last:
        if not before:
            print(tr("No results yet: ai eval"))
            return 1
        show(before[-1], before[-2] if len(before) > 1 else None)
        return 0
    try:
        result = evaluate(say=lambda text: print(text, flush=True))
    except NotReady as e:
        print(tr("Not evaluated: {error}. Is the stack running (ai start)?", error=e), file=sys.stderr)
        return 2
    save(result)
    show(result, before[-1] if before else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())

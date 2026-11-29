#!/usr/bin/env python3
"""Terminal chat with automatic routing between two local models.

  daily → Qwen3.8-27B          (:8081)  general questions, reasoning, writing
  coder → Qwen3-Coder-30B-A3B  (:8082)  code, errors, scripts, configs

Routing is a fast keyword/pattern check (no extra model call). Follow-ups stay
with the model that answered last unless the new message clearly belongs elsewhere.
Both models share one conversation history.

Commands:
  /code <msg>   send this message to the coder     /chat <msg>   send to the daily model
  /mode auto|code|chat   fix the route (default auto)
  /think        toggle showing the daily model's reasoning
  /reset        clear history          /exit or Ctrl-D   quit
"""
import argparse, json, re, sys, urllib.request

try:
    import readline  # noqa: F401  (arrow keys / history in input())
except ImportError:
    pass

DIM, RESET, BOLD, CYAN, GREEN, YELLOW = "\033[2m", "\033[0m", "\033[1m", "\033[36m", "\033[32m", "\033[33m"

MODELS = {
    "daily": {"port": 8081, "color": CYAN, "reasoning": True, "params": {"temperature": 0.6, "top_p": 0.95}},
    "coder": {"port": 8082, "color": GREEN, "reasoning": False, "params": {"temperature": 0.7, "top_p": 0.8}},
}

# ── Router ────────────────────────────────────────────────────
STRONG_CODE = [
    r"```", r"Traceback \(most recent call last\)", r"\bat [\w.$]+\(.*:\d+\)",  # code fence, stack traces
    r"^\s*(def|class|import|from \S+ import|function|const|let|var|public|private|func|fn|package)\b",
    r"^\s*(\$|#)\s*(kubectl|docker|helm|git|npm|pip|brew|curl|python3?|go|cargo)\b",
    r"[\w/.-]+\.(py|js|ts|tsx|jsx|go|rs|java|kt|swift|c|cpp|h|sh|zsh|rb|php|sql|ya?ml|json|toml|tf|dockerfile)\b",
    r"\b\w+Error\b|\bexception\b|\bsegfault\b|\bstack ?trace\b|\bexit code \d+",
    r"[{};]\s*$", r"\bhello[ ,-]?world\b",
]
# languages / tools: one mention is enough to count as coding (score 2)
TECH_WORDS = set(
    "python javascript typescript golang rust java swift kotlin c++ c# php ruby html css react vue node "
    "sql regex bash zsh shell dockerfile docker kubectl helm terraform yaml json git npm pip "
    "code coding coden programm program programmieren".split()
)
# general coding vocabulary (score 1 each)
CODE_WORDS = set(
    "function method class bug debug refactor script compile compiler implement unit test tests "
    "api endpoint query database schema kubernetes commit merge rebase pipeline ci/cd variable loop "
    "array dict async await deploy manifest cron algorithm div".split()
)
# Turkish / German stems, matched as word prefixes (kodda, hatası, Fehlermeldung …)
CODE_STEMS = ("kod", "fonksiyon", "hata", "betik", "skript", "funktion", "fehler", "programmier")
CODE_VERBS = r"\b(write|fix|refactor|optimi[sz]e|convert|implement|debug|review|explain this) (a |the |my |this )?(code|function|script|query|class|regex|test|bug|error|program)"


def route(text: str, last: str | None) -> str:
    score = sum(2 for p in STRONG_CODE if re.search(p, text, re.I | re.M))
    words = re.findall(r"[\w+/#.-]+", text.lower())
    score += sum(2 if w in TECH_WORDS else 1 if w in CODE_WORDS or w.startswith(CODE_STEMS) else 0 for w in words)
    if re.search(CODE_VERBS, text, re.I):
        score += 2
    if score >= 2:
        return "coder"
    # short follow-up ("now add tests", "make it shorter") stays with the previous model
    if last and len(words) <= 6:
        return last
    return "daily"


# ── Server calls ──────────────────────────────────────────────
def get_model_id(port):
    with urllib.request.urlopen(f"http://localhost:{port}/v1/models", timeout=3) as r:
        return json.load(r)["data"][0]["id"]


def stream(port, model_id, messages, params, show_think, reasoning):
    req = urllib.request.Request(
        f"http://localhost:{port}/v1/chat/completions",
        data=json.dumps({"model": model_id, "messages": messages, "stream": True, **params}).encode(),
        headers={"Content-Type": "application/json"},
    )
    TAG = "</think>"
    full, pending, thinking = "", "", reasoning  # non-reasoning models stream straight through

    def think_out(text):
        if text and show_think:
            sys.stdout.write(DIM + text.replace("<think>", "") + RESET)

    with urllib.request.urlopen(req) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            delta = json.loads(data)["choices"][0]["delta"].get("content") or ""
            full += delta
            if not thinking:
                sys.stdout.write(delta)
            else:
                # Qwen-style reasoning: everything before </think> is dim (or hidden)
                pending += delta
                if TAG in pending:
                    before, after = pending.split(TAG, 1)
                    think_out(before)
                    if show_think:
                        sys.stdout.write("\n\n")
                    sys.stdout.write(after.lstrip())
                    thinking, pending = False, ""
                else:
                    keep = len(TAG) - 1
                    think_out(pending[:-keep])
                    pending = pending[-keep:]
            sys.stdout.flush()
    if thinking:  # model never emitted </think>: it was all answer
        if show_think:
            think_out(pending)
            sys.stdout.write("\n")
        else:
            sys.stdout.write(full)
    print()
    return full.split(TAG)[-1].strip()


# ── Main loop ─────────────────────────────────────────────────
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--show-think", action="store_true", help="show the daily model's reasoning")
    p.add_argument("--system", default=None)
    a = p.parse_args()

    online = {}
    for name, m in MODELS.items():
        try:
            online[name] = get_model_id(m["port"])
        except Exception:
            pass
    if not online:
        sys.exit("No model server running — start them with: ai-qwen-mlx")

    sys_msg = [{"role": "system", "content": a.system}] if a.system else []
    messages, mode, last, show_think = list(sys_msg), "auto", None, a.show_think

    print(f"{BOLD}ai-chat{RESET}  (auto-routing)")
    for name, m in MODELS.items():
        status = online.get(name, f"{YELLOW}offline{RESET}")
        print(f"  {m['color']}{name:5}{RESET} :{m['port']}  {status}")
    print(f"{DIM}/code, /chat, /mode auto|code|chat, /think, /reset, /exit{RESET}\n")

    while True:
        try:
            user = input(f"{BOLD}> {RESET}").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not user:
            continue
        if user in ("/exit", "/quit"):
            break
        if user == "/reset":
            messages, last = list(sys_msg), None
            print("(history cleared)\n")
            continue
        if user == "/think":
            show_think = not show_think
            print(f"(reasoning {'shown' if show_think else 'hidden'})\n")
            continue
        if user.startswith("/mode"):
            arg = user.split()[1] if len(user.split()) > 1 else ""
            if arg in ("auto", "code", "chat"):
                mode = arg
            print(f"(mode: {mode})\n")
            continue

        forced = None
        if user.startswith("/code "):
            forced, user = "coder", user[6:]
        elif user.startswith("/chat "):
            forced, user = "daily", user[6:]
        target = forced or {"code": "coder", "chat": "daily"}.get(mode) or route(user, last)
        if target not in online:  # fall back to whatever is running
            other = next(iter(online))
            print(f"{YELLOW}({target} offline → {other}){RESET}")
            target = other

        m = MODELS[target]
        print(f"{m['color']}[{target}]{RESET} ", end="", flush=True)
        messages.append({"role": "user", "content": user})
        try:
            answer = stream(m["port"], online[target], messages, m["params"], show_think, m["reasoning"])
        except KeyboardInterrupt:
            print("\n(interrupted)")
            messages.pop()
            continue
        except Exception as e:
            print(f"\n{YELLOW}error from {target}: {e}{RESET}")
            messages.pop()
            continue
        messages.append({"role": "assistant", "content": answer})
        last = target
        print()


if __name__ == "__main__":
    main()

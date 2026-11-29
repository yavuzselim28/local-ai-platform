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
    # feste Modell-IDs: mlx_lm.server listet alle Modelle im Cache und würde ein fremdes zusätzlich laden
    "daily": {"port": 8081, "model": "mlx-community/Qwen3.8-27B-4bit", "color": CYAN,
              "params": {"temperature": 0.6, "top_p": 0.95}},
    "coder": {"port": 8082, "model": "mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit", "color": GREEN,
              "params": {"temperature": 0.7, "top_p": 0.8}},
}

# ── Router (Regeln in qwen_routing.py, geteilt mit dem qwen-auto Router) ──
from qwen_routing import route  # noqa: E402


# ── Server calls ──────────────────────────────────────────────
def is_up(port):
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/v1/models", timeout=3):
            return True
    except OSError:
        return False


def stream(port, model_id, messages, params, show_think):
    """Streamt eine Antwort. mlx_lm.server liefert Reasoning separat im Feld `reasoning`
    (grau bei --show-think//think, sonst ausgeblendet), die Antwort in `content`."""
    req = urllib.request.Request(
        f"http://localhost:{port}/v1/chat/completions",
        data=json.dumps({"model": model_id, "messages": messages, "stream": True, **params}).encode(),
        headers={"Content-Type": "application/json"},
    )
    answer, in_reasoning = "", False
    with urllib.request.urlopen(req) as r:
        for raw in r:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            obj = json.loads(data)
            if not obj.get("choices"):
                continue
            delta = obj["choices"][0].get("delta", {})
            reasoning = delta.get("reasoning") or delta.get("reasoning_content") or ""
            content = delta.get("content") or ""
            if reasoning and show_think:
                sys.stdout.write(DIM + reasoning + RESET)
                in_reasoning = True
            if content:
                if in_reasoning:
                    sys.stdout.write("\n\n")
                    in_reasoning = False
                if not answer:
                    content = content.lstrip()
                answer += content
                sys.stdout.write(content)
            sys.stdout.flush()
    print()
    return answer.strip()


# ── Main loop ─────────────────────────────────────────────────
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--show-think", action="store_true", help="show the daily model's reasoning")
    p.add_argument("--system", default=None)
    a = p.parse_args()

    online = {}
    for name, m in MODELS.items():
        try:
            if is_up(m["port"]):
                online[name] = m["model"]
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
            answer = stream(m["port"], online[target], messages, m["params"], show_think)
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

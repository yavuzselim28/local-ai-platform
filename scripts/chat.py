#!/usr/bin/env python3
"""Terminal chat with automatic routing between two local models.

  daily → Qwen3.8-27B          general questions, reasoning, writing
  coder → Qwen3-Coder-30B-A3B  code, errors, scripts, configs (started on demand by the gateway)

All requests go through the gateway (:8083) with fixed model ids (qwen-daily / qwen-coder), so the coder
is loaded on demand and the loop guard applies.

Routing is a fast keyword/pattern check (no extra model call). Follow-ups stay
with the model that answered last unless the new message clearly belongs elsewhere.
Both models share one conversation history.

Commands:
  /code <msg>   send this message to the coder     /chat <msg>   send to the daily model
  /mode auto|code|chat   fix the route (default auto)
  /think        toggle showing the daily model's reasoning
  /reset        clear history          /exit or Ctrl-D   quit
"""
import argparse, json, sys, urllib.request

try:
    import readline  # noqa: F401  (arrow keys / history in input())
except ImportError:
    pass

DIM, RESET, BOLD, CYAN, GREEN, YELLOW = "\033[2m", "\033[0m", "\033[1m", "\033[36m", "\033[32m", "\033[33m"

from gateway import config  # noqa: E402
from gateway.config import GATEWAY_URL as GATEWAY  # noqa: E402
from i18n import tr  # noqa: E402
MODELS = {  # sampling is set by the gateway (vendor recommendations + loop protection)
    "daily": {"model": "qwen-daily", "color": CYAN},
    "coder": {"model": "qwen-coder", "color": GREEN},
}

# ── Routing rules (gateway/routing.py, shared with the gateway) ──
from gateway.routing import route  # noqa: E402


# ── Server calls ──────────────────────────────────────────────
def gateway_health():
    try:
        with urllib.request.urlopen(f"{GATEWAY}/health", timeout=3) as r:
            return json.load(r)
    except (OSError, ValueError):
        return None


def stream(model_id, messages, show_think):
    """Streams an answer. mlx_lm.server delivers reasoning separately in the `reasoning` field
    (grey with --show-think//think, hidden otherwise), the answer in `content`."""
    req = urllib.request.Request(
        f"{GATEWAY}/v1/chat/completions",
        data=json.dumps({"model": model_id, "messages": messages, "stream": True}).encode(),
        headers={"Content-Type": "application/json", **config.auth_headers()},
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
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ai chat", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--show-think", action="store_true", help="show the daily model's reasoning")
    p.add_argument("--system", default=None, help="own system prompt")
    return p


def main():
    a = build_parser().parse_args()

    health = gateway_health()
    if not health:
        sys.exit(tr("Gateway (:8083) is not running — start it with: ai start (or ai models mlx)"))
    online = {name: m["model"] for name, m in MODELS.items()}

    sys_msg = [{"role": "system", "content": a.system}] if a.system else []
    messages, mode, last, show_think = list(sys_msg), "auto", None, a.show_think

    print(f"{BOLD}ai chat{RESET}  (auto-routing)")
    status = {"daily": tr("ready") if health.get("daily") else f"{YELLOW}offline{RESET}",
              "coder": health.get("coder_state") or (tr("ready") if health.get("coder") else tr("starts on demand"))}
    for name, m in MODELS.items():
        print(f"  {m['color']}{name:5}{RESET} {status[name]}")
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
            if target == "coder" and not (gateway_health() or {}).get("coder"):
                print(tr("{dim}(loading the coder — the first answer takes a bit longer …){reset} ", dim=DIM, reset=RESET), end="", flush=True)
            answer = stream(online[target], messages, show_think)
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

#!/usr/bin/env python3
"""ai — one command for the whole local AI platform (like gh, az, aws).

  ai                            overview: commands, grouped by task, with their subcommands
  ai COMMAND [SUBCOMMAND …]     runs it (the arguments go to the tool unchanged)
  ai help COMMAND [SUBCOMMAND]
  ai config lang en|de          language of the help (also AI_LANG=de for one call)
  ai completion zsh             tab completion (scripts/completion/ai.zsh, sourced by ~/.zshrc)

The REGISTRY below is the single source for the overview, the help and the tab completion. The tests
(scripts/test_ai_cli.py) check it against the tools' real argument parsers, dotfiles/.zshrc and the
translation catalog, so it cannot drift. Completion asks "ai __complete WORDS…" (dynamic, like cobra-based
CLIs): never stale. Old names (ops, ai-memory, ai-start, …) stay as aliases in ~/.zshrc and lead here.
Texts are English, marked N_() and translated when shown (scripts/i18n.py, scripts/locale/de.json).
"""
from __future__ import annotations

import difflib
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))
from i18n import LANGS, N_, _, config_file, lang, set_lang  # noqa: E402
from settings import CHANNELS, set_updates, updates  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SECRETS_DIR = REPO / "secrets"
PY = sys.executable or "python3"
BOLD, DIM, RESET, CYAN = "\033[1m", "\033[2m", "\033[0m", "\033[36m"

Option = tuple[str, str]          # ("--dry-run", "what it does")
Example = tuple[str, str]         # ("ai ops rotate", "what it does")


@dataclass(frozen=True)
class Sub:
    name: str
    summary: str
    options: tuple[Option, ...] = ()
    args: str = ""                                    # shown in the help, e.g. "ID …"
    details: str = ""
    run: tuple[str, ...] | Callable[[list[str]], int] | None = None   # own target instead of "command + name"


@dataclass(frozen=True)
class Command:
    name: str
    group: str
    summary: str
    run: tuple[str, ...] | None = None                 # target; subcommands and options are passed through
    subs: tuple[Sub, ...] = ()
    options: tuple[Option, ...] = ()
    examples: tuple[Example, ...] = ()
    details: str = ""
    sub_required: bool = False                         # no own behaviour without a subcommand

    def sub(self, name: str) -> Sub | None:
        return next((s for s in self.subs if s.name == name), None)


def _py(path: str) -> tuple[str, ...]:
    return (PY, str(REPO / path))


def _sh(path: str) -> tuple[str, ...]:
    return (str(REPO / path),)


# ── Secrets (small wrappers around sops: always from the repo, so .sops.yaml applies) ──
def secret_names() -> list[str]:
    return sorted(p.name.removesuffix(".enc.yaml") for p in SECRETS_DIR.glob("*.enc.yaml"))


def _secret_file(args: list[str]) -> str | None:
    name = args[0] if args else "gateway-key"
    if name not in secret_names():
        print(_("ai secrets: unknown secret “{name}” — available: {names}").format(
            name=name, names=", ".join(secret_names())), file=sys.stderr)
        return None
    return f"secrets/{name}.enc.yaml"


def _sops(*argv: str) -> int:
    return subprocess.run(["sops", *argv], cwd=REPO).returncode


def secrets_list(_args: list[str]) -> int:
    for n in secret_names():
        print(n)
    return 0


def secrets_show(args: list[str]) -> int:
    f = _secret_file(args)
    return _sops("-d", f) if f else 1


def secrets_edit(args: list[str]) -> int:
    f = _secret_file(args)
    return _sops(f) if f else 1


def secrets_updatekeys(_args: list[str]) -> int:
    rc = 0
    for n in secret_names():
        rc |= _sops("updatekeys", "-y", f"secrets/{n}.enc.yaml")
    return rc


# ── Settings ────────────────────────────────────────────────────
def config_lang(args: list[str]) -> int:
    if not args:
        source = ("AI_LANG" if os.environ.get("AI_LANG", "")[:2].lower() in LANGS
                  else str(config_file()) if config_file().exists() else _("default"))
        print(_("language: {lang} (from {source})").format(lang=lang(), source=source))
        return 0
    if args[0] not in LANGS:
        print(_("ai config lang: supported are {langs}").format(langs=", ".join(LANGS)), file=sys.stderr)
        return 2
    set_lang(args[0])
    print(_("language set to {lang} — saved in {file}").format(lang=args[0], file=config_file()))
    return 0


def config_updates(args: list[str]) -> int:
    if not args:
        print(_("updates: {channel}").format(channel=updates()))
        return 0
    if args[0] not in CHANNELS:
        print(_("ai config updates: supported are {channels}").format(channels=", ".join(CHANNELS)), file=sys.stderr)
        return 2
    set_updates(args[0])
    print(_("updates set to {channel} — saved in {file}").format(channel=args[0], file=config_file()))
    return 0


# ── Registry ────────────────────────────────────────────────────
def _ops_subs() -> tuple[Sub, ...]:
    """ops subcommands from ops/cli_spec.py — shared with ops.py itself, so they can never differ."""
    sys.path.insert(0, str(REPO / "ops"))
    from cli_spec import COMMANDS
    return tuple(Sub(name, summary, tuple(options), details=details)
                 for name, (summary, details, options) in COMMANDS.items())


START, MEMORY, OPS, SECRETS, ADVANCED, SETTINGS = (N_("Start and use"), N_("Memory and stats"), N_("Operations"),
                                                   N_("Secrets"), N_("Advanced"), N_("Settings"))
MEETING_TOPIC = (("--topic", N_("topic number (required if several are open)")),)
REGISTRY: tuple[Command, ...] = (
    Command("start", START, N_("start everything: Docker/K8s, Open WebUI, models, memory"), _sh("scripts/ai-start.sh"),
            examples=(("ai start", N_("then Open WebUI: http://localhost:3000 · Ctrl-C stops the models")),)),
    Command("dashboard", START, N_("open Agent Arcade to watch local agents and models"), _py("scripts/arcade.py"),
            options=(("--no-open", N_("skip opening the browser")),),
            examples=(("ai dashboard", N_("Ctrl-C stops the dashboard server")),)),
    Command("meeting", START, N_("shared local meeting room for this repository"), _py("scripts/meeting.py"),
            subs=(Sub("start", N_("open a local topic without model calls"), args=N_("[TOPIC]")),
                  Sub("status", N_("show the latest meeting")),
                  Sub("history", N_("read a meeting by number"), args=N_("[NUMBER]")),
                  Sub("send", N_("post a local message"), MEETING_TOPIC, N_("[MESSAGE]")),
                  Sub("decide", N_("record a decision without granting release approval"), MEETING_TOPIC, N_("[MESSAGE]")),
                  Sub("stop", N_("close a topic and prevent further replies"), MEETING_TOPIC),
                  Sub("claude", N_("start Claude Code with the room tools")),
                  Sub("codex", N_("start Codex with the room tools"))),
            examples=(("ai meeting start", N_("open a local topic without model calls")),)),
    Command("chat", START, N_("terminal chat with automatic routing (second tab)"), _py("scripts/chat.py"),
            options=(("--show-think", N_("show the model's reasoning")), ("--system", N_("own system prompt"))),
            examples=(("ai chat", N_("in the chat: /code … /chat … /mode auto|code|chat /think /reset /exit")),)),
    Command("remote", START, N_("Open WebUI on the phone (Tailscale, own devices only)"), _py("scripts/ai_remote.py"),
            subs=(Sub("status", N_("state, address for the phone, security check")),
                  Sub("on", N_("turn sharing on")), Sub("off", N_("turn sharing off")))),
    Command("memory", MEMORY, N_("view and clean up the AI's memory"), _py("scripts/memory_cli.py"),
            subs=(Sub("list", N_("list memories (newest first)"), (("--all", N_("all instead of the last 20")),)),
                  Sub("search", N_("search by content"), (("--limit", N_("at most N hits (default 10)")),), N_("QUERY")),
                  Sub("show", N_("show one memory in full"), args=N_("ID …"),
                      details=N_("ID = last 8 characters from the list")),
                  Sub("delete", N_("delete specific memories"), (("--yes", N_("without asking")),), N_("ID …")),
                  Sub("forget", N_("search a topic, delete a selection"), args=N_("TOPIC")),
                  Sub("clear", N_("delete everything (backup first)")),
                  Sub("purge", N_("remove leftovers of deleted memories from disk for good"))),
            examples=(("ai memory", N_("overview + newest memories")),
                      ("ai memory search \"vacation\"", N_("search by content")),
                      ("ai memory forget \"topic\"", N_("search a topic, pick by number and delete")))),
    Command("stats", MEMORY, N_("gateway statistics: time, routing, memory, coder, images"), _py("scripts/ai_stats.py"),
            options=(("--days", N_("period in days (default 7)")),),
            examples=(("ai stats --days 1", N_("only the last 24 hours")),)),
    Command("grafana", OPS, N_("open the monitoring (Prometheus and Grafana) in the browser"), _py("scripts/ai_grafana.py"),
            options=(("--no-open", N_("skip opening the browser")),),
            examples=(("ai grafana", N_("Ctrl-C ends the connection")),)),
    Command("eval", OPS, N_("do the models still answer as well and as fast? (30 fixed questions)"), _py("ops/agents/evaluation.py"),
            options=(("--last", N_("show the last results again")),),
            examples=(("ai eval", N_("before and after a new model or MLX version, takes some minutes")),)),
    Command("quality", OPS, N_("review committed changes and check release readiness"), _py("ops/agents/quality.py"),
            options=(("--local", N_("use local Qwen (default for changes)")),
                     ("--codex", N_("use Codex via ChatGPT")),
                     ("--claude", N_("use Claude Code with a subscription")),
                     ("--full", N_("review all tracked source files (default Codex)")),
                     ("--release", N_("run required checks for HEAD")),
                     ("--accept", N_("accept the critical findings for HEAD one by one, with a reason")),
                     ("--status", N_("show latest report and HEAD approval")),
                     ("--watch", N_("show live who is reviewing")),
                     ("--risks", N_("known risks: open, accepted, to look at again")),
                     ("--decide", N_("go through the open risks: accept with a reason or mark as fixed")),
                     ("--fixed", N_("mark risks from the list as fixed (NUMBER …)")))),
    Command("ops", OPS, N_("ops team: checks, patches, rotates secrets (daily at 9:30)"), _py("ops/ops.py"),
            subs=_ops_subs(),
            examples=(("ai ops", N_("schedules, last runs, latest report")),
                      ("ai ops report --changes", N_("what changed when and why")),
                      ("ai ops patch --dry-run", N_("show what the daily patch run would do")),
                      ("ai ops rotate", N_("replace the gateway key now (if you suspect a leak)")),
                      ("ai ops admin-key", N_("store a new Open WebUI admin key from the clipboard")))),
    Command("secrets", SECRETS, N_("view and edit encrypted secrets (SOPS + GnuPG)"),
            subs=(Sub("list", N_("available secrets"), run=secrets_list),
                  Sub("show", N_("show a secret decrypted (asks for your passphrase)"), args=N_("[NAME]"),
                      run=secrets_show, details=N_("Without NAME: gateway-key.")),
                  Sub("edit", N_("edit a secret in the editor, encrypted again on save"), args=N_("[NAME]"),
                      run=secrets_edit, details=N_("Without NAME: gateway-key. Better replace the gateway key with "
                                                   "ai ops rotate — it switches every place over.")),
                  Sub("updatekeys", N_("re-encrypt all after changing the recipients in .sops.yaml"),
                      run=secrets_updatekeys),
                  Sub("setup", N_("ArgoCD key into the cluster (after reinstalling Docker Desktop/ArgoCD)"),
                      run=_sh("scripts/sops-setup.sh"))),
            details=N_("Guide: README (Secrets) · rotation: docs/runbooks/secret-rotation.md"), sub_required=True),
    Command("test", ADVANCED, N_("gateway tests"), _py("scripts/test_gateway.py"),
            options=(("--live", N_("also against the running stack (~1–2 min)")),),
            examples=(("ai test", N_("fast tests without models (<1 s)")),)),
    Command("models", ADVANCED, N_("start only the models, without the cluster"),
            subs=(Sub("mlx", N_("models + gateway on MLX (default, as in ai start)"), run=_sh("scripts/ai-qwen.sh")),
                  Sub("vllm", N_("alternative: Qwen3.8 on vllm-swift (port 8000)"), run=_sh("scripts/ai-qwen-vllm.sh"))),
            sub_required=True),
    Command("update", ADVANCED, N_("update right now (otherwise the daily patch run does it)"),
            subs=(Sub("openwebui", N_("Open WebUI (commit + push → ArgoCD)"), run=_sh("scripts/update-openwebui.sh")),
                  Sub("all", N_("Brew + Open WebUI"), run=_sh("scripts/update-all.sh"))),
            sub_required=True),
    Command("chat-local", ADVANCED, N_("Open WebUI also at http://chat.local"), _sh("scripts/start.sh")),
    Command("config", SETTINGS, N_("settings"),
            subs=(Sub("lang", N_("language of the help: en (default) or de"), args="[en|de]", run=config_lang,
                      details=N_("Saved in ~/.config/ai/config.json. AI_LANG=de overrides it for one call.")),
                  Sub("updates", N_("versions the daily patch run installs: latest (default) or release"),
                      args="[latest|release]", run=config_updates,
                      details=N_("latest: newest upstream versions. release: only the newest release tag of this repo "
                                 "with the versions from its versions.json.\nAI_UPDATES=release overrides it for one "
                                 "call, e.g. AI_UPDATES=release ai ops patch --dry-run"))),
            examples=(("ai config lang de", N_("German help")), ("ai config lang", N_("show the current language"))),
            sub_required=True),
)
META = (("help", N_("help for a command: ai help COMMAND [SUBCOMMAND]")),
        ("completion", N_("print the tab completion: ai completion zsh")))
COMMANDS = {c.name: c for c in REGISTRY}

# old name → new call; dotfiles/.zshrc carries exactly these (checked by the tests)
ALIASES = {
    "ai-help": "ai help", "ai-start": "ai start", "ai-chat": "ai chat", "ai-remote": "ai remote",
    "ai-memory": "ai memory", "ai-stats": "ai stats", "ops": "ai ops", "ops-status": "ai ops status",
    "ai-report": "ai ops report", "agent-monitor": "ai ops status", "ai-monitor": "ai ops status",
    "sops-setup": "ai secrets setup", "ai-test": "ai test", "ai-qwen-mlx": "ai models mlx",
    "ai-qwen-vllm": "ai models vllm", "update-openwebui": "ai update openwebui", "update-all": "ai update all",
    "chat-local": "ai chat-local",
}


# ── Running ─────────────────────────────────────────────────────
def plan(argv: list[str]) -> tuple[str, list[str] | Callable[[list[str]], int] | None, list[str]]:
    """What "ai ARGV" does, without doing it: ("run", argv, []) | ("call", fn, args) | ("error", None, [msg])."""
    cmd = COMMANDS.get(argv[0])
    if cmd is None:
        return "error", None, [unknown("command", argv[0], [*COMMANDS, *(m for m, _t in META)], "ai")]
    rest = argv[1:]
    sub = cmd.sub(rest[0]) if rest else None
    if sub and sub.run is not None:
        if callable(sub.run):
            return "call", sub.run, rest[1:]
        return "run", [*sub.run, *rest[1:]], []
    if cmd.run is None:   # only subcommands with their own target
        if not rest or rest[0] in ("-h", "--help"):
            return "call", lambda _a: show(help_command(cmd)), []
        return "error", None, [unknown("subcommand", rest[0], [s.name for s in cmd.subs], f"ai {cmd.name}")]
    return "run", [*cmd.run, *rest], []


def unknown(what: str, given: str, choices: list[str], prog: str) -> str:
    close = difflib.get_close_matches(given, choices, n=1)
    text = (_("{prog}: unknown command: {given}") if what == "command"
            else _("{prog}: unknown subcommand: {given}")).format(prog=prog, given=given)
    if close:
        text += _(" — did you mean {match}?").format(match=close[0])
    return text + "\n" + _("Help: {help}").format(help="ai help" if prog == "ai" else f"ai help {prog.split()[-1]}")


def show(text: str) -> int:
    print(text)
    return 0


# ── Help ────────────────────────────────────────────────────────
def _c(color: bool) -> tuple[str, ...]:
    return (BOLD, DIM, RESET, CYAN) if color and sys.stdout.isatty() else ("",) * 4


def overview(color: bool = True) -> str:
    b, d, r, c = _c(color)
    width = max(len(x.name) for x in REGISTRY)
    out = [f"{b}ai{r} — " + _("local AI platform"),
           _("Usage: ai COMMAND [SUBCOMMAND] [OPTIONS] · help: {help} · {tab} completes").format(
               help=f"{c}ai help " + _("COMMAND") + r, tab=f"{c}Tab{r}")]
    group = None
    for x in REGISTRY:
        if x.group != group:
            group = x.group
            out += ["", f"{b}{_(group)}{r}"]
        out.append(f"  {c}{x.name:<{width}}{r}  {_(x.summary)}")
        if x.subs:
            out.append(f"  {'':<{width}}  {d}{' · '.join(s.name for s in x.subs)}{r}")
    return "\n".join(out)


def _usage(cmd: Command, sub: Sub | None = None) -> str:
    opts = " " + _("[OPTIONS]")
    if sub:
        return f"ai {cmd.name} {sub.name}" + (f" {_(sub.args)}" if sub.args else "") + (opts if sub.options else "")
    tail = (" " + _("SUBCOMMAND") if cmd.sub_required else " " + _("[SUBCOMMAND]") if cmd.subs else "")
    return f"ai {cmd.name}{tail}" + (opts if cmd.options or any(s.options for s in cmd.subs) else "")


def _old_names(cmd: Command, sub: Sub | None = None) -> list[str]:
    target = f"ai {cmd.name}" + (f" {sub.name}" if sub else "")
    return [old for old, new in ALIASES.items() if new == target]


def _table(rows: list[tuple[str, str]], c: str = "", r: str = "") -> list[str]:
    w = max(len(a) for a, _t in rows)
    return [f"  {c}{a:<{w}}{r}  {t}" for a, t in rows]


def help_command(cmd: Command, color: bool = True) -> str:
    b, d, r, c = _c(color)
    out = [f"{b}ai {cmd.name}{r} — {_(cmd.summary)}", _("Usage: {usage}").format(usage=_usage(cmd))]
    if cmd.details:
        out += ["", _(cmd.details)]
    if cmd.subs:
        out += ["", f"{b}{_('Subcommands')}{r}"]
        w = max(len(s.name) for s in cmd.subs)
        for s in cmd.subs:
            opts = f"  {d}{' '.join(f for f, _t in s.options)}{r}" if s.options else ""
            out.append(f"  {c}{s.name:<{w}}{r}  {_(s.summary)}{opts}")
    if cmd.options:
        out += ["", f"{b}{_('Options')}{r}"] + _table([(f, _(t)) for f, t in cmd.options])
    if cmd.examples:
        out += ["", f"{b}{_('Examples')}{r}"] + _table([(e, _(t)) for e, t in cmd.examples], c, r)
    old = _old_names(cmd) + [o for s in cmd.subs for o in _old_names(cmd, s)]
    if old:
        out += ["", d + _("Previous names: {names}").format(names=", ".join(old)) + r]
    if cmd.subs:
        out += [d + _("More on a subcommand: {call}").format(call=f"ai help {cmd.name} {cmd.subs[0].name}") + r]
    return "\n".join(out)


def help_sub(cmd: Command, sub: Sub, color: bool = True) -> str:
    b, d, r, c = _c(color)
    out = [f"{b}ai {cmd.name} {sub.name}{r} — {_(sub.summary)}", _("Usage: {usage}").format(usage=_usage(cmd, sub))]
    if sub.details:
        out += ["", _(sub.details)]
    if sub.options:
        out += ["", f"{b}{_('Options')}{r}"] + _table([(f, _(t)) for f, t in sub.options])
    examples = [(e, _(t)) for e, t in cmd.examples if e.split()[:3] == ["ai", cmd.name, sub.name]]
    if examples:
        out += ["", f"{b}{_('Examples')}{r}"] + _table(examples, c, r)
    old = _old_names(cmd, sub)
    if old:
        out += ["", d + _("Previous names: {names}").format(names=", ".join(old)) + r]
    return "\n".join(out)


def cmd_help(args: list[str]) -> int:
    if not args:
        return show(overview())
    cmd = COMMANDS.get(args[0])
    if cmd is None:
        if args[0] in dict(META):
            return show(_(dict(META)[args[0]]))
        print(unknown("command", args[0], list(COMMANDS), "ai"), file=sys.stderr)
        return 1
    if len(args) == 1:
        return show(help_command(cmd))
    sub = cmd.sub(args[1])
    if sub is None:
        print(unknown("subcommand", args[1], [s.name for s in cmd.subs], f"ai {cmd.name}"), file=sys.stderr)
        return 1
    return show(help_sub(cmd, sub))


# ── Tab completion ──────────────────────────────────────────────
ZSH = """\
# Tab completion for ai — generated by: ai completion zsh (scripts/ai.py). Do not edit by hand.
# Asks "ai __complete …" on every TAB, so nothing goes stale (descriptions follow ai config lang).
# Old names (ops, ai-memory, …) are aliases onto "ai …"; zsh expands them before completing.
_ai() {
  local -a items
  items=("${(@f)$(command ai __complete "${(@)words[2,CURRENT]}" 2>/dev/null)}")
  (( ${#items[@]} )) && [[ -n ${items[1]} ]] && _describe -t ai-commands 'ai' items
}
(( ${+functions[compdef]} )) || { autoload -Uz compinit && compinit; }   # sourced before compinit? start it
compdef _ai ai
"""
COMPLETION_FILE = REPO / "scripts/completion/ai.zsh"


def shell_lines() -> str:
    """The old names as aliases onto "ai …", then the completion (must come after compinit)."""
    path = f"~/{COMPLETION_FILE.relative_to(Path.home())}" if COMPLETION_FILE.is_relative_to(Path.home()) \
        else str(COMPLETION_FILE)
    return "\n".join([f'alias {old}="{new}"' for old, new in ALIASES.items()]
                     + [f"[ -f {path} ] && source {path}   # tab completion for ai"])


def _esc(word: str) -> str:
    return word.replace(":", r"\:")


def complete(words: list[str]) -> list[str]:
    """Candidates "word:description" for the last word, given the ones before it (current word may be "")."""
    ctx = words[:-1]
    if not ctx:
        return [f"{c.name}:{_(c.summary)}" for c in REGISTRY] + [f"{m}:{_(t)}" for m, t in META]
    if ctx[0] == "help":
        if len(ctx) == 1:
            return [f"{c.name}:{_(c.summary)}" for c in REGISTRY]
        cmd = COMMANDS.get(ctx[1])
        return [f"{s.name}:{_(s.summary)}" for s in cmd.subs] if cmd and len(ctx) == 2 else []
    if ctx[0] == "completion":
        return ["zsh:" + _("script for zsh")] if len(ctx) == 1 else []
    cmd = COMMANDS.get(ctx[0])
    if cmd is None:
        return []
    if len(ctx) == 1:
        return [f"{s.name}:{_(s.summary)}" for s in cmd.subs] + [f"{_esc(f)}:{_(t)}" for f, t in cmd.options]
    sub = cmd.sub(ctx[1])
    if sub is None:
        return [f"{_esc(f)}:{_(t)}" for f, t in cmd.options]
    used = set(ctx[2:])
    out = [f"{_esc(f)}:{_(t)}" for f, t in sub.options if f not in used]
    if cmd.name == "secrets" and sub.name in ("show", "edit") and len(ctx) == 2:
        out += [f"{n}:" + _("secret") for n in secret_names()]
    if cmd.name == "config" and sub.name == "lang" and len(ctx) == 2:
        out += ["en:English", "de:Deutsch"]
    if cmd.name == "config" and sub.name == "updates" and len(ctx) == 2:
        out += list(CHANNELS)
    return out


# ── Entry ───────────────────────────────────────────────────────
def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        return show(overview())
    if argv[0] == "help":
        return cmd_help(argv[1:])
    if argv[0] == "completion":
        if argv[1:] == ["zsh"]:
            print(ZSH, end="")
            return 0
        print(_("ai completion: supported is zsh — ai completion zsh"), file=sys.stderr)
        return 1
    if argv[0] == "__aliases":   # shell lines for ~/.zshrc (setup-mac.sh; dotfiles/.zshrc carries the same)
        print(shell_lines())
        return 0
    if argv[0] == "__complete":
        print("\n".join(complete(argv[1:] or [""])))
        return 0
    kind, target, extra = plan(argv)
    if kind == "error":
        print(extra[0], file=sys.stderr)
        return 2
    if kind == "call":
        return target(extra)
    os.execv(target[0], target)   # hand over: Ctrl-C, the terminal and the exit code belong to the tool
    return 0                      # not reached


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

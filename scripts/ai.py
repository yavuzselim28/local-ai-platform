#!/usr/bin/env python3
"""ai — one command for the whole local AI platform (like gh, az, aws).

  ai                         overview: commands, grouped by task, with their subcommands
  ai BEFEHL [UNTERBEFEHL …]  runs it (the arguments go to the tool unchanged)
  ai help BEFEHL [UNTERBEFEHL]
  ai completion zsh          tab completion (scripts/completion/ai.zsh, sourced by ~/.zshrc)

The REGISTRY below is the single source for the overview, the help and the tab completion. The tests
(scripts/test_ai_cli.py) check it against the tools' real argument parsers and against dotfiles/.zshrc,
so it cannot drift. Completion asks "ai __complete WORDS…" (dynamic, like cobra-based CLIs): never stale.
Old names (ops, ai-memory, ai-start, …) stay as aliases in ~/.zshrc and lead here.
"""
from __future__ import annotations

import difflib
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

REPO = Path(__file__).resolve().parent.parent
SECRETS_DIR = REPO / "secrets"
PY = sys.executable or "python3"
BOLD, DIM, RESET, CYAN, YELLOW = "\033[1m", "\033[2m", "\033[0m", "\033[36m", "\033[33m"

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
    aliases: tuple[str, ...] = ()                      # old names in ~/.zshrc, as "name=ai …" pairs' left side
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
        print(f"ai secrets: unbekanntes Secret „{name}“ — vorhanden: {', '.join(secret_names())}", file=sys.stderr)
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


# ── Registry ────────────────────────────────────────────────────
def _ops_subs() -> tuple[Sub, ...]:
    """ops subcommands from ops/cli_spec.py — shared with ops.py itself, so they can never differ."""
    sys.path.insert(0, str(REPO / "ops"))
    from cli_spec import COMMANDS
    return tuple(Sub(name, summary, tuple(options), details=details)
                 for name, (summary, details, options) in COMMANDS.items())


START, MEMORY, OPS, SECRETS, ADVANCED = ("Starten und nutzen", "Gedächtnis und Auswertung", "Betrieb",
                                         "Secrets", "Für Fortgeschrittene")
REGISTRY: tuple[Command, ...] = (
    Command("start", START, "alles starten: Docker/K8s, Open WebUI, Modelle, Gedächtnis", _sh("scripts/ai-start.sh"),
            examples=(("ai start", "danach Open WebUI: http://localhost:3000 · Strg-C stoppt die Modelle"),),
            aliases=("ai-start",)),
    Command("chat", START, "Terminal-Chat mit Auto-Routing (zweiter Tab)", _py("scripts/chat.py"),
            options=(("--show-think", "Denkweg des Modells anzeigen"), ("--system", "eigene Systemanweisung")),
            examples=(("ai chat", "im Chat: /code … /chat … /mode auto|code|chat /think /reset /exit"),),
            aliases=("ai-chat",)),
    Command("remote", START, "Open WebUI vom Handy (Tailscale, nur eigene Geräte)", _py("scripts/ai_remote.py"),
            subs=(Sub("status", "Zustand, Adresse fürs Handy, Sicherheitsprüfung"),
                  Sub("on", "Freigabe einschalten"), Sub("off", "Freigabe ausschalten")),
            aliases=("ai-remote",)),
    Command("memory", MEMORY, "Gedächtnis der AI ansehen und aufräumen", _py("scripts/memory_cli.py"),
            subs=(Sub("list", "Erinnerungen auflisten (neueste zuerst)", (("--all", "alle statt der letzten 20"),)),
                  Sub("search", "nach Inhalt suchen", (("--limit", "höchstens N Treffer (Standard 10)"),), "FRAGE"),
                  Sub("show", "eine Erinnerung ganz anzeigen", args="ID …",
                      details="ID = letzte 8 Zeichen aus der Liste"),
                  Sub("delete", "gezielt löschen", (("--yes", "ohne Rückfrage"),), "ID …"),
                  Sub("forget", "zu einem Thema suchen, Auswahl löschen", args="THEMA"),
                  Sub("clear", "alles löschen (vorher Backup)"),
                  Sub("purge", "Reste gelöschter Erinnerungen endgültig von der Platte")),
            examples=(("ai memory", "Überblick + neueste Erinnerungen"),
                      ("ai memory search \"Urlaub\"", "nach Inhalt suchen"),
                      ("ai memory forget \"Thema\"", "zu einem Thema suchen, per Nummer auswählen und löschen")),
            aliases=("ai-memory",)),
    Command("stats", MEMORY, "Gateway-Statistik: Dauer, Routing, Gedächtnis, Coder, Bilder", _py("scripts/ai_stats.py"),
            options=(("--days", "Zeitraum in Tagen (Standard 7)"),),
            examples=(("ai stats --days 1", "nur die letzten 24 Stunden"),), aliases=("ai-stats",)),
    Command("ops", OPS, "Ops-Team: prüft, patcht, rotiert Secrets (täglich 9:30)", _py("ops/ops.py"),
            subs=_ops_subs(),
            examples=(("ai ops", "Zeitpläne, letzte Läufe, neuester Bericht"),
                      ("ai ops report --changes", "was wurde wann warum geändert"),
                      ("ai ops patch --dry-run", "zeigen, was der tägliche Patch-Lauf tun würde"),
                      ("ai ops rotate", "Gateway-Schlüssel sofort tauschen (bei Verdacht auf ein Leck)"),
                      ("ai ops admin-key", "neuen Open-WebUI-Admin-Schlüssel aus der Zwischenablage hinterlegen")),
            aliases=("ops", "ops-status", "ai-report", "agent-monitor", "ai-monitor")),
    Command("secrets", SECRETS, "verschlüsselte Secrets (SOPS + GnuPG) ansehen und bearbeiten",
            subs=(Sub("list", "vorhandene Secrets", run=secrets_list),
                  Sub("show", "Secret entschlüsselt anzeigen (fragt nach deiner Passphrase)", args="[NAME]",
                      run=secrets_show, details="Ohne NAME: gateway-key."),
                  Sub("edit", "Secret im Editor bearbeiten, beim Speichern wieder verschlüsselt", args="[NAME]",
                      run=secrets_edit, details="Ohne NAME: gateway-key. Den Gateway-Schlüssel besser mit "
                                                "ai ops rotate tauschen — das stellt alle Stellen um."),
                  Sub("updatekeys", "nach Änderung der Empfänger in .sops.yaml alle neu verschlüsseln",
                      run=secrets_updatekeys),
                  Sub("setup", "ArgoCD-Schlüssel ins Cluster (nach Docker-Desktop-/ArgoCD-Neuinstallation)",
                      run=_sh("scripts/sops-setup.sh"))),
            details="Anleitung: README (Secrets) · Rotation: docs/runbooks/secret-rotation.md",
            aliases=("sops-setup",), sub_required=True),
    Command("test", ADVANCED, "Gateway-Tests", _py("scripts/test_gateway.py"),
            options=(("--live", "zusätzlich gegen den laufenden Stack (~1–2 min)"),),
            examples=(("ai test", "schnelle Tests ohne Modelle (<1 s)"),), aliases=("ai-test",)),
    Command("models", ADVANCED, "nur Modelle starten, ohne Cluster",
            subs=(Sub("mlx", "Modelle + Gateway auf MLX (Standard, wie in ai start)", run=_sh("scripts/ai-qwen.sh")),
                  Sub("vllm", "Alternative: Qwen3.8 auf vllm-swift (Port 8000)", run=_sh("scripts/ai-qwen-vllm.sh"))),
            aliases=("ai-qwen-mlx", "ai-qwen-vllm"), sub_required=True),
    Command("update", ADVANCED, "sofort aktualisieren (sonst macht's der tägliche Patch-Lauf)",
            subs=(Sub("openwebui", "Open WebUI (commit + push → ArgoCD)", run=_sh("scripts/update-openwebui.sh")),
                  Sub("all", "Brew + Open WebUI", run=_sh("scripts/update-all.sh"))),
            aliases=("update-openwebui", "update-all"), sub_required=True),
    Command("chat-local", ADVANCED, "Open WebUI zusätzlich über http://chat.local", _sh("scripts/start.sh"),
            aliases=("chat-local",)),
)
META = (("help", "Hilfe zu einem Befehl: ai help BEFEHL [UNTERBEFEHL]"),
        ("completion", "Tab-Vervollständigung ausgeben: ai completion zsh"))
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
        return "error", None, [unknown("Befehl", argv[0], [*COMMANDS, *(m for m, _ in META)], "ai")]
    rest = argv[1:]
    sub = cmd.sub(rest[0]) if rest else None
    if sub and sub.run is not None:
        if callable(sub.run):
            return "call", sub.run, rest[1:]
        return "run", [*sub.run, *rest[1:]], []
    if cmd.run is None:   # only subcommands with their own target
        if rest and rest[0] in ("-h", "--help"):
            return "call", lambda _a: show(help_command(cmd)), []
        if not rest:
            return "call", lambda _a: show(help_command(cmd)), []
        return "error", None, [unknown("Unterbefehl", rest[0], [s.name for s in cmd.subs], f"ai {cmd.name}")]
    return "run", [*cmd.run, *rest], []


def unknown(what: str, given: str, choices: list[str], prog: str) -> str:
    close = difflib.get_close_matches(given, choices, n=1)
    return (f"{prog}: unbekannter {what}: {given}" + (f" — meintest du {close[0]}?" if close else "")
            + f"\nHilfe: {'ai help' if prog == 'ai' else 'ai help ' + prog.split()[-1]}")


def show(text: str) -> int:
    print(text)
    return 0


# ── Help ────────────────────────────────────────────────────────
def _c(color: bool) -> tuple[str, ...]:
    return (BOLD, DIM, RESET, CYAN) if color and sys.stdout.isatty() else ("",) * 4


def overview(color: bool = True) -> str:
    b, d, r, c = _c(color)
    width = max(len(x.name) for x in REGISTRY)
    out = [f"{b}ai{r} — lokale KI-Plattform",
           f"Aufruf: ai BEFEHL [UNTERBEFEHL] [OPTIONEN] · Hilfe: {c}ai help BEFEHL{r} · {c}Tab{r} vervollständigt"]
    group = None
    for x in REGISTRY:
        if x.group != group:
            group = x.group
            out += ["", f"{b}{group}{r}"]
        out.append(f"  {c}{x.name:<{width}}{r}  {x.summary}")
        if x.subs:
            out.append(f"  {'':<{width}}  {d}{' · '.join(s.name for s in x.subs)}{r}")
    return "\n".join(out)


def _usage(cmd: Command, sub: Sub | None = None) -> str:
    if sub:
        return f"ai {cmd.name} {sub.name}" + (f" {sub.args}" if sub.args else "") + (" [OPTIONEN]" if sub.options else "")
    tail = " UNTERBEFEHL" if cmd.sub_required else " [UNTERBEFEHL]" if cmd.subs else ""
    return f"ai {cmd.name}{tail}" + (" [OPTIONEN]" if cmd.options or any(s.options for s in cmd.subs) else "")


def _old_names(cmd: Command, sub: Sub | None = None) -> list[str]:
    target = f"ai {cmd.name}" + (f" {sub.name}" if sub else "")
    return [old for old, new in ALIASES.items() if new == target]


def help_command(cmd: Command, color: bool = True) -> str:
    b, d, r, c = _c(color)
    out = [f"{b}ai {cmd.name}{r} — {cmd.summary}", f"Aufruf: {_usage(cmd)}"]
    if cmd.details:
        out += ["", cmd.details]
    if cmd.subs:
        w = max(len(s.name) for s in cmd.subs)
        out += ["", f"{b}Unterbefehle{r}"]
        for s in cmd.subs:
            opts = f"  {d}{' '.join(f for f, _ in s.options)}{r}" if s.options else ""
            out.append(f"  {c}{s.name:<{w}}{r}  {s.summary}{opts}")
    if cmd.options:
        w = max(len(f) for f, _ in cmd.options)
        out += ["", f"{b}Optionen{r}"] + [f"  {f:<{w}}  {t}" for f, t in cmd.options]
    if cmd.examples:
        w = max(len(e) for e, _ in cmd.examples)
        out += ["", f"{b}Beispiele{r}"] + [f"  {c}{e:<{w}}{r}  {t}" for e, t in cmd.examples]
    old = _old_names(cmd) + [o for s in cmd.subs for o in _old_names(cmd, s)]
    if old:
        out += ["", f"{d}Bisherige Namen: {', '.join(old)}{r}"]
    if cmd.subs:
        out += [f"{d}Mehr zu einem Unterbefehl: ai help {cmd.name} {cmd.subs[0].name}{r}"]
    return "\n".join(out)


def help_sub(cmd: Command, sub: Sub, color: bool = True) -> str:
    b, d, r, c = _c(color)
    out = [f"{b}ai {cmd.name} {sub.name}{r} — {sub.summary}", f"Aufruf: {_usage(cmd, sub)}"]
    if sub.details:
        out += ["", sub.details]
    if sub.options:
        w = max(len(f) for f, _ in sub.options)
        out += ["", f"{b}Optionen{r}"] + [f"  {f:<{w}}  {t}" for f, t in sub.options]
    examples = [(e, t) for e, t in cmd.examples if e.split()[:3] == ["ai", cmd.name, sub.name]]
    if examples:
        w = max(len(e) for e, _ in examples)
        out += ["", f"{b}Beispiele{r}"] + [f"  {c}{e:<{w}}{r}  {t}" for e, t in examples]
    old = _old_names(cmd, sub)
    if old:
        out += ["", f"{d}Bisherige Namen: {', '.join(old)}{r}"]
    return "\n".join(out)


def cmd_help(args: list[str]) -> int:
    if not args:
        return show(overview())
    cmd = COMMANDS.get(args[0])
    if cmd is None:
        if args[0] in dict(META):
            return show(dict(META)[args[0]])
        print(unknown("Befehl", args[0], list(COMMANDS), "ai"), file=sys.stderr)
        return 1
    if len(args) == 1:
        return show(help_command(cmd))
    sub = cmd.sub(args[1])
    if sub is None:
        print(unknown("Unterbefehl", args[1], [s.name for s in cmd.subs], f"ai {cmd.name}"), file=sys.stderr)
        return 1
    return show(help_sub(cmd, sub))


# ── Tab completion ──────────────────────────────────────────────
ZSH = """\
# Tab-Vervollständigung für ai — erzeugt von: ai completion zsh (scripts/ai.py). Nicht von Hand ändern.
# Fragt bei jedem TAB "ai __complete …", damit nichts veraltet. Alte Namen (ops, ai-memory, …) sind Aliase
# auf "ai …" und werden von zsh vor dem Vervollständigen aufgelöst.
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
    return "\n".join([f'alias {old}="{new}"' for old, new in ALIASES.items()]
                      + [f"[ -f ~/{COMPLETION_FILE.relative_to(Path.home())} ] && "
                         f"source ~/{COMPLETION_FILE.relative_to(Path.home())}   # Tab-Vervollständigung für ai"])


def _esc(word: str) -> str:
    return word.replace(":", r"\:")


def complete(words: list[str]) -> list[str]:
    """Candidates "word:description" for the last word, given the ones before it (current word may be "")."""
    ctx = words[:-1]
    if not ctx:
        return [f"{c.name}:{c.summary}" for c in REGISTRY] + [f"{m}:{t}" for m, t in META]
    if ctx[0] == "help":
        if len(ctx) == 1:
            return [f"{c.name}:{c.summary}" for c in REGISTRY]
        cmd = COMMANDS.get(ctx[1])
        return [f"{s.name}:{s.summary}" for s in cmd.subs] if cmd and len(ctx) == 2 else []
    if ctx[0] == "completion":
        return ["zsh:Skript für zsh"] if len(ctx) == 1 else []
    cmd = COMMANDS.get(ctx[0])
    if cmd is None:
        return []
    if len(ctx) == 1:
        return [f"{s.name}:{s.summary}" for s in cmd.subs] + [f"{_esc(f)}:{t}" for f, t in cmd.options]
    sub = cmd.sub(ctx[1])
    if sub is None:
        return [f"{_esc(f)}:{t}" for f, t in cmd.options]
    used = set(ctx[2:])
    out = [f"{_esc(f)}:{t}" for f, t in sub.options if f not in used]
    if cmd.name == "secrets" and sub.name in ("show", "edit") and len(ctx) == 2:
        out += [f"{n}:Secret" for n in secret_names()]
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
        print("ai completion: unterstützt wird zsh — ai completion zsh", file=sys.stderr)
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

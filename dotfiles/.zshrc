# ~/.zshrc — Referenzkopie aus mac-setup (Stand Dezember 2026)
# Secrets gehören in ~/.zshrc.local — die Datei wird unten geladen und ist NICHT im Repo.

export PATH="$HOME/.local/bin:$PATH"

# ── ai: ein Befehl für alles ──────────────────────────────────
# ai liegt als Link in ~/.local/bin (setup-mac.sh). Übersicht: ai · Hilfe: ai help BEFEHL · Tab vervollständigt.
# Die bisherigen Namen bleiben als Kurzformen — Quelle: ALIASES in scripts/ai.py (ai __aliases), von Tests geprüft.
alias ai-help="ai help"
alias ai-start="ai start"
alias ai-chat="ai chat"
alias ai-remote="ai remote"
alias ai-memory="ai memory"
alias ai-stats="ai stats"
alias ops="ai ops"
alias ops-status="ai ops status"
alias ai-report="ai ops report"
alias agent-monitor="ai ops status"
alias ai-monitor="ai ops status"
alias sops-setup="ai secrets setup"
alias ai-test="ai test"
alias ai-qwen-mlx="ai models mlx"
alias ai-qwen-vllm="ai models vllm"
alias update-openwebui="ai update openwebui"
alias update-all="ai update all"
alias chat-local="ai chat-local"

# ── tmux: automatisch an Session "main" attachen oder neu erstellen
tmux() {
  if command tmux has-session -t main 2>/dev/null; then
    command tmux attach -t main
  else
    command tmux new -s main
  fi
}

# ── Docker CLI completions (von Docker Desktop) ──────────────
fpath=($HOME/.docker/completions $fpath)
autoload -Uz compinit
(( ${+_comps[docker]} )) || compinit
[ -f ~/mac-setup/scripts/completion/ai.zsh ] && source ~/mac-setup/scripts/completion/ai.zsh   # Tab-Vervollständigung für ai

# ── Lokale Secrets / Overrides ───────────────────────────────
[ -f ~/.zshrc.local ] && source ~/.zshrc.local

# ~/.zshrc — Referenzkopie aus mac-setup (Stand November 2026)
# Secrets (z.B. LANGFUSE_*_KEY) gehören in ~/.zshrc.local — die Datei wird unten geladen und ist NICHT im Repo.

export PATH="$HOME/.local/bin:$PATH"

# ── Lokale AI ────────────────────────────────────────────────
alias ai-start="~/mac-setup/scripts/ai-start.sh"        # alles: Docker/K8s, Port-Forward, beide Modelle
alias ai-qwen-mlx="~/mac-setup/scripts/ai-qwen.sh"
alias ai-chat="python3 ~/mac-setup/scripts/chat.py"
alias ai-stats="python3 ~/mac-setup/scripts/ai_stats.py"   # Router-Statistik
alias ai-test="python3 ~/mac-setup/scripts/test_router.py"  # Tests (--live gegen laufenden Stack)
alias ai-qwen-vllm="lsof -ti:8000 | xargs kill -9 2>/dev/null; sleep 1; vllm-swift serve mlx-community/Qwen3.8-27B-4bit --served-model-name qwen3.8-27b --max-model-len 40960 --enable-auto-tool-choice --tool-call-parser hermes --additional-config '{\"kv_scheme\": \"turbo4v2\", \"kv_bits\": 4}'"


# ── Plattform / Kubernetes ───────────────────────────────────
alias ollama-start="~/mac-setup/scripts/start.sh"
alias ollama-stop="~/ollama-k8s/stop.sh"
alias update-openwebui="~/mac-setup/scripts/update-openwebui.sh"
alias update-all="brew update && brew upgrade && update-openwebui"   # alles auf einmal aktualisieren
alias ops-status="python3 ~/mac-setup/ops/ops.py status"      # Ops-Team: Überblick
alias agent-monitor="ops-status"                                # = ops-status
alias ai-monitor="ops-status"                                   # = ops-status

# ── Langfuse (Keys in ~/.zshrc.local) ────────────────────────
export LANGFUSE_HOST="http://localhost:3001"
# export LANGFUSE_PUBLIC_KEY="pk-lf-..."
# export LANGFUSE_SECRET_KEY="sk-lf-..."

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

# ── Lokale Secrets / Overrides ───────────────────────────────
[ -f ~/.zshrc.local ] && source ~/.zshrc.local

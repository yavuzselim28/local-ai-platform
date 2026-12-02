# ~/.zshrc — Referenzkopie aus mac-setup (Stand Dezember 2026)
# Secrets gehören in ~/.zshrc.local — die Datei wird unten geladen und ist NICHT im Repo.

export PATH="$HOME/.local/bin:$PATH"

# ── Lokale AI ────────────────────────────────────────────────
# Format für ai-help: alias name="befehl"   # Beschreibung  (Abschnitte: "# ── Name ──")
alias ai-help="python3 ~/mac-setup/scripts/ai_help.py"            # diese Übersicht; ai-help NAME zeigt die Hilfe eines Befehls
alias ai-start="~/mac-setup/scripts/ai-start.sh"                  # alles starten: Docker/K8s, Open WebUI, Modelle, Gedächtnis
alias ai-chat="python3 ~/mac-setup/scripts/chat.py"               # Terminal-Chat mit Auto-Routing (zweiter Tab)
alias ai-memory="python3 ~/mac-setup/scripts/memory_cli.py"       # Gedächtnis ansehen, durchsuchen, löschen
alias ai-stats="python3 ~/mac-setup/scripts/ai_stats.py"          # Router-Statistik: Dauer, Routing, Gedächtnis, Coder
alias ai-test="python3 ~/mac-setup/scripts/test_router.py"        # Router-Tests (--live gegen den laufenden Stack)
alias ai-qwen-mlx="~/mac-setup/scripts/ai-qwen.sh"                # nur Modelle + Router starten (ohne Cluster)
alias ai-qwen-vllm="~/mac-setup/scripts/ai-qwen-vllm.sh"          # Alternative: Qwen3.8 auf vllm-swift (Port 8000)

# ── Plattform / Kubernetes ───────────────────────────────────
alias ollama-start="~/mac-setup/scripts/start.sh"                 # Open WebUI zusätzlich über http://ollama.local
alias update-openwebui="~/mac-setup/scripts/update-openwebui.sh"  # Open WebUI sofort aktualisieren
alias update-all="~/mac-setup/scripts/update-all.sh"              # Brew + Open WebUI sofort aktualisieren

# ── Ops-Agenten ──────────────────────────────────────────────
alias ops-status="python3 ~/mac-setup/ops/ops.py status"          # Ops-Team: Zeitpläne, letzte Läufe, neuester Bericht
alias agent-monitor="ops-status"                                  # = ops-status
alias ai-monitor="ops-status"                                     # = ops-status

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

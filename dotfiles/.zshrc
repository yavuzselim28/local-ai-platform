# ~/.zshrc — Referenzkopie aus mac-setup (Stand Dezember 2026)
# Secrets gehören in ~/.zshrc.local — die Datei wird unten geladen und ist NICHT im Repo.

export PATH="$HOME/.local/bin:$PATH"

# ── Starten und nutzen ────────────────────────────────────────
# Format für ai-help: alias name="befehl"   # Beschreibung
#                     #   aufruf            was er tut        (Beispielzeilen direkt unter dem Alias)
alias ai-help="python3 ~/mac-setup/scripts/ai_help.py"            # Übersicht aller Befehle
#   ai-help BEFEHL                  Beispiele und Erklärung zu einem Befehl
#   ai-help ops rotate              Hilfe zu einem Unterbefehl
alias ai-start="~/mac-setup/scripts/ai-start.sh"                  # alles starten: Docker/K8s, Open WebUI, Modelle, Gedächtnis
#   ai-start                        danach Open WebUI: http://localhost:3000 · Strg-C stoppt die Modelle
alias ai-chat="python3 ~/mac-setup/scripts/chat.py"               # Terminal-Chat mit Auto-Routing (zweiter Tab)
#   ai-chat                         im Chat: /code … /chat … /mode auto|code|chat /think /reset /exit
alias ai-remote="python3 ~/mac-setup/scripts/ai_remote.py"       # Open WebUI vom Handy (Tailscale, nur eigene Geräte)
#   ai-remote                       Zustand, Adresse fürs Handy, Sicherheitsprüfung
#   ai-remote on | off              Freigabe ein-/ausschalten

# ── Gedächtnis und Auswertung ─────────────────────────────────
alias ai-memory="python3 ~/mac-setup/scripts/memory_cli.py"       # Gedächtnis der AI ansehen und aufräumen
#   ai-memory                       Überblick + neueste Erinnerungen
#   ai-memory list --all            alle Erinnerungen
#   ai-memory search "Urlaub"       nach Inhalt suchen
#   ai-memory show ID               eine Erinnerung ganz anzeigen (ID = letzte 8 Zeichen aus der Liste)
#   ai-memory delete ID             gezielt löschen
#   ai-memory forget "Thema"        zu einem Thema suchen, per Nummer auswählen und löschen
#   ai-memory clear                 alles löschen (mit Backup)
#   ai-memory purge                 Reste gelöschter Erinnerungen endgültig von der Platte
alias ai-stats="python3 ~/mac-setup/scripts/ai_stats.py"          # Gateway-Statistik: Dauer, Routing, Gedächtnis, Coder, Bilder
#   ai-stats --days 1               nur die letzten 24 Stunden

# ── Betrieb (Ops-Agenten) ─────────────────────────────────────
alias ops="python3 ~/mac-setup/ops/ops.py"                        # Ops-Team: prüft, patcht, rotiert Secrets (täglich 9:30)
#   ops status                      Zeitpläne, letzte Läufe, neuester Bericht
#   ops health                      Zustand + verfügbare Updates jetzt prüfen
#   ops patch --dry-run             zeigen, was der tägliche Patch-Lauf tun würde
#   ops approve                     vorgemerkte große Updates ansehen und mit y/n freigeben
#   ops rotate                      Gateway-Schlüssel sofort tauschen, ohne Ausfall (bei Verdacht auf ein Leck)
#   ops rotate --dry-run            nur prüfen, ob eine Rotation jetzt klappen würde
#   ops admin-key                   neuen Open-WebUI-Admin-Schlüssel aus der Zwischenablage hinterlegen
alias ai-report="ops report"                                      # Ops-Bericht + was die Agenten seit deinem letzten Blick getan haben
#   ai-report --changes             Änderungshistorie: was wurde wann warum aktualisiert
#   ai-report --changes --days 7    nur die letzten 7 Tage
alias ops-status="ops status"                                     # = ops status
alias agent-monitor="ops-status"                                  # = ops-status
alias ai-monitor="ops-status"                                     # = ops-status

# ── Secrets (SOPS + GnuPG) ────────────────────────────────────
alias sops-setup="~/mac-setup/scripts/sops-setup.sh"              # ArgoCD-Schlüssel ins Cluster (nach Docker-Desktop-/ArgoCD-Neuinstallation)
#   sops secrets/gateway-key.enc.yaml           Secret bearbeiten (fragt nach deiner Passphrase), im Repo-Ordner
#   sops -d secrets/gateway-key.enc.yaml        Secret nur ansehen
#   sops updatekeys secrets/*.enc.yaml          nach Änderung der Empfänger in .sops.yaml neu verschlüsseln
#   Anleitung                                    README (Secrets) · docs/runbooks/secret-rotation.md

# ── Für Fortgeschrittene ──────────────────────────────────────
alias ai-test="python3 ~/mac-setup/scripts/test_gateway.py"       # Gateway-Tests
#   ai-test                         schnelle Tests ohne Modelle (<1 s)
#   ai-test --live                  gegen den laufenden Stack (~1–2 min, nach Gateway-Änderungen)
alias ai-qwen-mlx="~/mac-setup/scripts/ai-qwen.sh"                # nur Modelle + Gateway starten (ohne Cluster)
alias ai-qwen-vllm="~/mac-setup/scripts/ai-qwen-vllm.sh"          # Alternative: Qwen3.8 auf vllm-swift (Port 8000)
alias chat-local="~/mac-setup/scripts/start.sh"                   # Open WebUI zusätzlich über http://chat.local
alias update-openwebui="~/mac-setup/scripts/update-openwebui.sh"  # Open WebUI sofort aktualisieren (commit + push → ArgoCD)
alias update-all="~/mac-setup/scripts/update-all.sh"              # Brew + Open WebUI sofort aktualisieren (sonst macht's der Patch-Agent)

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

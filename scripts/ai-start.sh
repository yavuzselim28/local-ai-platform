#!/usr/bin/env bash
# ai-start — startet das komplette lokale AI-Setup mit einem Befehl:
#   1. Qwen-Modelle (Daily :8081 + Coder :8082) — laden sofort, parallel zu allem anderen
#   2. Docker Desktop + Kubernetes (startet Docker falls nötig)
#   3. Loopback-Alias 10.254.254.254 (damit Open WebUI im Cluster die Modelle erreicht)
#   4. Open WebUI Port-Forward → http://localhost:3000
#   5. Gedächtnis (MemPalace, LaunchAgent com.yavuz.mempalace) läuft
#   6. Websuche (SearXNG im Cluster) läuft; Handy-Zugriff (ai-remote) wird nur gemeldet
# Ctrl-C beendet die Modelle. Docker/K8s/Port-Forward laufen weiter.
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
SCRIPTS="$HOME/mac-setup/scripts"
PF_AGENT="gui/$(id -u)/com.yavuz.port-forward"
MEM_AGENT="gui/$(id -u)/com.yavuz.mempalace"
G="\033[32m"; Y="\033[33m"; R="\033[31m"; N="\033[0m"
say() { echo -e "[ai-start] $*"; }

bring_up_cluster() {
  # Loopback-Alias (NOPASSWD in sudoers)
  if ! ifconfig lo0 | grep -q 10.254.254.254; then
    sudo -n ifconfig lo0 alias 10.254.254.254 255.255.255.255 && say "${G}✓${N} Loopback-Alias gesetzt"
  fi

  # Docker
  if ! timeout 5 docker info >/dev/null 2>&1; then
    say "${Y}…${N} Docker antwortet nicht — starte Docker Desktop"
    open -a Docker
    for _ in $(seq 1 60); do timeout 5 docker info >/dev/null 2>&1 && break; sleep 3; done
  fi
  if ! timeout 5 docker info >/dev/null 2>&1; then
    say "${R}✗${N} Docker nach 3 Min nicht bereit — bitte Docker Desktop prüfen/neu starten"
    return 1
  fi

  # Kubernetes
  for _ in $(seq 1 60); do timeout 5 kubectl get --raw=/readyz >/dev/null 2>&1 && break; sleep 3; done
  if ! timeout 5 kubectl get --raw=/readyz >/dev/null 2>&1; then
    say "${R}✗${N} Kubernetes nicht erreichbar"
    return 1
  fi
  say "${G}✓${N} Docker + Kubernetes bereit"

  # Open WebUI Port-Forward (LaunchAgent com.yavuz.port-forward hält ihn am Leben)
  if ! curl -s -m 3 -o /dev/null http://localhost:3000; then
    launchctl kickstart -k "$PF_AGENT" 2>/dev/null
    for _ in $(seq 1 40); do curl -s -m 3 -o /dev/null http://localhost:3000 && break; sleep 3; done
  fi
  if curl -s -m 3 -o /dev/null http://localhost:3000; then
    say "${G}✓${N} Open WebUI → http://localhost:3000"
  else
    say "${Y}!${N} Open WebUI noch nicht erreichbar — Log: ~/Library/Logs/port-forward.log"
  fi

  # Websuche (SearXNG im Cluster, Namespace search) — anlegen, falls sie fehlt
  if ! kubectl -n search get deploy searxng >/dev/null 2>&1; then
    kubectl apply -f "$HOME/mac-setup/k8s/searxng.yaml" >/dev/null 2>&1
    kubectl -n search get secret searxng-secret >/dev/null 2>&1 ||
      kubectl -n search create secret generic searxng-secret --from-literal=secret="$(openssl rand -hex 32)" >/dev/null
  fi
  if kubectl -n search rollout status deploy/searxng --timeout=120s >/dev/null 2>&1; then
    say "${G}✓${N} Websuche (SearXNG) bereit"
  else
    say "${Y}!${N} Websuche (SearXNG) nicht bereit — kubectl -n search get pods"
  fi

  # Handy-Zugriff (Tailscale serve) — nur melden, nichts einschalten
  python3 "$HOME/mac-setup/scripts/ai_remote.py" brief 2>/dev/null | while IFS= read -r l; do say "$l"; done
}

check_memory() {
  if ! curl -sf -m 3 http://127.0.0.1:8765/healthz >/dev/null; then
    launchctl kickstart -k "$MEM_AGENT" 2>/dev/null
    for _ in $(seq 1 20); do curl -sf -m 3 http://127.0.0.1:8765/healthz >/dev/null && break; sleep 2; done
  fi
  if curl -sf -m 3 http://127.0.0.1:8765/healthz >/dev/null; then
    say "${G}✓${N} Gedächtnis (MemPalace) bereit"
  else
    say "${Y}!${N} Gedächtnis nicht erreichbar — Chats laufen ohne Erinnerungen. Einrichten: ~/mac-setup/memory/install.sh"
  fi
}

# Cluster und Gedächtnis im Hintergrund prüfen, Ausgaben erscheinen zwischen den Modell-Logs
bring_up_cluster &
check_memory &

say "Starte Qwen-Modelle (Daily :8081, Coder :8082) — Chat in neuem Tab: ai-chat"
exec "$SCRIPTS/ai-qwen.sh"

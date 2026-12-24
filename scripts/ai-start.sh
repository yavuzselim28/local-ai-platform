#!/usr/bin/env bash
# ai-start — starts the whole local AI platform with one command:
#   1. Daily model (:8081) + AI gateway (:8083) — load right away, in parallel to everything else (coder/vision on demand)
#   2. Docker Desktop + Kubernetes (starts Docker if needed)
#   3. Loopback alias 10.254.254.254 (so Open WebUI in the cluster reaches the models)
#   4. Open WebUI → http://localhost:3000 (LoadBalancer service from the Helm chart, Docker Desktop binds it); cluster and
#      port are those of this checkout (environment.json, scripts/settings.py), whatever kubectl context is active
#   5. Memory (MemPalace, LaunchAgent local-ai-platform.mempalace) is running
#   6. Web search (SearXNG in the cluster) is running; phone access (ai-remote) is only reported
#   7. Finally one status line: operational (green) or degraded (yellow, listing what is down)
# Ctrl-C stops the models. Docker/K8s keep running.
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$SCRIPTS")"
. "$SCRIPTS/cluster.sh"
. "$SCRIPTS/start_lock.sh"   # before the first change: a second start must not touch cluster or memory either
MEM_AGENT="gui/$(id -u)/local-ai-platform.mempalace"
G="\033[32m"; Y="\033[33m"; R="\033[31m"; N="\033[0m"
say() { echo -e "[ai-start] $*"; }

bring_up_cluster() {
  # loopback alias (NOPASSWD in sudoers)
  if ! ifconfig lo0 | grep -q 10.254.254.254; then
    sudo -n ifconfig lo0 alias 10.254.254.254 255.255.255.255 && say "${G}✓${N} Loopback alias set"
  fi

  # Docker
  if ! timeout 5 docker info >/dev/null 2>&1; then
    say "${Y}…${N} Docker not responding — starting Docker Desktop"
    open -a Docker
    for _ in $(seq 1 60); do timeout 5 docker info >/dev/null 2>&1 && break; sleep 3; done
  fi
  if ! timeout 5 docker info >/dev/null 2>&1; then
    say "${R}✗${N} Docker not ready after 3 min — check or restart Docker Desktop"
    return 1
  fi

  # Kubernetes
  for _ in $(seq 1 60); do timeout 5 "${KUBECTL[@]}" get --raw=/readyz >/dev/null 2>&1 && break; sleep 3; done
  if ! timeout 5 "${KUBECTL[@]}" get --raw=/readyz >/dev/null 2>&1; then
    say "${R}✗${N} Kubernetes not reachable"
    return 1
  fi
  say "${G}✓${N} Docker + Kubernetes ready"

  # Open WebUI (service open-webui-host → $WEBUI_URL; the pod may still be starting)
  for _ in $(seq 1 40); do curl -s -m 3 -o /dev/null "$WEBUI_URL" && break; sleep 3; done
  if curl -s -m 3 -o /dev/null "$WEBUI_URL"; then
    say "${G}✓${N} Open WebUI → $WEBUI_URL"
  else
    say "${Y}!${N} Open WebUI not reachable yet — ${KUBECTL[*]} -n ai get pods,svc"
  fi

  # web search (SearXNG in the cluster, namespace search) — create it if missing
  if ! "${KUBECTL[@]}" -n search get deploy searxng >/dev/null 2>&1; then
    "${KUBECTL[@]}" apply -f "$REPO/k8s/searxng.yaml" >/dev/null 2>&1
    "${KUBECTL[@]}" -n search get secret searxng-secret >/dev/null 2>&1 ||
      "${KUBECTL[@]}" -n search create secret generic searxng-secret --from-literal=secret="$(openssl rand -hex 32)" >/dev/null
  fi
  if "${KUBECTL[@]}" -n search rollout status deploy/searxng --timeout=120s >/dev/null 2>&1; then
    say "${G}✓${N} Web search (SearXNG) ready"
  else
    say "${Y}!${N} Web search (SearXNG) not ready — ${KUBECTL[*]} -n search get pods"
  fi

  # phone access (Tailscale serve) — only report, don't switch anything on
  python3 "$REPO/scripts/ai_remote.py" brief-en 2>/dev/null | while IFS= read -r l; do say "$l"; done
}

check_memory() {
  if ! curl -sf -m 3 http://127.0.0.1:8765/healthz >/dev/null; then
    launchctl kickstart -k "$MEM_AGENT" 2>/dev/null
    for _ in $(seq 1 20); do curl -sf -m 3 http://127.0.0.1:8765/healthz >/dev/null && break; sleep 2; done
  fi
  if curl -sf -m 3 http://127.0.0.1:8765/healthz >/dev/null; then
    say "${G}✓${N} Memory (MemPalace) ready"
  else
    say "${Y}!${N} Memory not reachable — chats run without memories. Set up: $REPO/memory/install.sh"
  fi
}

# Final status: waits for the checks above and for the Daily model behind the gateway, then probes every part once.
ready_banner() {
  local start=$1 health="" missing=()
  for _ in $(seq 1 100); do   # Daily loads the model first (~15 s, longer after an update): up to 5 min
    health=$(curl -sf -m 3 http://127.0.0.1:8083/health) && [[ $health == *'"daily": true'* ]] && break
    sleep 3
  done
  [[ $health == *'"daily": true'* ]] || missing+=("model/gateway")
  [[ $health == *'"memory": true'* ]] || missing+=("memory")
  curl -s -m 3 -o /dev/null "$WEBUI_URL" || missing+=("Open WebUI")
  [ "$("${KUBECTL[@]}" -n search get deploy searxng -o jsonpath='{.status.readyReplicas}' 2>/dev/null)" -ge 1 ] 2>/dev/null ||
    missing+=("web search")
  local line="━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━" took=$(( $(date +%s) - start ))
  if [ ${#missing[@]} -eq 0 ]; then
    say "${G}${line}${N}"
    say "${G}✓ Local AI Platform operational${N} (${took} s) — $WEBUI_URL · terminal: ai-chat"
    say "${G}${line}${N}"
  else
    local IFS=", "
    say "${Y}${line}${N}"
    say "${Y}! Local AI Platform degraded${N} (${took} s) — down: ${missing[*]} · details: ops status"
    say "${Y}${line}${N}"
  fi
}

# checks in the background (output appears between the model logs), the status line once all of them are done
START=$(date +%s)
(
  bring_up_cluster & cluster=$!
  check_memory & memory=$!
  wait "$cluster" "$memory"
  ready_banner "$START"
) 9>&- &

say "Starting daily model + AI gateway (:8083) — chat in a new tab: ai-chat"
exec "$SCRIPTS/ai-qwen.sh"

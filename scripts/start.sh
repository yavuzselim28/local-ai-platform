#!/bin/bash
# chat-local — also make Open WebUI reachable at http://chat.local:
#   scale up the Open WebUI pod, apply the ingress, port-forward the ingress controller on port 80 (needs sudo).
# For normal use ai-start is enough (Open WebUI at http://localhost:3000).
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/cluster.sh"
sudo sysctl iogpu.wired_limit_mb=52429 2>/dev/null
echo "🚀 Starting Platform Stack..."

# loopback alias for the AI backend
sudo ifconfig lo0 alias 10.254.254.254 255.255.255.255 2>/dev/null

# scale up the Open WebUI pod (models run via MLX on the host)
stop() { echo "✗ $*" >&2; exit 1; }
"${KUBECTL[@]}" scale deployment open-webui -n ai --replicas=1 || stop "Open WebUI ließ sich nicht starten"
echo "⏳ Warte bis Pods ready sind..."
"${KUBECTL[@]}" wait --for=condition=ready pod -l app=open-webui -n ai --timeout=120s || stop "Open WebUI ist nach 2 min nicht bereit"

"${KUBECTL[@]}" apply -f "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/k8s/open-webui-ingress.yaml" || stop "Ingress nicht angelegt"

# port-forward on port 80 (chat.local). One left over from an earlier start is ended first: the full command with the cluster
# must match, so the one of another checkout keeps running (port 80 is taken then, reported below).
FORWARD=(port-forward svc/ingress-nginx-controller 80:80 -n ingress-nginx)
answers() { curl -s -m 3 -o /dev/null http://127.0.0.1:80; }
PROBE="chat-local-$$-$RANDOM$RANDOM"
# Any Open WebUI could answer there; only ours shows up in the access log of the ingress controller of this cluster
webui() {
  curl -sf -m 3 -H 'Host: chat.local' "http://127.0.0.1:80/api/version?probe=$PROBE" 2>/dev/null | grep -q '"version"' &&
    "${KUBECTL[@]}" logs -n ingress-nginx deploy/ingress-nginx-controller --since=2m 2>/dev/null | grep -q "probe=$PROBE"
}
webui_soon() { local _; for _ in $(seq 1 15); do webui && return 0; sleep 1; done; return 1; }   # nginx needs a moment for the ingress
sudo pkill -f "^$(printf '%s' "${KUBECTL[*]} ${FORWARD[*]}" | sed 's/[][\.*^$+?(){}|]/\\&/g')\$" 2>/dev/null
sleep 2
FORWARD_PID=""
end_forward() { sudo kill "$FORWARD_PID" 2>/dev/null; }   # it belongs to root, a plain kill is refused
if answers; then   # Docker Desktop publishes LoadBalancer services on this Mac by itself
  [ "$("${KUBECTL[@]}" get svc ingress-nginx-controller -n ingress-nginx -o jsonpath='{.spec.type}')" = LoadBalancer ] ||
    stop "Port 80 ist schon belegt, z. B. durch chat-local eines anderen Checkouts"
  webui_soon || stop "Port 80 ist belegt, aber nicht vom Open WebUI dieses Clusters"
else
  "${SUDO_KUBECTL[@]}" "${FORWARD[@]}" &
  FORWARD_PID=$!
  for _ in $(seq 1 15); do
    answers && break
    sudo kill -0 "$FORWARD_PID" 2>/dev/null || stop "Port-Forward auf Port 80 ist beendet"
    sleep 1
  done
  answers || { end_forward; stop "Port-Forward auf Port 80 antwortet nicht"; }
  webui_soon || { end_forward; stop "Open WebUI ist über den Ingress nicht erreichbar"; }
fi

echo "✅ Done!"
echo "🤖 Open WebUI: http://chat.local"
echo ""
echo "AI Backends starten:"
echo "  ai-qwen-mlx    → MLXServer: Qwen3.8-27B Daily (Port 8081) + Qwen3-Coder-30B (Port 8082) ✅ empfohlen"
echo "  ai-chat        → Terminal-Chat mit Auto-Routing (Daily/Coder)"
echo "  ai-qwen-vllm   → vllm-swift + TurboQuant, Qwen3.8-27B (Port 8000)"
echo ""
[ -n "$FORWARD_PID" ] || exit 0   # nothing of ours is running
echo "Press Ctrl+C to stop"
wait

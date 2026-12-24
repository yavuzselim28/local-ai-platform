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
"${KUBECTL[@]}" scale deployment open-webui -n ai --replicas=1
echo "⏳ Warte bis Pods ready sind..."
"${KUBECTL[@]}" wait --for=condition=ready pod -l app=open-webui -n ai --timeout=120s

# kill our own ingress port-forward on port 80 if still active (not those of other ports or services)
sudo pkill -f "port-forward svc/ingress-nginx-controller 80:80" 2>/dev/null
sleep 2

# port-forward on port 80 (chat.local)
"${KUBECTL[@]}" apply -f "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/k8s/open-webui-ingress.yaml"
"${SUDO_KUBECTL[@]}" port-forward svc/ingress-nginx-controller 80:80 -n ingress-nginx &

echo "✅ Done!"
echo "🤖 Open WebUI: http://chat.local"
echo ""
echo "AI Backends starten:"
echo "  ai-qwen-mlx    → MLXServer: Qwen3.8-27B Daily (Port 8081) + Qwen3-Coder-30B (Port 8082) ✅ empfohlen"
echo "  ai-chat        → Terminal-Chat mit Auto-Routing (Daily/Coder)"
echo "  ai-qwen-vllm   → vllm-swift + TurboQuant, Qwen3.8-27B (Port 8000)"
echo ""
echo "Press Ctrl+C to stop"
wait

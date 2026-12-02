#!/bin/bash
# ollama-start — Open WebUI zusätzlich über http://ollama.local erreichbar machen:
#   Open-WebUI-Pod hochfahren, Ingress anwenden, Port-Forward des Ingress-Controllers auf Port 80 (braucht sudo).
# Für den normalen Betrieb reicht ai-start (Open WebUI unter http://localhost:3000).
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
sudo sysctl iogpu.wired_limit_mb=52429 2>/dev/null
echo "🚀 Starting Platform Stack..."

# Loopback Alias für AI Backend
sudo ifconfig lo0 alias 10.254.254.254 255.255.255.255 2>/dev/null

# K8s Pods hochfahren (In-Cluster-Ollama bleibt aus — Modelle laufen per MLX auf dem Host)
kubectl scale deployment ollama-app-open-webui -n phoenix --replicas=1
echo "⏳ Warte bis Pods ready sind..."
kubectl wait --for=condition=ready pod -l app=ollama-app-open-webui -n phoenix --timeout=120s

# Ingress Port-Forward killen falls noch aktiv
sudo pkill -f "port-forward svc/ingress-nginx" 2>/dev/null
sleep 2

# Port-Forward auf Port 80 (ollama.local)
kubectl apply -f ~/mac-setup/k8s/ollama-ingress-phoenix.yaml
sudo kubectl port-forward svc/ingress-nginx-controller 80:80 -n ingress-nginx &

echo "✅ Done!"
echo "🤖 Open WebUI: http://ollama.local"
echo ""
echo "AI Backends starten:"
echo "  ai-qwen-mlx    → MLXServer: Qwen3.8-27B Daily (Port 8081) + Qwen3-Coder-30B (Port 8082) ✅ empfohlen"
echo "  ai-chat        → Terminal-Chat mit Auto-Routing (Daily/Coder)"
echo "  ai-qwen-vllm   → vllm-swift + TurboQuant, Qwen3.8-27B (Port 8000)"
echo ""
echo "Press Ctrl+C to stop"
wait

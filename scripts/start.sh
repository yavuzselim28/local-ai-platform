#!/bin/bash
sudo sysctl iogpu.wired_limit_mb=52429 2>/dev/null
echo "🚀 Starting Platform Stack..."

# Loopback Alias für AI Backend
sudo ifconfig lo0 alias 10.254.254.254 255.255.255.255 2>/dev/null

# K8s Pods hochfahren
kubectl scale deployment ollama-app-ollama -n phoenix --replicas=1
kubectl scale deployment ollama-app-open-webui -n phoenix --replicas=1
echo "⏳ Warte bis Pods ready sind..."
kubectl wait --for=condition=ready pod -l app=ollama-app-ollama -n phoenix --timeout=120s
kubectl wait --for=condition=ready pod -l app=ollama-app-open-webui -n phoenix --timeout=120s

# Ingress Port-Forward killen falls noch aktiv
sudo pkill -f "port-forward svc/ingress-nginx" 2>/dev/null
sleep 2

# Port-Forward auf Port 80 (ollama.local)
kubectl apply -f ~/mac-setup/k8s/ollama-ingress-phoenix.yaml
sudo kubectl port-forward svc/ingress-nginx-controller 80:80 -n ingress-nginx &

echo "✅ Done!"
echo "🤖 Open WebUI: http://ollama.local"
echo "🔗 Grafana:    http://grafana.local"
echo "🔗 OpenCost:   http://opencost.local"
echo ""
echo "AI Backends starten:"
echo "  ai-qwen-mlx    → MLXServer: Qwen3.8-27B Daily (Port 8081) + Qwen3-Coder-30B (Port 8082) ✅ empfohlen — auch für HolmesGPT"
echo "  ai-chat        → Terminal-Chat mit Auto-Routing (Daily/Coder)"
echo "  ai-qwen-vllm   → vllm-swift + TurboQuant, Qwen3.8-27B (Port 8000)"
echo ""
echo "Press Ctrl+C to stop"
wait

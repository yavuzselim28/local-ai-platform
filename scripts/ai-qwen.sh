#!/usr/bin/env bash
# Startet die lokalen Qwen-Modelle auf mlx_lm.server (offizieller MLX-Server) plus den Router:
#   Daily   → Qwen3.8-27B            (Port 8081, Vordergrund)
#   Coder   → Qwen3-Coder-30B-A3B    (Port 8082, Hintergrund)
#   Router  → qwen-auto / qwen-daily / qwen-coder (Port 8083 — einziger Endpunkt für Open WebUI)
# Ctrl-C beendet alles. Terminal-Chat mit Auto-Routing: ai-chat
# Modelle werden beim ersten Request geladen (lazy) — die erste Antwort dauert daher etwas länger.
MLXLM="$HOME/.local/bin/mlx_lm.server"   # pipx install mlx-lm
DAILY="mlx-community/Qwen3.8-27B-4bit"
CODER="mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit"
LOGS="$HOME/Library/Logs"

for port in 8081 8082 8083; do lsof -ti:"$port" | xargs kill 2>/dev/null; done
sleep 2

"$MLXLM" --model "$CODER" --host 127.0.0.1 --port 8082 --temp 0.7 --top-p 0.8 --top-k 20 --max-tokens 8192 --prompt-cache-bytes 2GB > "$LOGS/mlxlm-coder.log" 2>&1 &
CODER_PID=$!
python3 "$HOME/mac-setup/scripts/qwen_router.py" --port 8083 > "$LOGS/qwen-router.log" 2>&1 &
ROUTER_PID=$!
trap 'kill "$CODER_PID" "$ROUTER_PID" 2>/dev/null' EXIT INT TERM
echo "[ai-qwen] Coder  ($CODER) → :8082 — Log: $LOGS/mlxlm-coder.log"
echo "[ai-qwen] Router (qwen-auto/-daily/-coder) → :8083 — Log: $LOGS/qwen-router.log"
echo "[ai-qwen] Daily  ($DAILY) → :8081 (dieses Fenster)"

"$MLXLM" --model "$DAILY" --host 127.0.0.1 --port 8081 --temp 0.6 --top-p 0.95 --top-k 20 --max-tokens 16384 --prompt-cache-bytes 2GB

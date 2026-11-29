#!/usr/bin/env bash
# Startet die lokalen Qwen-Modelle auf MLXServer plus den Auto-Router:
#   Daily     → Qwen3.8-27B            (Port 8081, Vordergrund)
#   Coder     → Qwen3-Coder-30B-A3B    (Port 8082, Hintergrund)
#   qwen-auto → Router Daily/Coder     (Port 8083, Hintergrund — Modell "qwen-auto" in Open WebUI)
# Ctrl-C beendet alles. Terminal-Chat mit Auto-Routing: ai-chat
MLX="$HOME/Library/Developer/Xcode/DerivedData/mlx-swift-lm-fdcrefzthdziegeflgsfzdsysodu/Build/Products/Release/MLXServer"
DAILY="mlx-community/Qwen3.8-27B-4bit"
CODER="mlx-community/Qwen3-Coder-30B-A3B-Instruct-4bit"
CODER_LOG="$HOME/Library/Logs/ai-qwen-coder.log"
ROUTER_LOG="$HOME/Library/Logs/qwen-router.log"

for port in 8081 8082 8083; do lsof -ti:"$port" | xargs kill -9 2>/dev/null; done
sleep 1

"$MLX" --model "$CODER" --port 8082 --host 0.0.0.0 --repeat-penalty 1.05 > "$CODER_LOG" 2>&1 &
CODER_PID=$!
python3 "$HOME/mac-setup/scripts/qwen_router.py" --port 8083 > "$ROUTER_LOG" 2>&1 &
ROUTER_PID=$!
trap 'kill "$CODER_PID" "$ROUTER_PID" 2>/dev/null' EXIT INT TERM
echo "[ai-qwen] Coder ($CODER) startet auf :8082 — Log: $CODER_LOG"
echo "[ai-qwen] Router qwen-auto auf :8083 — Log: $ROUTER_LOG"

"$MLX" --model "$DAILY" --port 8081 --host 0.0.0.0 --repeat-penalty 1.1

#!/usr/bin/env bash
# Startet die lokalen Qwen-Modelle auf mlx_lm.server (offizieller MLX-Server) plus den Router:
#   Daily   → Qwen3.8-27B            (Port 8081, Vordergrund, immer geladen)
#   Router  → qwen-auto / qwen-daily / qwen-coder (Port 8083 — einziger Endpunkt für Open WebUI und ai-chat)
#   Coder   → Qwen3-Coder-30B-A3B    (Port 8082) — startet der Router bei der ersten Coding-Anfrage und
#             beendet ihn nach QWEN_CODER_IDLE_MIN Minuten Leerlauf (Default 15) → spart ~17–24GB RAM
# Ctrl-C beendet alles. Modelle laden beim ersten Request (lazy) — die erste Antwort dauert etwas länger.
MLXLM="$HOME/.local/bin/mlx_lm.server"   # pipx install mlx-lm
DAILY="mlx-community/Qwen3.8-27B-4bit"
LOGS="$HOME/Library/Logs"
export QWEN_CODER_IDLE_MIN="${QWEN_CODER_IDLE_MIN:-15}"

for port in 8081 8082 8083; do lsof -ti:"$port" | xargs kill 2>/dev/null; done
sleep 2

python3 "$HOME/mac-setup/scripts/qwen_router.py" --port 8083 > "$LOGS/qwen-router.log" 2>&1 &
ROUTER_PID=$!
echo "[ai-qwen] Router (qwen-auto/-daily/-coder) → :8083 — Log: $LOGS/qwen-router.log"
echo "[ai-qwen] Coder startet bei Bedarf, entlädt nach ${QWEN_CODER_IDLE_MIN} min Leerlauf — Log: $LOGS/mlxlm-coder.log"
echo "[ai-qwen] Daily  ($DAILY) → :8081 (dieses Fenster)"

# Daily im Hintergrund + wait: so reagiert bash sofort auf Ctrl-C/SIGTERM (bei einem Vordergrund-Befehl würde
# der Trap erst nach dessen Ende laufen). Der Router beendet beim SIGTERM auch einen von ihm gestarteten Coder.
"$MLXLM" --model "$DAILY" --host 127.0.0.1 --port 8081 --temp 0.6 --top-p 0.95 --top-k 20 --max-tokens 16384 --prompt-cache-bytes 2GB &
DAILY_PID=$!
cleanup() {
  trap - INT TERM EXIT
  kill "$ROUTER_PID" "$DAILY_PID" 2>/dev/null
  wait "$ROUTER_PID" "$DAILY_PID" 2>/dev/null
  echo "[ai-qwen] beendet"
}
trap 'cleanup; exit 0' INT TERM
trap cleanup EXIT
wait "$DAILY_PID"

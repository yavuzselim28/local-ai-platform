#!/usr/bin/env bash
# Starts the local Qwen models on mlx_lm.server (the official MLX server) plus the AI gateway:
#   Daily   → Qwen3.8-27B            (port 8081, foreground, always loaded)
#   Gateway → qwen-auto / qwen-fast / qwen-coder (port 8083 — the only endpoint for Open WebUI and ai-chat)
#   Coder   → Qwen3-Coder-30B-A3B    (port 8082) — the gateway starts it on the first coding request and
#             stops it after QWEN_CODER_IDLE_MIN minutes idle (default 15) → frees ~17–24GB RAM
#   Vision  → Qwen3.8-27B with image understanding on mlx_vlm.server (port 8084) — the gateway starts it on the first
#             request with an image, stops it after QWEN_VISION_IDLE_MIN minutes (default 10) → frees ~16GB RAM
#   Coder and vision are never loaded together (QWEN_ONE_ON_DEMAND=0 allows both).
# If Daily hangs or crashes, it is restarted automatically (watchdog in the gateway, at most 5× in 10 minutes).
# Only one of these runs at a time: a second start stops with a message instead of fighting over the Daily model.
# Ctrl-C stops everything. Models, ports and parameters live in scripts/gateway/config.py
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
SCRIPTS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGS="$HOME/Library/Logs"
read -r -a DAILY_CMD <<< "$(python3 "$SCRIPTS/gateway/config.py" cmd daily)" || exit 1
export QWEN_CODER_IDLE_MIN="${QWEN_CODER_IDLE_MIN:-15}"

# The lock belongs to this open file: it is gone as soon as this script ends, however it ends. 9>&- below keeps the servers
# from inheriting it.
mkdir -p "$LOGS"
LOCK="${AI_QWEN_LOCK:-$HOME/Library/Caches/local-ai-platform/ai-qwen.lock}"
mkdir -p "$(dirname "$LOCK")" && exec 9>>"$LOCK" || exit 1
if ! python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null; then
  echo "[ai-qwen] ✗ ai start is already running in another terminal (PID $(cat "$LOCK")) — end it there with Ctrl-C first" >&2
  exit 1
fi
echo $$ > "$LOCK"

# A previous run is stopped first; anything else on these ports is reported and left alone (scripts/free_ports.py)
python3 "$SCRIPTS/free_ports.py" daily coder gateway vision || exit 1

python3 "$SCRIPTS/ai_gateway.py" > "$LOGS/ai-gateway.log" 2>&1 9>&- &
GATEWAY_PID=$!
echo "[ai-qwen] Gateway (qwen-auto/-fast/-coder) → :8083 — log: $LOGS/ai-gateway.log"
echo "[ai-qwen] Coder starts on demand, unloads after ${QWEN_CODER_IDLE_MIN} min idle — log: $LOGS/mlxlm-coder.log"
echo "[ai-qwen] Vision (images) starts on demand, unloads after ${QWEN_VISION_IDLE_MIN:-10} min idle — log: $LOGS/mlxvlm-vision.log"
echo "[ai-qwen] Daily → :8081 (this window): ${DAILY_CMD[*]:2:1}"

# Daily in the background + wait: bash reacts to Ctrl-C/SIGTERM at once (with a foreground command the trap
# would only run after it ends). On SIGTERM the gateway also stops a coder it started.
# Daily runs in a loop: if it crashes or the gateway's watchdog stops it (generation hung, see
# scripts/gateway/watchdog.py), it is restarted here — at most 5× in 10 minutes, then give up instead of looping forever.
STOPPING=0
cleanup() {
  STOPPING=1
  trap - INT TERM EXIT
  kill "$GATEWAY_PID" "$DAILY_PID" 2>/dev/null
  wait "$GATEWAY_PID" "$DAILY_PID" 2>/dev/null
  echo "[ai-qwen] stopped"
}
trap 'cleanup; exit 0' INT TERM
trap cleanup EXIT
RESTARTS=()
while :; do
  "${DAILY_CMD[@]}" 9>&- &
  DAILY_PID=$!
  wait "$DAILY_PID"
  [ "$STOPPING" = 1 ] && break
  now=$(date +%s)
  RESTARTS=($(for t in "${RESTARTS[@]}"; do [ $((now - t)) -lt 600 ] && echo "$t"; done) "$now")
  if [ "${#RESTARTS[@]}" -gt 5 ]; then
    echo "[ai-qwen] Daily failed 5× in 10 minutes — giving up. Check the log above, then run ai-start again."
    break
  fi
  echo "[ai-qwen] ⚠️  Daily stopped/crashed — restarting ($(date +%H:%M:%S))"
  sleep 2
done

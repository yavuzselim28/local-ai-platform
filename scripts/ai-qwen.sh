#!/usr/bin/env bash
# Startet die lokalen Qwen-Modelle auf mlx_lm.server (offizieller MLX-Server) plus den Router:
#   Daily   → Qwen3.8-27B            (Port 8081, Vordergrund, immer geladen)
#   Router  → qwen-auto / qwen-fast / qwen-coder (Port 8083 — einziger Endpunkt für Open WebUI und ai-chat)
#   Coder   → Qwen3-Coder-30B-A3B    (Port 8082) — startet der Router bei der ersten Coding-Anfrage und
#             beendet ihn nach QWEN_CODER_IDLE_MIN Minuten Leerlauf (Default 15) → spart ~17–24GB RAM
#   Vision  → Qwen3.8-27B mit Bildverständnis über mlx_vlm.server (Port 8084) — startet der Router bei der ersten
#             Anfrage mit Bild, beendet ihn nach QWEN_VISION_IDLE_MIN Minuten (Default 10) → spart ~16GB RAM
# Hängt oder stürzt Daily ab, startet er automatisch neu (Wächter im Router, max. 5× in 10 Minuten).
# Ctrl-C beendet alles. Modelle laden beim ersten Request (lazy) — die erste Antwort dauert etwas länger.
# Modelle, Ports und Parameter stehen zentral in scripts/qwen/config.py
case "${1:-}" in -h|--help) awk 'NR>1 && /^#/ {sub(/^# ?/, ""); print; next} NR>1 {exit}' "$0"; exit 0;; esac
SCRIPTS="$HOME/mac-setup/scripts"
LOGS="$HOME/Library/Logs"
read -r -a DAILY_CMD <<< "$(python3 "$SCRIPTS/qwen/config.py" cmd daily)" || exit 1
export QWEN_CODER_IDLE_MIN="${QWEN_CODER_IDLE_MIN:-15}"

for port in 8081 8082 8083 8084; do lsof -ti:"$port" | xargs kill 2>/dev/null; done
sleep 2

python3 "$SCRIPTS/qwen_router.py" > "$LOGS/qwen-router.log" 2>&1 &
ROUTER_PID=$!
echo "[ai-qwen] Router (qwen-auto/-daily/-coder) → :8083 — Log: $LOGS/qwen-router.log"
echo "[ai-qwen] Coder startet bei Bedarf, entlädt nach ${QWEN_CODER_IDLE_MIN} min Leerlauf — Log: $LOGS/mlxlm-coder.log"
echo "[ai-qwen] Vision (Bilder) startet bei Bedarf, entlädt nach ${QWEN_VISION_IDLE_MIN:-10} min — Log: $LOGS/mlxvlm-vision.log"
echo "[ai-qwen] Daily → :8081 (dieses Fenster): ${DAILY_CMD[*]:2:1}"

# Daily in the background + wait: bash reacts to Ctrl-C/SIGTERM at once (with a foreground command the trap
# would only run after it ends). On SIGTERM the router also stops a coder it started.
# Daily runs in a loop: if it crashes or the router's watchdog stops it (generation hung, see
# scripts/qwen/watchdog.py), it is restarted here — at most 5× in 10 minutes, then give up instead of looping forever.
STOPPING=0
cleanup() {
  STOPPING=1
  trap - INT TERM EXIT
  kill "$ROUTER_PID" "$DAILY_PID" 2>/dev/null
  wait "$ROUTER_PID" "$DAILY_PID" 2>/dev/null
  echo "[ai-qwen] beendet"
}
trap 'cleanup; exit 0' INT TERM
trap cleanup EXIT
RESTARTS=()
while :; do
  "${DAILY_CMD[@]}" &
  DAILY_PID=$!
  wait "$DAILY_PID"
  [ "$STOPPING" = 1 ] && break
  now=$(date +%s)
  RESTARTS=($(for t in "${RESTARTS[@]}"; do [ $((now - t)) -lt 600 ] && echo "$t"; done) "$now")
  if [ "${#RESTARTS[@]}" -gt 5 ]; then
    echo "[ai-qwen] Daily ist 5× in 10 Minuten ausgefallen — gebe auf. Log oben prüfen, dann ai-start neu."
    break
  fi
  echo "[ai-qwen] ⚠️  Daily beendet/abgestürzt — starte neu ($(date +%H:%M:%S))"
  sleep 2
done

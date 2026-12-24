# Sourced by ai-start.sh and ai-qwen.sh: only one start at a time, a second one stops before it changes anything.
# The lock belongs to the open file 9: it is gone as soon as the script ends, however it ends. It survives the exec from
# ai-start.sh to ai-qwen.sh (same process, AI_START_LOCKED). Everything started in the background needs 9>&-, otherwise it
# would keep the lock.
if [ "${AI_START_LOCKED:-}" != "$$" ]; then
  LOCK="${AI_QWEN_LOCK:-$HOME/Library/Caches/local-ai-platform/ai-qwen.lock}"
  mkdir -p "$(dirname "$LOCK")" && exec 9>>"$LOCK" || exit 1
  if ! python3 -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)' 2>/dev/null; then
    echo "[ai-start] ✗ ai start is already running in another terminal (PID $(cat "$LOCK")) — end it there with Ctrl-C first" >&2
    exit 1
  fi
  echo $$ > "$LOCK"
  export AI_START_LOCKED=$$
fi

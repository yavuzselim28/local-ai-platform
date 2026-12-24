#!/usr/bin/env bash
# Sets up the local AI's memory (idempotent): MemPalace via pipx, configuration, launchd service.
#   ./memory/install.sh            install / update
#   ./memory/install.sh --remove   remove the service (the palace data in ~/.mempalace stays)
set -euo pipefail
VERSION="3.12.0"                                   # the patch agent updates it (daily) with test + rollback
PYTHON="/opt/homebrew/opt/python@3.13/bin/python3.13"   # 3.15 does not have all wheels yet (onnxruntime …)
DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/../scripts/launchd.sh"
. "$DIR/../scripts/i18n.sh"

if [ "${1:-}" = "--remove" ]; then launchd_remove mempalace; t "removed: {job}" job=mempalace; exit 0; fi

if ! pipx list --short 2>/dev/null | grep -q "^mempalace "; then
  pipx install --python "$PYTHON" "mempalace==$VERSION"
fi
# embeddinggemma: multilingual (German/Turkish); the default model minilm only handles English
mkdir -p "$HOME/.mempalace"
[ -f "$HOME/.mempalace/config.json" ] || printf '{\n  "embedding_model": "embeddinggemma"\n}\n' > "$HOME/.mempalace/config.json"

launchd_install mempalace "$DIR/mempalace.plist.tmpl"
for _ in $(seq 1 30); do
  curl -sf http://127.0.0.1:8765/healthz >/dev/null && { t "✓ MemPalace is running: http://127.0.0.1:8765/mcp"; exit 0; }
  sleep 1
done
t "✗ MemPalace does not answer — log: ~/Library/Logs/mempalace.log" >&2; exit 1

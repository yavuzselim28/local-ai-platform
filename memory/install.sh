#!/usr/bin/env bash
# Sets up the local AI's memory (idempotent): MemPalace via pipx, configuration, launchd service.
#   ./memory/install.sh            installieren / aktualisieren
#   ./memory/install.sh --remove   Dienst entfernen (Palast-Daten in ~/.mempalace bleiben)
set -euo pipefail
VERSION="3.12.0"                                   # Updates macht der Patch-Agent (täglich) mit Test + Rollback
PYTHON="/opt/homebrew/opt/python@3.13/bin/python3.13"   # 3.15 hat noch nicht alle Wheels (onnxruntime …)
DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/../scripts/launchd.sh"

if [ "${1:-}" = "--remove" ]; then launchd_remove mempalace; echo "entfernt: mempalace"; exit 0; fi

if ! pipx list --short 2>/dev/null | grep -q "^mempalace "; then
  pipx install --python "$PYTHON" "mempalace==$VERSION"
fi
# embeddinggemma: multilingual (German/Turkish); the default model minilm only handles English
mkdir -p "$HOME/.mempalace"
[ -f "$HOME/.mempalace/config.json" ] || printf '{\n  "embedding_model": "embeddinggemma"\n}\n' > "$HOME/.mempalace/config.json"

launchd_install mempalace "$DIR/mempalace.plist.tmpl"
for _ in $(seq 1 30); do
  curl -sf http://127.0.0.1:8765/healthz >/dev/null && { echo "✓ MemPalace läuft: http://127.0.0.1:8765/mcp"; exit 0; }
  sleep 1
done
echo "✗ MemPalace antwortet nicht — Log: ~/Library/Logs/mempalace.log" >&2; exit 1

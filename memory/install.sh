#!/usr/bin/env bash
# Richtet das Gedächtnis der lokalen AI ein (idempotent): MemPalace per pipx, Konfiguration, launchd-Dienst.
#   ./memory/install.sh            installieren / aktualisieren
#   ./memory/install.sh --remove   Dienst entfernen (Palast-Daten in ~/.mempalace bleiben)
set -euo pipefail
VERSION="3.12.0"                                   # Updates macht der Patch-Agent (sonntags) mit Test + Rollback
PYTHON="/opt/homebrew/opt/python@3.13/bin/python3.13"   # 3.15 hat noch nicht alle Wheels (onnxruntime …)
LABEL="com.yavuz.mempalace"
DIR="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/Library/LaunchAgents/$LABEL.plist"

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [ "${1:-}" = "--remove" ]; then rm -f "$DEST"; echo "entfernt: $LABEL"; exit 0; fi

if ! pipx list --short 2>/dev/null | grep -q "^mempalace "; then
  pipx install --python "$PYTHON" "mempalace==$VERSION"
fi
# embeddinggemma: mehrsprachig (Deutsch/Türkisch); das Standardmodell minilm kann nur Englisch
mkdir -p "$HOME/.mempalace"
[ -f "$HOME/.mempalace/config.json" ] || printf '{\n  "embedding_model": "embeddinggemma"\n}\n' > "$HOME/.mempalace/config.json"

cp "$DIR/$LABEL.plist" "$DEST"
launchctl bootstrap "gui/$(id -u)" "$DEST"
for _ in $(seq 1 30); do
  curl -sf http://127.0.0.1:8765/healthz >/dev/null && { echo "✓ MemPalace läuft: http://127.0.0.1:8765/mcp"; exit 0; }
  sleep 1
done
echo "✗ MemPalace antwortet nicht — Log: ~/Library/Logs/mempalace.log" >&2; exit 1

#!/usr/bin/env bash
# Installiert (oder aktualisiert) die Ops-Zeitpläne: täglich 9:30 (patch --daily), sonntags 10:00 (patch --weekly).
# Deinstallieren: ./install-launchd.sh --remove
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)/launchd"
for kind in daily weekly; do
  label="com.yavuz.ops-$kind"; dest="$HOME/Library/LaunchAgents/$label.plist"
  launchctl bootout "gui/$(id -u)/$label" 2>/dev/null || true
  if [ "${1:-}" = "--remove" ]; then rm -f "$dest"; echo "entfernt: $label"; continue; fi
  cp "$DIR/$label.plist" "$dest"
  launchctl bootstrap "gui/$(id -u)" "$dest"
  echo "installiert: $label"
done
